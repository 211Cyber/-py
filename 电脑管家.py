# -*- coding: utf-8 -*-
"""
================================================================================
 云桌 · 电脑管家  (CloudDesk PC Manager)   v1.0.0
================================================================================
一个常驻 Windows 后台的电脑管理工具箱（纯 Python 标准库，无需 pip 安装任何东西）。

【启动】
    pythonw 电脑管家.py            # 后台静默运行（推荐，双击 .pyw 或本文件）
    python  电脑管家.py            # 带控制台运行，方便看日志
    python  电脑管家.py --show     # 启动后立刻显示管理界面
    python  电脑管家.py --reset    # 重置家长密码 / 关闭家长管制（忘记密码时用）
    python  电脑管家.py --quit     # 让正在运行的管家退出
    python  电脑管家.py --selftest # 自检：加载全部界面但不常驻

【唤出管理界面】(三种方式，可在“设置”里改)
    1. 鼠标左键 + 右键 同时按住 0.45 秒（默认，手感类似“捏一下”）
    2. Ctrl + Alt + M
    3. 再次运行本文件的快捷方式（会唤醒已在运行的实例）

【默认家长密码】 1234     ←——— 请第一次进入“家长管制”后立刻修改！

【开机自启动】默认开启（写入 HKCU\\...\\Run，可随时在设置里关闭，不写系统目录）

【重要】本程序所有改动都只发生在本机、且可逆：
    * 网站管控用 hosts 文件，开启/关闭会自动保留原文件备份；
    * 删缓存只删临时目录，不动文档、照片、聊天记录；
    * 家长管制默认关闭，不会在你不注意时锁住电脑。
================================================================================
"""

import ctypes
import ctypes.wintypes as wt
import datetime
import glob
import hashlib
import json
import locale
import math
import os
import platform
import queue
import random
import re
import secrets
import shutil
import socket
import string
import subprocess
import sys
import tempfile
import threading
import time
import traceback

# --------------------------------------------------------------------------------
# 基础常量
# --------------------------------------------------------------------------------
APP_NAME = "云桌 · 电脑管家"
APP_SHORT = "云桌管家"
APP_ID = "CloudDeskPC"
VERSION = "1.0.0"

HOME_DIR = os.environ.get("CLOUDDESK_HOME") or os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")), APP_ID
)
CONFIG_PATH = os.path.join(HOME_DIR, "config.json")
LOG_PATH = os.path.join(HOME_DIR, "manager.log")
SHOT_DIR = os.path.join(HOME_DIR, "screenshots")
HOSTS_PATH = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "drivers", "etc", "hosts")
HOSTS_MARK = "# ===== CloudDesk PC Manager (auto) ====="
IPC_PORT = 47653
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

IS_WIN = os.name == "nt"
IS_ADMIN = False


def ensure_dirs():
    for d in (HOME_DIR, SHOT_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass


def log(msg):
    """统一的日志，出错也不影响主流程。"""
    try:
        ensure_dirs()
        line = "[%s] %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


# --------------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------------
def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f TB" % n


def human_duration(sec):
    sec = int(max(0, sec))
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, s = divmod(sec, 60)
    if d:
        return "%d 天 %d 小时" % (d, h)
    if h:
        return "%d 小时 %d 分" % (h, m)
    if m:
        return "%d 分 %d 秒" % (m, s)
    return "%d 秒" % s


def _decode(raw):
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", locale.getpreferredencoding(False), "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def no_window():
    return 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW


def run_cmd(args, timeout=40, cwd=None):
    """执行命令，返回 (returncode, stdout, stderr)，永不抛异常。"""
    try:
        p = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            creationflags=no_window(),
            timeout=timeout,
            cwd=cwd,
        )
        return p.returncode, _decode(p.stdout), _decode(p.stderr)
    except subprocess.TimeoutExpired:
        return -1, "", "命令超时"
    except OSError as e:
        return -2, "", str(e)


def powershell(script, timeout=40):
    return run_cmd(
        [
            os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        timeout=timeout,
    )


def open_path(path):
    try:
        os.startfile(path)  # noqa: 仅 Windows
        return True
    except OSError as e:
        log("打开路径失败 %s: %s" % (path, e))
        return False


def file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def dir_stats(path, max_files=200000):
    """统计目录总大小与文件数（跳过符号链接，容错）。"""
    total = 0
    count = 0
    if not path or not os.path.isdir(path):
        return 0, 0
    stack = [path]
    seen = 0
    while stack and seen < max_files:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    seen += 1
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                            count += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, count


def remove_tree(path):
    """安全删除目录内容，返回 (释放字节, 失败数)。"""
    freed = 0
    failed = 0
    if not path or not os.path.isdir(path):
        return 0, 0
    for name in os.listdir(path):
        full = os.path.join(path, name)
        try:
            if os.path.isdir(full) and not os.path.islink(full):
                size, _ = dir_stats(full, 60000)
                shutil.rmtree(full, ignore_errors=True)
                if os.path.exists(full):
                    failed += 1
                else:
                    freed += size
            else:
                size = file_size(full)
                os.remove(full)
                freed += size
        except (OSError, PermissionError):
            failed += 1
    return freed, failed


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_key():
    return datetime.date.today().isoformat()


def fmt_ts(ts):
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "-"


# --------------------------------------------------------------------------------
# Windows API 封装
# --------------------------------------------------------------------------------
user32 = ctypes.windll.user32 if IS_WIN else None
kernel32 = ctypes.windll.kernel32 if IS_WIN else None
shell32 = ctypes.windll.shell32 if IS_WIN else None
psapi = ctypes.windll.psapi if IS_WIN else None
gdi32 = ctypes.windll.gdi32 if IS_WIN else None
advapi32 = ctypes.windll.advapi32 if IS_WIN else None
iphlpapi = ctypes.windll.iphlpapi if IS_WIN else None


def is_admin():
    if not IS_WIN:
        return False
    try:
        return bool(shell32.IsUserAnAdmin())
    except OSError:
        return False


def hide_console():
    """如果本进程独占一个控制台（双击 python.exe 启动），把它藏起来，看起来就像个后台程序。"""
    if not IS_WIN:
        return
    try:
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        title = (buf.value or "").lower()
        arr = (wt.DWORD * 4)()
        n = kernel32.GetConsoleProcessList(arr, 4)
        if n <= 1 or (n <= 2 and ("python" in title or ".py" in title or title == "")):
            user32.ShowWindow(hwnd, 0)
    except OSError:
        pass


def relaunch_as_admin(extra_args=""):
    """以管理员身份重启自己，失败返回 False。"""
    try:
        script = os.path.abspath(__file__)
        params = '"%s" %s' % (script, extra_args)
        rc = shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
        return rc > 32
    except OSError as e:
        log("提权失败: %s" % e)
        return False


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD),
        ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def mem_status():
    """返回 dict: total/avail/used/percent (字节)。"""
    out = {"total": 0, "avail": 0, "used": 0, "percent": 0}
    if not IS_WIN:
        return out
    try:
        m = MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        out["total"] = int(m.ullTotalPhys)
        out["avail"] = int(m.ullAvailPhys)
        out["used"] = out["total"] - out["avail"]
        out["percent"] = int(m.dwMemoryLoad)
    except OSError:
        pass
    return out


def _ft(ft):
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def cpu_times_raw():
    if not IS_WIN:
        return (0, 0, 0)
    i, k, u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
    kernel32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
    return _ft(i), _ft(k), _ft(u)


def cpu_percent_from(prev, cur):
    """prev/cur 为 cpu_times_raw() 的三元组，返回 0-100。"""
    try:
        di = cur[0] - prev[0]
        total = (cur[1] - prev[1]) + (cur[2] - prev[2])
        if total <= 0:
            return 0.0
        busy = total - di
        return max(0.0, min(100.0, busy * 100.0 / total))
    except (IndexError, TypeError):
        return 0.0


def uptime_seconds():
    if not IS_WIN:
        return 0
    try:
        kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        return int(kernel32.GetTickCount64() / 1000)
    except OSError:
        return 0


def battery_status():
    if not IS_WIN:
        return None
    try:
        class SPS(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", wt.BYTE),
                ("BatteryFlag", wt.BYTE),
                ("BatteryLifePercent", wt.BYTE),
                ("Reserved1", wt.BYTE),
                ("BatteryLifeTime", wt.DWORD),
                ("BatteryFullLifeTime", wt.DWORD),
            ]

        s = SPS()
        if kernel32.GetSystemPowerStatus(ctypes.byref(s)):
            return {
                "ac": s.ACLineStatus == 1,
                "percent": s.BatteryLifePercent if s.BatteryLifePercent != 255 else None,
                "left": s.BatteryLifeTime if s.BatteryLifeTime != 0xFFFFFFFF else None,
            }
    except OSError:
        pass
    return None


def idle_seconds():
    """距最后一次键鼠输入的秒数。"""
    if not IS_WIN:
        return 0
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]

        li = LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if user32.GetLastInputInfo(ctypes.byref(li)):
            return max(0.0, (kernel32.GetTickCount() - li.dwTime) / 1000.0)
    except OSError:
        pass
    return 0.0


def logical_drives():
    drives = []
    try:
        mask = kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                d = chr(65 + i) + ":\\"
                try:
                    if kernel32.GetDriveTypeW(ctypes.c_wchar_p(d)) in (2, 3, 4):
                        drives.append(d)
                except OSError:
                    continue
    except OSError:
        drives = ["C:\\"]
    return drives


def disk_usage_all():
    out = []
    for d in logical_drives():
        try:
            u = shutil.disk_usage(d)
            out.append(
                {
                    "drive": d,
                    "total": u.total,
                    "used": u.used,
                    "free": u.free,
                    "percent": int(u.used * 100 / u.total) if u.total else 0,
                }
            )
        except OSError:
            continue
    return out


def free_space(drive="C:\\"):
    try:
        return shutil.disk_usage(drive).free
    except OSError:
        return 0


# ---- 进程 / 窗口 ----
class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def process_mem_kb(pid):
    if not IS_WIN:
        return 0
    h = kernel32.OpenProcess(0x1000 | 0x0400, False, pid)  # QUERY_LIMITED | QUERY_INFORMATION
    if not h:
        return 0
    try:
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        if psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize / 1024)
    except OSError:
        pass
    finally:
        kernel32.CloseHandle(h)
    return 0


def list_processes(with_mem=True):
    """返回 [{'pid':int,'name':str,'mem':KB}]，按内存降序。"""
    procs = []
    if not IS_WIN:
        return procs
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snap == -1:
        return procs
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            pid = int(e.th32ProcessID)
            if pid > 4:
                procs.append(
                    {
                        "pid": pid,
                        "name": e.szExeFile,
                        "mem": process_mem_kb(pid) if with_mem else 0,
                    }
                )
            ok = kernel32.Process32NextW(snap, ctypes.byref(e))
    finally:
        kernel32.CloseHandle(snap)
    procs.sort(key=lambda x: x["mem"], reverse=True)
    return procs


def process_name(pid):
    if not IS_WIN or not pid:
        return ""
    h = kernel32.OpenProcess(0x1000, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
    except OSError:
        pass
    finally:
        kernel32.CloseHandle(h)
    return ""


def kill_pid(pid):
    if not IS_WIN:
        return False
    h = kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
    if not h:
        return False
    try:
        return bool(kernel32.TerminateProcess(h, 1))
    except OSError:
        return False
    finally:
        kernel32.CloseHandle(h)


def kill_name(name):
    rc, _, _ = run_cmd(["taskkill", "/F", "/T", "/IM", name], timeout=15)
    return rc == 0


def empty_working_set(pid):
    if not IS_WIN:
        return False
    h = kernel32.OpenProcess(0x0100 | 0x0400, False, pid)  # SET_QUOTA | QUERY_INFORMATION
    if not h:
        return False
    try:
        return bool(psapi.EmptyWorkingSet(h))
    except OSError:
        return False
    finally:
        kernel32.CloseHandle(h)


def foreground_info():
    """返回 (窗口标题, pid, 进程名)。"""
    if not IS_WIN:
        return "", 0, ""
    hwnd = user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(512)
    try:
        user32.GetWindowTextW(hwnd, buf, 512)
    except OSError:
        pass
    pid = wt.DWORD(0)
    try:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    except OSError:
        pass
    return buf.value, int(pid.value), process_name(int(pid.value))


def cursor_pos():
    pt = wt.POINT()
    try:
        user32.GetCursorPos(ctypes.byref(pt))
    except OSError:
        pass
    return int(pt.x), int(pt.y)


def screen_size():
    if not IS_WIN:
        return 1920, 1080
    try:
        return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
    except OSError:
        return 1920, 1080


def pixel_at(x, y):
    hdc = user32.GetDC(0)
    if not hdc:
        return (0, 0, 0)
    try:
        c = gdi32.GetPixel(hdc, int(x), int(y))
        if c == -1 or c == 0xFFFFFFFF:
            return (0, 0, 0)
        return (c & 0xFF, (c >> 8) & 0xFF, (c >> 16) & 0xFF)
    finally:
        user32.ReleaseDC(0, hdc)


def press_key(vk, times=1):
    for _ in range(times):
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.02)
        user32.keybd_event(vk, 0, 2, 0)
        time.sleep(0.05)


VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT = 0xB0
VK_MEDIA_PREV = 0xB1
VK_MEDIA_PLAY = 0xB3


def set_gamma(strength):
    """护眼/夜间模式：strength 0 = 恢复原样，1-100 越大约暖越柔和。"""
    if not IS_WIN:
        return False
    try:
        s = max(0, min(100, int(strength))) / 100.0
        table = (ctypes.c_ushort * 768)()
        for i in range(256):
            base = i * 257.0
            table[i] = int(min(65535, base * (1 - 0.16 * s)))          # R
            table[256 + i] = int(min(65535, base * (1 - 0.30 * s)))    # G
            table[512 + i] = int(min(65535, base * (1 - 0.58 * s)))    # B
        hdc = user32.GetDC(0)
        ok = bool(gdi32.SetDeviceGammaRamp(hdc, ctypes.byref(table)))
        user32.ReleaseDC(0, hdc)
        return ok
    except OSError:
        return False


def flush_dns():
    rc, out, err = run_cmd(["ipconfig", "/flushdns"], timeout=20)
    return rc == 0, (out or err)


def empty_recycle_bin():
    if not IS_WIN:
        return False
    try:
        # SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND
        rc = shell32.SHEmptyRecycleBinW(None, None, 0x7)
        return rc == 0
    except OSError:
        return False


def recycle_bin_size():
    total = 0
    for d in logical_drives():
        p = os.path.join(d, "$Recycle.Bin")
        if os.path.isdir(p):
            s, _ = dir_stats(p, 50000)
            total += s
    return total


import winreg

# --------------------------------------------------------------------------------
# 配置存储（JSON，位于 %APPDATA%\CloudDeskPC\config.json）
# --------------------------------------------------------------------------------
DEFAULTS = {
    "version": 1,
    "first_run": True,
    "autostart": True,
    "start_hidden": True,
    "close_to_tray": True,
    "sound": True,
    "theme": "midnight",
    "password": {"salt": "", "hash": ""},
    "trigger": {"enabled": True, "hold_ms": 450, "cooldown": 2.0, "hotkey": True},
    "window": {"w": 1120, "h": 740},
    "parental": {
        "enabled": False,
        "child_name": "小朋友",
        "unlock_until": 0,
        "app_block": {"enabled": False, "list": ["steam.exe", "WeGame.exe", "LeagueClient.exe", "GenshinImpact.exe", "Yuanshen.exe", "DNF.exe", "QQ.exe", "抖音.exe"]},
        "web_block": {"enabled": False, "presets": [], "custom": []},
        "time_limit": {"enabled": False, "daily_minutes": 120, "warn_minutes": 10},
        "curfew": {"enabled": False, "start": "07:00", "end": "21:30", "days": [0, 1, 2, 3, 4, 5, 6]},
        "strict": False,
        "screenshot": {"enabled": False, "interval_min": 10},
        "usage": {},
        "blocked": {},
        "last_report": "",
    },
    "startup_backup": {},
    "notes": "在这里随手记点什么吧～",
    "reminders": [],
    "quick_launch": [],
    "clipboard": [],
    "night_light": 0,
    "pomodoro": {"work": 25, "rest": 5, "total": 60},
}


def _deep_merge(base, extra):
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


class Config:
    """线程安全的轻量配置对象，支持 'parental.app_block.list' 点路径访问。"""

    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self.lock = threading.RLock()
        self.data = json.loads(json.dumps(DEFAULTS))
        self.load()

    def load(self):
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8-sig") as f:
                    self.data = _deep_merge(json.loads(json.dumps(DEFAULTS)), json.load(f))
        except (OSError, ValueError) as e:
            log("配置读取失败，使用默认值: %s" % e)

    def save(self):
        with self.lock:
            try:
                ensure_dirs()
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.path)
                return True
            except OSError as e:
                log("配置保存失败: %s" % e)
                return False

    def get(self, dotted, default=None):
        with self.lock:
            cur = self.data
            for part in dotted.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return default
                cur = cur[part]
            return cur

    def set(self, dotted, value, save=True):
        with self.lock:
            parts = dotted.split(".")
            cur = self.data
            for part in parts[:-1]:
                if not isinstance(cur.get(part), dict):
                    cur[part] = {}
                cur = cur[part]
            cur[parts[-1]] = value
            if save:
                self.save()

    def update(self, dotted, fn, save=True):
        """对某个值做函数式修改，例如向列表里追加。"""
        cur = self.get(dotted)
        new = fn(cur)
        self.set(dotted, new, save)
        return new


# ---- 家长密码 ----
def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(8)
    digest = hashlib.sha256((salt + "::" + password).encode("utf-8")).hexdigest()
    return salt, digest


def verify_password(cfg, password):
    salt = cfg.get("password.salt") or ""
    target = cfg.get("password.hash") or ""
    if not target:
        return password == "1234"
    return hash_password(password, salt)[1] == target


def set_password(cfg, password):
    salt, digest = hash_password(password)
    cfg.set("password.salt", salt, save=False)
    cfg.set("password.hash", digest)


# --------------------------------------------------------------------------------
# 缓存清理引擎
# --------------------------------------------------------------------------------
def _env(*parts):
    return os.path.join(os.environ.get(parts[0], ""), *parts[1:]) if len(parts) > 1 else os.environ.get(parts[0], "")


def cache_targets():
    """返回 [(key, 名称, 路径, 备注, 默认勾选)]，路径不存在会被界面自动标记为跳过。"""
    T = os.environ.get("TEMP", "")
    W = os.environ.get("WINDIR", r"C:\Windows")
    L = os.environ.get("LOCALAPPDATA", "")
    t = [
        ("user_temp", "用户临时文件", T, "各种软件产生的临时文件", True),
        ("win_temp", "系统临时文件", os.path.join(W, "Temp"), "系统级临时文件（部分需管理员）", True),
        ("prefetch", "预读取缓存", os.path.join(W, "Prefetch"), "Windows 启动加速缓存，会自动重建", True),
        ("crash", "错误报告与崩溃转储", os.path.join(L, "CrashDumps"), "程序崩溃时留下的转储文件", True),
        ("thumb", "缩略图缓存", os.path.join(L, "Microsoft", "Windows", "Explorer"), "只删除 thumbcache 开头的数据库", True),
        ("d3d", "显卡着色器缓存", os.path.join(L, "D3DSCache"), "游戏/图形程序编译缓存", True),
        ("edge", "Edge 浏览器缓存", os.path.join(L, "Microsoft", "Edge", "User Data", "Default", "Cache"), "不影响收藏和历史", True),
        ("edge2", "Edge 代码缓存", os.path.join(L, "Microsoft", "Edge", "User Data", "Default", "Code Cache"), "", True),
        ("chrome", "Chrome 浏览器缓存", os.path.join(L, "Google", "Chrome", "User Data", "Default", "Cache"), "不影响收藏和历史", True),
        ("firefox", "Firefox 缓存", os.path.join(L, "Mozilla", "Firefox", "Profiles"), "清理 profiles/*/cache2", True),
        ("winupdate", "Windows 更新缓存（需管理员）", os.path.join(W, "SoftwareDistribution", "Download"), "清理后更新会重新下载", False),
        ("dumps", "内存转储文件", os.path.join(W, "Minidump"), "", False),
        ("installer", "安装包缓存", os.path.join(W, "Installer", "$PatchCache$"), "MSI 补丁缓存，一般可删", False),
    ]
    return [x for x in t if x[2]]


def _thumb_only(path):
    """缩略图目录只删数据库，避免误删其他 Explorer 数据。"""
    return path.lower().startswith(os.path.join(os.environ.get("LOCALAPPDATA", ""), "microsoft", "windows", "explorer").lower())


def target_size(key, path):
    if key == "thumb":
        total = 0
        for f in glob.glob(os.path.join(path, "thumbcache_*.db")) + glob.glob(os.path.join(path, "iconcache_*.db")):
            total += file_size(f)
        return total, len(glob.glob(os.path.join(path, "thumbcache_*.db")))
    if key == "firefox":
        total = 0
        cnt = 0
        for prof in glob.glob(os.path.join(path, "*")):
            for sub in ("cache2", "startupCache"):
                s, c = dir_stats(os.path.join(prof, sub), 20000)
                total += s
                cnt += c
        return total, cnt
    return dir_stats(path)


def clean_target(key, path):
    """清理单个目标，返回 (释放字节, 失败数)。"""
    if key == "thumb":
        freed = 0
        for f in glob.glob(os.path.join(path, "thumbcache_*.db")) + glob.glob(os.path.join(path, "iconcache_*.db")):
            freed += file_size(f)
            try:
                os.remove(f)
            except OSError:
                pass
        return freed, 0
    if key == "firefox":
        freed = 0
        for prof in glob.glob(os.path.join(path, "*")):
            for sub in ("cache2", "startupCache"):
                f, _ = remove_tree(os.path.join(prof, sub))
                freed += f
        return freed, 0
    return remove_tree(path)


def clean_recent():
    p = _env("APPDATA", "Microsoft", "Windows", "Recent")
    return remove_tree(p)


def clean_dns_cache():
    return flush_dns()


# --------------------------------------------------------------------------------
# 开机自启动 / 启动项管理
# --------------------------------------------------------------------------------
def _pythonw():
    exe = sys.executable
    if getattr(sys, "frozen", False):
        return exe
    low = exe.lower()
    if low.endswith("python.exe"):
        cand = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(cand):
            return cand
    return exe


def autostart_command():
    script = os.path.abspath(__file__)
    if getattr(sys, "frozen", False):
        return '"%s" --hidden' % script
    return '"%s" "%s" --hidden' % (_pythonw(), script)


def get_autostart():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            val, _ = winreg.QueryValueEx(k, APP_ID)
            return val
    except OSError:
        return ""


def set_autostart(enabled):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, APP_ID, 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(k, APP_ID)
                except FileNotFoundError:
                    pass
        return True
    except OSError as e:
        log("设置自启动失败: %s" % e)
        return False


def list_startup():
    """列出注册表 Run 项，返回 [{scope,name,cmd,hive,path}]。"""
    import winreg

    items = []
    sources = [
        ("当前用户", winreg.HKEY_CURRENT_USER, RUN_KEY),
        ("所有用户", winreg.HKEY_LOCAL_MACHINE, RUN_KEY),
        ("所有用户(32位)", winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"),
    ]
    for scope, hive, path in sources:
        try:
            with winreg.OpenKey(hive, path) as k:
                n = winreg.QueryInfoKey(k)[1]
                for i in range(n):
                    try:
                        name, val, _ = winreg.EnumValue(k, i)
                    except OSError:
                        break
                    items.append({"scope": scope, "name": name, "cmd": val, "hive": hive, "path": path})
        except OSError:
            continue
    folder = _env("APPDATA", "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
    for f in glob.glob(os.path.join(folder, "*")):
        if f.lower().endswith((".lnk", ".url", ".exe", ".bat", ".cmd")):
            items.append({"scope": "启动文件夹", "name": os.path.basename(f), "cmd": f, "hive": 0, "path": ""})
    return items


def delete_startup(item, cfg):
    import winreg

    if item["scope"] == "启动文件夹":
        try:
            os.remove(item["cmd"])
            return True
        except OSError:
            return False
    try:
        with winreg.OpenKey(item["hive"], item["path"], 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, item["name"])
        backup = cfg.get("startup_backup") or {}
        backup["%s|%s" % (item["scope"], item["name"])] = item["cmd"]
        cfg.set("startup_backup", backup)
        return True
    except OSError:
        return False


def restore_startup(item, cfg):
    import winreg

    name = "%s|%s" % (item["scope"], item["name"])
    backup = cfg.get("startup_backup") or {}
    cmd = backup.get(name)
    if not cmd:
        return False
    try:
        with winreg.OpenKey(item["hive"], item["path"], 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, item["name"], 0, winreg.REG_SZ, cmd)
        backup.pop(name, None)
        cfg.set("startup_backup", backup)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------------
# 磁盘 / 大文件 / 重复文件
# --------------------------------------------------------------------------------
SKIP_DIRS = {
    "$recycle.bin", "system volume information", "windows", "program files", "program files (x86)",
    "programdata", "appdata", "node_modules", ".git", "$windows.~bt", "recovery", "perflogs",
}


def scan_big_files(roots=None, min_mb=100, limit=200, progress=None):
    """扫描大文件，返回 [{path,size}]。"""
    if roots is None:
        home = os.path.expanduser("~")
        roots = [os.path.join(home, d) for d in ("Desktop", "Downloads", "Documents", "Videos", "Pictures", "Music")]
    min_size = min_mb * 1024 * 1024
    found = []
    seen = 0
    for root in roots:
        if not os.path.isdir(root):
            continue
        for cur, dirs, files in os.walk(root, topdown=True):
            dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            for name in files:
                seen += 1
                if progress and seen % 800 == 0:
                    progress(seen)
                full = os.path.join(cur, name)
                try:
                    st = os.stat(full, follow_symlinks=False)
                except OSError:
                    continue
                if st.st_size >= min_size:
                    found.append({"path": full, "size": st.st_size, "mtime": st.st_mtime})
    found.sort(key=lambda x: x["size"], reverse=True)
    return found[:limit]


def analyze_dirs(root, limit=30):
    """列出 root 下各子目录占用，返回 [(path,size,count)]。"""
    out = []
    if not os.path.isdir(root):
        return out
    try:
        entries = list(os.scandir(root))
    except OSError:
        return out
    for e in entries:
        try:
            if e.is_dir(follow_symlinks=False):
                size, cnt = dir_stats(e.path, 80000)
                out.append((e.path, size, cnt))
            elif e.is_file(follow_symlinks=False):
                out.append((e.path, e.stat(follow_symlinks=False).st_size, 1))
        except OSError:
            continue
    out.sort(key=lambda x: x[1], reverse=True)
    return out[:limit]


def _file_hash(path, chunk=1024 * 256, head_only=False):
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            if head_only:
                h.update(f.read(chunk))
            else:
                while True:
                    b = f.read(chunk)
                    if not b:
                        break
                    h.update(b)
    except OSError:
        return None
    return h.hexdigest()


def find_duplicates(root, min_mb=1, max_files=20000, progress=None):
    """返回 [(size,[paths...])]，按浪费空间降序。"""
    min_size = int(min_mb * 1024 * 1024)
    by_size = {}
    seen = 0
    for cur, dirs, files in os.walk(root, topdown=True):
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS and not d.startswith(".")]
        for name in files:
            seen += 1
            if seen > max_files:
                break
            if progress and seen % 500 == 0:
                progress(seen)
            full = os.path.join(cur, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if size >= min_size:
                by_size.setdefault(size, []).append(full)
        if seen > max_files:
            break
    groups = []
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        by_head = {}
        for p in paths:
            hh = _file_hash(p, head_only=True)
            if hh:
                by_head.setdefault(hh, []).append(p)
        for _, cand in by_head.items():
            if len(cand) < 2:
                continue
            by_full = {}
            for p in cand:
                fh = _file_hash(p)
                if fh:
                    by_full.setdefault(fh, []).append(p)
            for _, same in by_full.items():
                if len(same) > 1:
                    groups.append((size, same))
    groups.sort(key=lambda g: g[0] * (len(g[1]) - 1), reverse=True)
    return groups


# --------------------------------------------------------------------------------
# 网络流量
# --------------------------------------------------------------------------------
class MIB_IFROW(ctypes.Structure):
    _fields_ = [
        ("wszName", ctypes.c_wchar * 256),
        ("dwIndex", wt.DWORD),
        ("dwType", wt.DWORD),
        ("dwMtu", wt.DWORD),
        ("dwSpeed", wt.DWORD),
        ("dwPhysAddrLen", wt.DWORD),
        ("bPhysAddr", ctypes.c_ubyte * 8),
        ("dwAdminStatus", wt.DWORD),
        ("dwOperStatus", wt.DWORD),
        ("dwLastChange", wt.DWORD),
        ("dwInOctets", wt.DWORD),
        ("dwInUcastPkts", wt.DWORD),
        ("dwInNUcastPkts", wt.DWORD),
        ("dwInDiscards", wt.DWORD),
        ("dwInErrors", wt.DWORD),
        ("dwInUnknownProtos", wt.DWORD),
        ("dwOutOctets", wt.DWORD),
        ("dwOutUcastPkts", wt.DWORD),
        ("dwOutNUcastPkts", wt.DWORD),
        ("dwOutDiscards", wt.DWORD),
        ("dwOutErrors", wt.DWORD),
        ("dwOutQLen", wt.DWORD),
        ("dwDescrLen", wt.DWORD),
        ("bDescr", ctypes.c_ubyte * 256),
    ]


def net_io():
    """返回 (累计接收字节, 累计发送字节)。失败返回 (0,0)。"""
    if not IS_WIN:
        return 0, 0
    try:
        size = wt.ULONG(0)
        iphlpapi.GetIfTable(None, ctypes.byref(size), False)
        if size.value <= 0:
            return 0, 0
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetIfTable(buf, ctypes.byref(size), False) != 0:
            return 0, 0
        n = ctypes.c_uint32.from_buffer(buf).value
        arr = (MIB_IFROW * n).from_buffer(buf, 4)
        total_in = total_out = 0
        seen = set()
        for i in range(n):
            row = arr[i]
            # 1=CONNECTED, 5=OPERATIONAL；虚拟网卡会重复上报同一组计数，用值去重
            if row.dwOperStatus not in (1, 5):
                continue
            key = (int(row.dwInOctets), int(row.dwOutOctets))
            if key == (0, 0) or key in seen:
                continue
            seen.add(key)
            total_in += key[0]
            total_out += key[1]
        return int(total_in), int(total_out)
    except (OSError, ValueError):
        return 0, 0


def ping_test(host="223.5.5.5", count=4):
    rc, out, err = run_cmd(["ping", "-n", str(count), "-w", "1200", host], timeout=20)
    times = [float(x) for x in re.findall(r"(?:time|时间)[=<]\s*(\d+(?:\.\d+)?)\s*ms", out, re.I)]
    loss = None
    m = re.search(r"\((\d+)%\s*(?:loss|丢失)\)", out, re.I)
    if m:
        loss = int(m.group(1))
    if not times:
        return {"ok": False, "avg": None, "min": None, "max": None, "loss": loss, "raw": out[:400]}
    return {
        "ok": True,
        "avg": sum(times) / len(times),
        "min": min(times),
        "max": max(times),
        "loss": loss if loss is not None else round(100 - 100.0 * len(times) / count),
        "raw": out[:400],
    }


# --------------------------------------------------------------------------------
# hosts 网站管控
# --------------------------------------------------------------------------------
WEB_PRESETS = {
    "游戏": ["steampowered.com", "store.steampowered.com", "epicgames.com", "wegame.com", "battlenet.com.cn",
             "minecraft.net", "roblox.com", "4399.com", "7k7k.com"],
    "短视频": ["douyin.com", "www.douyin.com", "v.douyin.com", "kuaishou.com", "ixigua.com", "huoshan.com"],
    "视频": ["bilibili.com", "www.bilibili.com", "iqiyi.com", "youku.com", "mgtv.com", "v.qq.com"],
    "社交": ["weibo.com", "tieba.baidu.com", "zhihu.com", "douban.com", "xiaohongshu.com"],
    "购物": ["taobao.com", "www.taobao.com", "tmall.com", "jd.com", "pinduoduo.com", "yangkeduo.com"],
    "小说漫画": ["qidian.com", "fanqienovel.com", "manhuagui.com", "copymanga.tv"],
    "游戏论坛": ["nga.cn", "bbs.nga.cn", "tieba.baidu.com"],
}


def render_hosts_block(domains):
    lines = [HOSTS_MARK, "# 由 %s 生成 · %s" % (APP_NAME, now_str()), "# 关闭网站管控会自动移除本段"]
    for d in domains:
        d = d.strip().lower().lstrip(".")
        if not d or " " in d:
            continue
        for host in (d, "www." + d if not d.startswith("www.") else d, "m." + d if not d.startswith("m.") else d):
            lines.append("127.0.0.1 %s" % host)
    lines.append(HOSTS_MARK)
    return "\r\n".join(lines) + "\r\n"


def read_hosts():
    try:
        with open(HOSTS_PATH, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def hosts_blocked_domains():
    text = read_hosts()
    if HOSTS_MARK not in text:
        return []
    seg = text.split(HOSTS_MARK, 2)
    body = seg[1] if len(seg) > 1 else ""
    domains = []
    for line in body.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            parts = line.split()
            if len(parts) >= 2:
                domains.append(parts[1].replace("www.", "", 1))
    return sorted(set(domains))


def _strip_hosts_block(text):
    """去掉本程序写入的整段标识，保留其余内容。"""
    out = []
    inside = False
    for line in text.splitlines():
        if line.strip() == HOSTS_MARK:
            inside = not inside
            continue
        if not inside:
            out.append(line)
    return "\r\n".join(out)


def apply_hosts_block(domains):
    """写入阻断段；返回 (ok, message)。会先备份原 hosts。"""
    clean = _strip_hosts_block(read_hosts())
    new_text = clean.rstrip("\r\n") + "\r\n\r\n" + render_hosts_block(domains)
    backup = os.path.join(HOME_DIR, "hosts.backup")
    try:
        ensure_dirs()
        if not os.path.exists(backup):
            with open(backup, "w", encoding="utf-8", errors="replace") as f:
                f.write(read_hosts())
        with open(HOSTS_PATH, "w", encoding="utf-8", errors="replace") as f:
            f.write(new_text)
        flush_dns()
        return True, "已生效（共 %d 个域名被拦截）" % len(domains)
    except (OSError, PermissionError) as e:
        return False, "写入 hosts 失败：%s\n需要以管理员身份运行本程序。" % e


def clear_hosts_block():
    text = read_hosts()
    if HOSTS_MARK not in text:
        return True, "当前没有拦截规则。"
    try:
        with open(HOSTS_PATH, "w", encoding="utf-8", errors="replace") as f:
            f.write(_strip_hosts_block(text).rstrip("\r\n") + "\r\n")
        flush_dns()
        return True, "已解除全部网站拦截。"
    except (OSError, PermissionError) as e:
        return False, "修改 hosts 失败：%s" % e


# --------------------------------------------------------------------------------
# 截图 / 关机 / 杂项
# --------------------------------------------------------------------------------
def capture_screen(path):
    script = (
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
        "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
        "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
        "$g=[System.Drawing.Graphics]::FromImage($bmp);"
        "$g.CopyFromScreen($b.X,$b.Y,0,0,$bmp.Size);"
        "$bmp.Save('%s',[System.Drawing.Imaging.ImageFormat]::Png);"
        "$g.Dispose();$bmp.Dispose()" % path.replace("'", "''")
    )
    rc, out, err = powershell(script, timeout=25)
    return rc == 0 and os.path.exists(path), (out or err)


def shutdown_computer(action="shutdown", seconds=60):
    flags = {"shutdown": "/s", "restart": "/r", "logoff": "/l", "hibernate": "/h"}.get(action, "/s")
    args = ["shutdown", flags, "/t", str(int(seconds))]
    if seconds > 0:
        args.append("/c")
        args.append("云桌管家：%s 秒后%s" % (seconds, "关机" if action == "shutdown" else "重启"))
    rc, out, err = run_cmd(args, timeout=15)
    return rc == 0, (out or err)


def cancel_shutdown():
    rc, out, err = run_cmd(["shutdown", "/a"], timeout=10)
    return rc == 0, (out or err)


def flush_icon_cache():
    p = os.path.join(os.environ.get("LOCALAPPDATA", ""), "IconCache.db")
    try:
        if os.path.exists(p):
            os.remove(p)
        return True
    except OSError:
        return False


def restart_explorer():
    kill_name("explorer.exe")
    time.sleep(1)
    try:
        subprocess.Popen(["explorer.exe"], creationflags=no_window())
    except OSError:
        pass


_SYS_CACHE = {}


def system_summary():
    """硬件/系统概要（注册表 + CIM，结果缓存）。"""
    if _SYS_CACHE:
        return _SYS_CACHE
    info = {}

    def reg(path, name):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
                return str(winreg.QueryValueEx(k, name)[0])
        except (OSError, ValueError):
            return ""

    info["CPU"] = reg(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString").strip() or platform.processor()
    info["核心数"] = "%d 逻辑处理器" % (os.cpu_count() or 0)
    info["内存"] = human_size(mem_status()["total"])
    info["系统"] = "%s %s  Build %s" % (platform.system(), platform.release(), platform.version())
    info["计算机名"] = os.environ.get("COMPUTERNAME", "")
    info["用户名"] = os.environ.get("USERNAME", "")
    info["显卡"] = ""
    info["主板"] = ""
    try:
        rc, out, _ = powershell(
            "Get-CimInstance Win32_VideoController | Select-Object -First 1 -ExpandProperty Name;"
            "Get-CimInstance Win32_BaseBoard | Select-Object -First 1 -ExpandProperty Product",
            timeout=25,
        )
        lines = [l.strip() for l in (out or "").splitlines() if l.strip()]
        if len(lines) >= 1:
            info["显卡"] = lines[0]
        if len(lines) >= 2:
            info["主板"] = lines[1]
    except OSError:
        pass
    _SYS_CACHE.update(info)
    return info


def wifi_profiles():
    rc, out, err = run_cmd(["netsh", "wlan", "show", "profiles"], timeout=15)
    if rc != 0:
        return []
    names = []
    for line in out.splitlines():
        low = line.lower()
        if ":" in line and ("配置文件" in line or "profile" in low):
            name = line.split(":", 1)[1].strip()
            if name and name not in names:
                names.append(name)
    return names


# --------------------------------------------------------------------------------
# 家长管制引擎
# --------------------------------------------------------------------------------
SENSITIVE_APPS = ["taskmgr.exe", "regedit.exe", "msconfig.exe", "mmc.exe", "gpedit.msc", "procexp.exe", "procexp64.exe"]


def today_usage(cfg):
    usage = (cfg.get("parental.usage") or {}).get(today_key()) or {}
    return dict(usage)


def usage_minutes(cfg):
    return int(today_usage(cfg).get("_total", 0) // 60)


def usage_seconds(cfg):
    return int(today_usage(cfg).get("_total", 0))


def app_ranking(cfg, date=None, top=12):
    date = date or today_key()
    usage = (cfg.get("parental.usage") or {}).get(date) or {}
    items = [(k, v) for k, v in usage.items() if not k.startswith("_")]
    items.sort(key=lambda x: x[1], reverse=True)
    return items[:top]


def _hm_to_minutes(text, default=0):
    try:
        h, m = text.split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return default


def in_curfew_window(cfg, dt=None):
    """返回 True 表示当前在“允许使用”的时间窗内（未开启宵禁也返回 True）。"""
    c = cfg.get("parental.curfew") or {}
    if not c.get("enabled"):
        return True
    dt = dt or datetime.datetime.now()
    if dt.weekday() not in (c.get("days") or []):
        return True
    start = _hm_to_minutes(c.get("start", "07:00"), 7 * 60)
    end = _hm_to_minutes(c.get("end", "21:30"), 21 * 60 + 30)
    cur = dt.hour * 60 + dt.minute
    if start <= end:
        return start <= cur < end
    return cur >= start or cur < end  # 跨夜时间窗


def curfew_text(cfg):
    c = cfg.get("parental.curfew") or {}
    names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    days = "、".join(names[d] for d in sorted(c.get("days") or [])) or "未选择"
    return "%s ～ %s（%s）" % (c.get("start", "07:00"), c.get("end", "21:30"), days)


def blocked_count(cfg, date=None):
    date = date or today_key()
    return sum(((cfg.get("parental.blocked") or {}).get(date) or {}).values())


def bump_blocked(cfg, name):
    with cfg.lock:
        blocked = cfg.get("parental.blocked") or {}
        day = blocked.setdefault(today_key(), {})
        day[name] = day.get(name, 0) + 1
        cfg.set("parental.blocked", blocked, save=False)


class Guard(threading.Thread):
    """后台守护：统计使用时长、执行家长管制、定时截图。"""

    def __init__(self, app):
        super().__init__(daemon=True, name="CloudDesk-Guard")
        self.app = app
        self.cfg = app.cfg
        self.stop_flag = threading.Event()
        self._last_save = time.time()
        self._last_shot = 0
        self._kill_marks = {}
        self._last_prune = 0
        self._prev_total = usage_seconds(self.cfg)
        self._prev_at = time.time()

    # -- 主循环 ------------------------------------------------------------
    def run(self):
        log("守护线程启动")
        while not self.stop_flag.wait(2.0):
            try:
                self.tick()
            except Exception as e:  # 后台线程绝不能崩
                log("守护线程异常: %s\n%s" % (e, traceback.format_exc()))

    def tick(self):
        now = time.time()
        p = self.cfg.get("parental") or {}
        # 1. 使用时长统计（近 90 秒内有键鼠输入才算“在用”）
        try:
            title, pid, name = foreground_info()
            if name and idle_seconds() < 90:
                self._accumulate(name, now)
        except OSError:
            pass
        # 2. 家长管制
        if p.get("enabled"):
            bypass = float(p.get("unlock_until") or 0)
            if now < bypass:
                return
            self._enforce_apps(p, now)
            self._enforce_time(p)
            self._enforce_curfew(p)
        # 3. 定时截图
        self._maybe_screenshot(p, now)
        # 4. 落盘 & 清理旧数据
        if now - self._last_save > 45:
            self._last_save = now
            self.cfg.save()
        if now - self._last_prune > 3600:
            self._last_prune = now
            self._prune_history()

    # -- 统计 --------------------------------------------------------------
    def _accumulate(self, name, now):
        delta = now - self._prev_at
        if delta <= 0 or delta > 10:
            delta = 2
        self._prev_at = now
        with self.cfg.lock:
            usage = self.cfg.get("parental.usage") or {}
            day = usage.setdefault(today_key(), {})
            day["_total"] = int(day.get("_total", 0) + delta)
            key = name.lower()
            day[key] = int(day.get(key, 0) + delta)
            self.cfg.set("parental.usage", usage, save=False)
            self._prev_total = usage[today_key()]["_total"]

    def _prune_history(self):
        keep = 90
        with self.cfg.lock:
            usage = self.cfg.get("parental.usage") or {}
            keys = sorted(usage.keys())
            if len(keys) > keep:
                for k in keys[:-keep]:
                    usage.pop(k, None)
                self.cfg.set("parental.usage", usage, save=False)
            blocked = self.cfg.get("parental.blocked") or {}
            keys = sorted(blocked.keys())
            if len(keys) > keep:
                for k in keys[:-keep]:
                    blocked.pop(k, None)
                self.cfg.set("parental.blocked", blocked, save=False)

    # -- 应用拦截 ----------------------------------------------------------
    def _enforce_apps(self, p, now):
        ab = p.get("app_block") or {}
        targets = []
        if ab.get("enabled"):
            targets = [x.lower() for x in (ab.get("list") or []) if x.strip()]
        if p.get("strict"):
            targets += [x for x in SENSITIVE_APPS if x not in targets]
        if not targets:
            return
        me = os.path.basename(sys.executable).lower()
        for proc in list_processes(with_mem=False):
            name = (proc.get("name") or "").lower()
            if name not in targets or name == me:
                continue
            if now - self._kill_marks.get(name, 0) < 8:
                continue
            if kill_pid(proc["pid"]):
                self._kill_marks[name] = now
                bump_blocked(self.cfg, name)
                self.app.post_event(("notice", "已拦截受限程序：%s" % name))

    # -- 每日时长 ----------------------------------------------------------
    def _enforce_time(self, p):
        tl = p.get("time_limit") or {}
        if not tl.get("enabled"):
            return
        limit = int(tl.get("daily_minutes") or 0)
        if limit <= 0:
            return
        used = usage_seconds(self.cfg) / 60.0
        if used >= limit:
            name = p.get("child_name") or "小朋友"
            self.app.post_event(("lock", "今天的使用时间已经用完啦（%d 分钟），休息一下吧，%s。" % (limit, name), "quota"))
        elif limit - used <= float(tl.get("warn_minutes") or 0):
            left = max(1, int(limit - used))
            key = "warn_%d" % left
            if self._kill_marks.get(key, 0) < time.time() - 600:
                self._kill_marks[key] = time.time()
                self.app.post_event(("notice", "提醒：今天还剩 %d 分钟可用时间" % left))

    # -- 作息时间 ----------------------------------------------------------
    def _enforce_curfew(self, p):
        c = p.get("curfew") or {}
        if not c.get("enabled"):
            return
        if not in_curfew_window(self.cfg):
            name = p.get("child_name") or "小朋友"
            self.app.post_event(("lock", "现在是休息时间（可用时段 %s）。\n%s，该睡觉啦～" % (curfew_text(self.cfg), name), "curfew"))

    # -- 截图监控 ----------------------------------------------------------
    def _maybe_screenshot(self, p, now):
        s = p.get("screenshot") or {}
        if not s.get("enabled"):
            return
        interval = max(1, int(s.get("interval_min") or 10)) * 60
        if now - self._last_shot < interval:
            return
        self._last_shot = now
        ensure_dirs()
        path = os.path.join(SHOT_DIR, "shot_%s.png" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        ok, msg = capture_screen(path)
        if ok:
            self._prune_shots()
        else:
            log("截图失败: %s" % msg)

    @staticmethod
    def _prune_shots(keep=400):
        try:
            files = sorted(glob.glob(os.path.join(SHOT_DIR, "*.png")), key=os.path.getmtime, reverse=True)
            for f in files[keep:]:
                os.remove(f)
        except OSError:
            pass


# --------------------------------------------------------------------------------
# 触发线程：左键 + 右键 同时按住  /  Ctrl+Alt+M
# --------------------------------------------------------------------------------
class MouseTrigger(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True, name="CloudDesk-Trigger")
        self.app = app
        self.stop_flag = threading.Event()

    def run(self):
        if not IS_WIN:
            return
        both_since = 0.0
        last_fire = 0.0
        hot_prev = False
        get = user32.GetAsyncKeyState
        while not self.stop_flag.wait(0.04):
            cfg = self.app.cfg
            trig = cfg.get("trigger") or {}
            if not trig.get("enabled", True):
                both_since = 0.0
                continue
            try:
                lb = bool(get(0x01) & 0x8000)
                rb = bool(get(0x02) & 0x8000)
                ctrl = bool(get(0x11) & 0x8000)
                alt = bool(get(0x12) & 0x8000)
                mkey = bool(get(0x4D) & 0x8000)
            except OSError:
                return
            now = time.time()
            # 左右键同时按住
            if lb and rb:
                if not both_since:
                    both_since = now
                elif now - both_since >= max(150, int(trig.get("hold_ms", 450))) / 1000.0:
                    if now - last_fire > float(trig.get("cooldown", 2.0)):
                        last_fire = now
                        both_since = 0.0
                        self.app.post_event(("show",))
            else:
                both_since = 0.0
            # 热键
            hot = ctrl and alt and mkey
            if hot and not hot_prev and trig.get("hotkey", True):
                if now - last_fire > 0.8:
                    last_fire = now
                    self.app.post_event(("show",))
            hot_prev = hot


# --------------------------------------------------------------------------------
# 单实例：第二个进程唤醒已运行的管家
# --------------------------------------------------------------------------------
def send_ipc(command="SHOW"):
    try:
        s = socket.create_connection(("127.0.0.1", IPC_PORT), timeout=0.8)
        s.sendall(command.encode("ascii"))
        s.close()
        return True
    except OSError:
        return False


class IPCServer(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True, name="CloudDesk-IPC")
        self.app = app
        self.stop_flag = threading.Event()
        self.sock = None

    def run(self):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", IPC_PORT))
            self.sock.listen(4)
            self.sock.settimeout(1.0)
        except OSError as e:
            log("IPC 端口占用：%s（另一个管家可能已在运行）" % e)
            return
        while not self.stop_flag.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                data = conn.recv(64).decode("ascii", "ignore").strip().upper()
            except OSError:
                data = ""
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
            if data == "SHOW":
                self.app.post_event(("show",))
            elif data == "QUIT":
                self.app.post_event(("quit",))


# ================================================================================
#                              界面层 (Tkinter)
# ================================================================================
import tkinter as tk
from tkinter import ttk, filedialog

BASE_COLORS = {
    "bg": "#0b0f16",
    "panel": "#111823",
    "card": "#161f2d",
    "card2": "#1b2636",
    "line": "#233146",
    "text": "#e8eefb",
    "muted": "#8ea2bf",
    "hover": "#1f2b3d",
    "ok": "#38d996",
    "warn": "#ffbe4d",
    "danger": "#ff6b6b",
}
PALETTES = {
    "midnight": ("#4d9dff", "#8b5cf6", "午夜蓝"),
    "aurora": ("#2ee6a8", "#22c1c3", "极光绿"),
    "sunset": ("#ff8a5c", "#ff5c8a", "落日橙"),
    "rose": ("#ff7aa2", "#a78bfa", "樱粉"),
}
C = dict(BASE_COLORS)
C["accent"] = PALETTES["midnight"][0]
C["accent2"] = PALETTES["midnight"][1]


def F(size=10, weight="normal"):
    return ("Microsoft YaHei UI", size, weight)


def apply_palette(name):
    name = name if name in PALETTES else "midnight"
    C.clear()
    C.update(BASE_COLORS)
    C["accent"] = PALETTES[name][0]
    C["accent2"] = PALETTES[name][1]


CATEGORIES = [
    ("clean", "清理加速", "清", "垃圾清理 · 启动项 · 磁盘瘦身"),
    ("monitor", "系统监控", "监", "实时性能 · 进程 · 网络流量"),
    ("parent", "家长管制", "管", "应用 / 网站 / 时长 / 作息"),
    ("fun", "趣味工具", "趣", "专注 · 护眼 · 取色 · 便签"),
    ("system", "系统工具", "系", "自启动 · 触发方式 · 备份 · 帮助"),
]

FEATURES = []
FEATURE_MAP = {}


def feature(fid, cat, title, badge, desc, tags=""):
    def deco(fn):
        item = {"id": fid, "cat": cat, "title": title, "badge": badge, "desc": desc, "tags": tags, "fn": fn}
        FEATURES.append(item)
        FEATURE_MAP[fid] = item
        return fn

    return deco


# --------------------------------------------------------------------------------
# 通用小部件
# --------------------------------------------------------------------------------
def label(parent, text, size=10, weight="normal", fg=None, bg=None, wrap=0, **kw):
    return tk.Label(
        parent,
        text=text,
        font=F(size, weight),
        fg=fg or C["text"],
        bg=bg or parent["bg"],
        wraplength=wrap,
        justify="left",
        anchor="w",
        **kw,
    )


def hint(parent, text, **kw):
    return label(parent, text, size=9, fg=C["muted"], **kw)


def card(parent, title=None, sub=None, pady=(0, 12), pad=(16, 14)):
    outer = tk.Frame(parent, bg=C["card"], highlightbackground=C["line"], highlightthickness=1)
    outer.pack(fill="x", pady=pady)
    if title:
        head = tk.Frame(outer, bg=C["card"])
        head.pack(fill="x", padx=pad[0], pady=(12, 0))
        label(head, title, size=11, weight="bold").pack(anchor="w")
        if sub:
            hint(head, sub).pack(anchor="w", pady=(3, 0))
    body = tk.Frame(outer, bg=C["card"])
    body.pack(fill="x", padx=pad[0], pady=(10, pad[1]))
    return body


def button(parent, text, cmd, kind="primary", width=None, padx=14, pady=6, **kw):
    styles = {
        "primary": (C["accent"], "#08111f", C["accent2"]),
        "ghost": (C["card2"], C["text"], C["hover"]),
        "danger": (C["danger"], "#2a0b10", "#ff8a8a"),
        "ok": (C["ok"], "#04241a", "#6ff0bc"),
        "link": (parent["bg"], C["accent"], parent["bg"]),
    }
    bg, fg, active = styles.get(kind, styles["ghost"])
    b = tk.Button(
        parent,
        text=text,
        command=cmd,
        font=F(10, "bold" if kind in ("primary", "danger", "ok") else "normal"),
        bg=bg,
        fg=fg,
        activebackground=active,
        activeforeground=fg,
        relief="flat",
        bd=0,
        padx=padx,
        pady=pady,
        cursor="hand2",
        highlightthickness=0,
        width=width,
        **kw,
    )
    return b


def entry(parent, width=30, show=None, textvariable=None):
    e = tk.Entry(
        parent,
        width=width,
        show=show,
        textvariable=textvariable,
        font=F(10),
        bg=C["card2"],
        fg=C["text"],
        insertbackground=C["accent"],
        relief="flat",
        highlightthickness=1,
        highlightbackground=C["line"],
        highlightcolor=C["accent"],
        bd=0,
    )
    return e


def checkbox(parent, text, var, cmd=None):
    return tk.Checkbutton(
        parent,
        text=text,
        variable=var,
        command=cmd,
        font=F(10),
        bg=parent["bg"],
        fg=C["text"],
        activebackground=parent["bg"],
        activeforeground=C["accent"],
        selectcolor=C["card2"],
        relief="flat",
        bd=0,
        anchor="w",
        cursor="hand2",
        highlightthickness=0,
    )


def hline(parent, pady=8):
    f = tk.Frame(parent, bg=C["line"], height=1)
    f.pack(fill="x", pady=pady)


def rowwrap(parent, **kw):
    f = tk.Frame(parent, bg=parent["bg"])
    f.pack(fill="x", **kw)
    return f


def style_ttk():
    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(
        "Dark.Vertical.TScrollbar",
        background=C["line"],
        troughcolor=C["bg"],
        bordercolor=C["bg"],
        arrowcolor=C["muted"],
        relief="flat",
        width=10,
    )
    style.map("Dark.Vertical.TScrollbar", background=[("active", C["hover"])])
    style.configure(
        "Dark.Treeview",
        background=C["card"],
        fieldbackground=C["card"],
        foreground=C["text"],
        rowheight=26,
        borderwidth=0,
        bordercolor=C["line"],
        lightcolor=C["card"],
        darkcolor=C["card"],
        font=F(10),
    )
    style.configure(
        "Dark.Treeview.Heading",
        background=C["card2"],
        foreground=C["muted"],
        relief="flat",
        font=F(9, "bold"),
    )
    style.map(
        "Dark.Treeview",
        background=[("selected", C["accent"])],
        foreground=[("selected", "#08111f")],
    )
    style.map("Dark.Treeview.Heading", background=[("active", C["hover"])])
    style.configure(
        "Dark.TCombobox",
        fieldbackground=C["card2"],
        background=C["card2"],
        foreground=C["text"],
        arrowcolor=C["muted"],
        bordercolor=C["line"],
        lightcolor=C["card2"],
        darkcolor=C["card2"],
        padding=4,
    )
    style.map(
        "Dark.TCombobox",
        fieldbackground=[("readonly", C["card2"]), ("disabled", C["card2"])],
        foreground=[("readonly", C["text"])],
        background=[("active", C["hover"])],
        arrowcolor=[("active", C["accent"])],
    )
    style.configure(
        "Accent.Horizontal.TProgressbar",
        troughcolor=C["card2"],
        background=C["accent"],
        bordercolor=C["card2"],
        lightcolor=C["accent"],
        darkcolor=C["accent"],
    )
    style.configure("Dark.TScale", background=C["card"], troughcolor=C["card2"])


class ScrollArea(tk.Frame):
    def __init__(self, parent, bg=None):
        super().__init__(parent, bg=bg or C["bg"])
        self.canvas = tk.Canvas(self, bg=bg or C["bg"], highlightthickness=0, bd=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview, style="Dark.Vertical.TScrollbar")
        self.inner = tk.Frame(self.canvas, bg=bg or C["bg"])
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vsb.pack(side="right", fill="y")
        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Enter>", lambda e: self.canvas.bind_all("<MouseWheel>", self._wheel))
        self.canvas.bind("<Leave>", lambda e: self.canvas.unbind_all("<MouseWheel>"))

    def _on_inner(self, _=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, event):
        self.canvas.itemconfigure(self._win, width=event.width)

    def _wheel(self, event):
        try:
            self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        except tk.TclError:
            pass

    def to_top(self):
        try:
            self.canvas.yview_moveto(0)
        except tk.TclError:
            pass


# --------------------------------------------------------------------------------
# 弹窗
# --------------------------------------------------------------------------------
def _modal(app, title, width, height):
    top = tk.Toplevel(app.root)
    top.title(title)
    top.configure(bg=C["bg"])
    top.resizable(False, False)
    top.transient(app.root)
    top.attributes("-topmost", True)
    top.update_idletasks()
    rx, ry = app.root.winfo_rootx(), app.root.winfo_rooty()
    rw, rh = app.root.winfo_width(), app.root.winfo_height()
    x = rx + max(0, (rw - width) // 2)
    y = ry + max(0, (rh - height) // 3)
    top.geometry("%dx%d+%d+%d" % (width, height, max(0, x), max(0, y)))
    return top


class TextDialog:
    def __init__(self, app, title, prompt, password=False, initial="", ok_text="确定"):
        self.result = None
        top = _modal(app, title, 430, 210)
        self.top = top
        wrap = tk.Frame(top, bg=C["bg"])
        wrap.pack(fill="both", expand=True, padx=22, pady=18)
        label(wrap, prompt, size=10, wrap=380).pack(anchor="w", pady=(0, 10))
        self.var = tk.StringVar(value=initial)
        self.ent = entry(wrap, width=36, show="●" if password else None, textvariable=self.var)
        self.ent.pack(fill="x", ipady=5)
        self.ent.focus_set()
        btns = tk.Frame(wrap, bg=C["bg"])
        btns.pack(fill="x", pady=(16, 0))
        button(btns, "取消", self._cancel, "ghost").pack(side="right")
        button(btns, ok_text, self._ok, "primary").pack(side="right", padx=(0, 8))
        top.bind("<Return>", lambda e: self._ok())
        top.bind("<Escape>", lambda e: self._cancel())
        top.protocol("WM_DELETE_WINDOW", self._cancel)
        top.grab_set()
        top.wait_window()

    def _ok(self):
        self.result = self.var.get()
        self.top.grab_release()
        self.top.destroy()

    def _cancel(self):
        self.result = None
        self.top.grab_release()
        self.top.destroy()


class InfoDialog:
    def __init__(self, app, title, text, width=620, height=460):
        top = _modal(app, title, width, height)
        self.top = top
        wrap = tk.Frame(top, bg=C["bg"])
        wrap.pack(fill="both", expand=True, padx=18, pady=16)
        box = tk.Frame(wrap, bg=C["card"], highlightbackground=C["line"], highlightthickness=1)
        box.pack(fill="both", expand=True)
        txt = tk.Text(
            box,
            bg=C["card"],
            fg=C["text"],
            font=F(9),
            relief="flat",
            wrap="word",
            padx=12,
            pady=10,
            height=10,
            insertbackground=C["accent"],
        )
        sb = ttk.Scrollbar(box, orient="vertical", command=txt.yview, style="Dark.Vertical.TScrollbar")
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(side="left", fill="both", expand=True)
        txt.insert("1.0", text)
        txt.configure(state="disabled")
        btns = tk.Frame(wrap, bg=C["bg"])
        btns.pack(fill="x", pady=(12, 0))
        button(btns, "关闭", top.destroy, "primary").pack(side="right")
        top.bind("<Escape>", lambda e: top.destroy())
        top.grab_set()
        top.wait_window()


def dialog_ask(app, title, prompt, password=False, initial="", ok_text="确定"):
    return TextDialog(app, title, prompt, password, initial, ok_text).result


def dialog_info(app, title, text):
    InfoDialog(app, title, text)


def dialog_confirm(app, title, message, ok_text="确定", danger=False):
    top = _modal(app, title, 440, 230)
    result = {"v": False}
    wrap = tk.Frame(top, bg=C["bg"])
    wrap.pack(fill="both", expand=True, padx=22, pady=18)
    label(wrap, message, size=10, wrap=380).pack(anchor="w")
    btns = tk.Frame(wrap, bg=C["bg"])
    btns.pack(fill="x", side="bottom", pady=(16, 0))

    def ok():
        result["v"] = True
        top.grab_release()
        top.destroy()

    def no():
        top.grab_release()
        top.destroy()

    button(btns, "取消", no, "ghost").pack(side="right")
    button(btns, ok_text, ok, "danger" if danger else "primary").pack(side="right", padx=(0, 8))
    top.bind("<Escape>", lambda e: no())
    top.protocol("WM_DELETE_WINDOW", no)
    top.grab_set()
    top.wait_window()
    return result["v"]


# --------------------------------------------------------------------------------
# 主应用
# --------------------------------------------------------------------------------
class App:
    def __init__(self, cfg, start_hidden=True, selftest=False):
        self.cfg = cfg
        self.selftest = selftest
        self.events = queue.Queue()
        self.current_view = "home"
        self.view_token = 0
        self.parent_unlocked = False
        self.lock_win = None
        self._cpu_prev = cpu_times_raw()
        self._net_prev = net_io()
        self._net_prev_at = time.time()
        self._night_light = int(cfg.get("night_light", 0) or 0)
        self._clip_last = ""
        self._reminder_seen = {}
        apply_palette(cfg.get("theme") or "midnight")

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("%s v%s" % (APP_NAME, VERSION))
        self.root.configure(bg=C["bg"])
        self.root.minsize(980, 640)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<F5>", lambda e: self.refresh_view())
        style_ttk()
        try:
            self.root.option_add("*TCombobox*Listbox.background", C["card2"])
            self.root.option_add("*TCombobox*Listbox.foreground", C["text"])
            self.root.option_add("*TCombobox*Listbox.selectBackground", C["accent"])
            self.root.option_add("*TCombobox*Listbox.selectForeground", "#08111f")
        except tk.TclError:
            pass
        self._build_shell()
        self._center(int(cfg.get("window.w", 1120) or 1120), int(cfg.get("window.h", 740) or 740))
        self.root.after(140, self._pump)
        self.root.after(200, self._start_timers)
        self.show_home()

    # -- 基础设施 ----------------------------------------------------------
    def _center(self, w, h):
        sw, sh = screen_size()
        w = min(w, max(900, sw - 120))
        h = min(h, max(600, sh - 100))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 3)
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))

    def post_event(self, ev):
        self.events.put(ev)

    def post(self, fn):
        self.events.put(("call", fn))

    def run_bg(self, fn, on_done=None, busy=None):
        """在后台线程跑 fn，完成后回到主线程执行 on_done(结果)。"""
        widgets = list(busy or [])
        for w in widgets:
            try:
                w.configure(state="disabled")
            except tk.TclError:
                pass

        def finish(result=None, error=None):
            for w in widgets:
                try:
                    w.configure(state="normal")
                except tk.TclError:
                    pass
            if error is not None:
                self.toast("操作失败：%s" % error)
                return
            if on_done:
                try:
                    on_done(result)
                except Exception:
                    log("回调异常: %s" % traceback.format_exc())

        def worker():
            try:
                r = fn()
            except Exception as e:
                log("后台任务异常: %s" % traceback.format_exc())
                self.post(lambda: finish(None, e))
                return
            self.post(lambda: finish(r))

        threading.Thread(target=worker, daemon=True).start()

    def _pump(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "call":
                    try:
                        ev[1]()
                    except Exception:
                        log("UI 回调异常: %s" % traceback.format_exc())
                elif kind == "show":
                    self.show_window()
                elif kind == "quit":
                    self.quit_app(force=True)
                elif kind == "notice":
                    self.toast(ev[1])
                elif kind == "lock":
                    self.show_lock(ev[1], ev[2] if len(ev) > 2 else "manual")
                elif kind == "refresh":
                    self.refresh_view()
        except queue.Empty:
            pass
        self.root.after(140, self._pump)

    def toast(self, msg):
        try:
            self.status_lbl.configure(text=str(msg))
        except (tk.TclError, AttributeError):
            pass
        log(msg)

    def _start_timers(self):
        self.root.after(1000, self._tick_clock)

    def _tick_clock(self):
        # 提醒事项检查
        try:
            self._check_reminders()
        except Exception:
            pass
        self.root.after(20000, self._tick_clock)

    def _check_reminders(self):
        import time as _t

        now = datetime.datetime.now()
        key = now.strftime("%Y-%m-%d %H:%M")
        for r in self.cfg.get("reminders") or []:
            if r.get("done"):
                continue
            if r.get("at") == key and not self._reminder_seen.get(key + r.get("text", "")):
                self._reminder_seen[key + r.get("text", "")] = True
                info = "提醒：%s" % r.get("text", "")
                self.toast(info)
                try:
                    self.root.bell()
                except tk.TclError:
                    pass
                self.show_window()
                dialog_info(self, "提醒事项", info)

    # -- 外壳 --------------------------------------------------------------
    def _build_shell(self):
        self.shell = tk.Frame(self.root, bg=C["bg"])
        self.shell.pack(fill="both", expand=True)
        self._build_sidebar()
        self._build_main()

    def _build_sidebar(self):
        sb = tk.Frame(self.shell, bg=C["panel"], width=224)
        sb.pack(side="left", fill="y")
        sb.pack_propagate(False)
        self.sidebar = sb

        brand = tk.Frame(sb, bg=C["panel"])
        brand.pack(fill="x", padx=20, pady=(22, 18))
        logo = tk.Frame(brand, bg=C["accent"], width=38, height=38)
        logo.pack(side="left")
        logo.pack_propagate(False)
        tk.Label(logo, text="云", bg=C["accent"], fg="#08111f", font=F(15, "bold")).pack(expand=True)
        box = tk.Frame(brand, bg=C["panel"])
        box.pack(side="left", padx=(10, 0))
        label(box, "云桌管家", size=12, weight="bold").pack(anchor="w")
        hint(box, "v" + VERSION).pack(anchor="w")

        hint(sb, "  导航").pack(anchor="w", padx=20, pady=(4, 6))
        self.nav_items = {}
        for cid, name, badge, _sub in CATEGORIES:
            item = tk.Frame(sb, bg=C["panel"], cursor="hand2")
            item.pack(fill="x", padx=12, pady=2)
            bar = tk.Frame(item, bg=C["panel"], width=3)
            bar.pack(side="left", fill="y")
            inner = tk.Frame(item, bg=C["panel"])
            inner.pack(side="left", fill="x", expand=True, padx=(10, 0), pady=8)
            ic = tk.Label(inner, text=badge, bg=C["panel"], fg=C["muted"], font=F(11, "bold"), width=2)
            ic.pack(side="left")
            tx = tk.Label(inner, text=name, bg=C["panel"], fg=C["text"], font=F(10), anchor="w")
            tx.pack(side="left", padx=(6, 0))
            for w in (item, inner, ic, tx, bar):
                w.bind("<Button-1>", lambda e, c=cid: self.open_category(c))
                w.bind("<Enter>", lambda e, it=item, inn=inner, i=ic, t=tx: self._nav_hover(it, inn, i, t, True))
                w.bind("<Leave>", lambda e, it=item, inn=inner, i=ic, t=tx: self._nav_hover(it, inn, i, t, False))
            self.nav_items[cid] = {"frame": item, "inner": inner, "bar": bar, "icon": ic, "text": tx}

        bottom = tk.Frame(sb, bg=C["panel"])
        bottom.pack(side="bottom", fill="x", pady=14, padx=16)
        self.admin_lbl = label(bottom, "", size=9, fg=C["muted"])
        self.admin_lbl.pack(anchor="w", pady=(0, 6))
        self.lock_lbl = label(bottom, "", size=9, fg=C["muted"])
        self.lock_lbl.pack(anchor="w", pady=(0, 8))
        b1 = button(bottom, "隐藏到后台", self.hide_window, "ghost", pady=5)
        b1.pack(fill="x")
        b2 = button(bottom, "退出管家", self.quit_app, "link", pady=4)
        b2.pack(fill="x", pady=(4, 0))
        self._refresh_sidebar_status()

    def _nav_hover(self, item, inner, ic, tx, on):
        active = item.cget("bg") == C["hover"]
        bg = C["hover"] if on else (C["hover"] if active else C["panel"])
        for w in (item, inner):
            w.configure(bg=bg)
        ic.configure(bg=bg)
        tx.configure(bg=bg)

    def _refresh_sidebar_status(self):
        if not hasattr(self, "admin_lbl"):
            return
        self.admin_lbl.configure(text=("● 管理员权限" if is_admin() else "○ 普通权限（部分功能需管理员）"),
                                 fg=C["ok"] if is_admin() else C["warn"])
        p = self.cfg.get("parental") or {}
        if p.get("enabled"):
            self.lock_lbl.configure(text="● 家长管制已开启", fg=C["accent"])
        else:
            self.lock_lbl.configure(text="○ 家长管制未开启", fg=C["muted"])

    def _build_main(self):
        main = tk.Frame(self.shell, bg=C["bg"])
        main.pack(side="left", fill="both", expand=True)
        self.main = main

        top = tk.Frame(main, bg=C["bg"])
        top.pack(fill="x", padx=24, pady=(18, 6))
        left = tk.Frame(top, bg=C["bg"])
        left.pack(side="left", fill="x", expand=True)
        self.title_lbl = label(left, "首页", size=17, weight="bold")
        self.title_lbl.pack(anchor="w")
        self.sub_lbl = hint(left, "")
        self.sub_lbl.pack(anchor="w", pady=(2, 0))
        right = tk.Frame(top, bg=C["bg"])
        right.pack(side="right")
        button(right, "刷新", self.refresh_view, "ghost", pady=5).pack(side="right", padx=(8, 0))
        button(right, "隐藏", self.hide_window, "ghost", pady=5).pack(side="right")

        status = tk.Frame(main, bg=C["panel"], height=26)
        status.pack(fill="x", side="bottom")
        status.pack_propagate(False)
        self.status_lbl = tk.Label(status, text="就绪 · 左键+右键 同时按住可随时唤出", bg=C["panel"],
                                   fg=C["muted"], font=F(9), anchor="w")
        self.status_lbl.pack(side="left", padx=16)
        self.clock_lbl = tk.Label(status, text="", bg=C["panel"], fg=C["muted"], font=F(9))
        self.clock_lbl.pack(side="right", padx=16)
        self._update_clock()

        body = tk.Frame(main, bg=C["bg"])
        body.pack(fill="both", expand=True, padx=(24, 12), pady=(6, 6))
        self.scroll = ScrollArea(body)
        self.scroll.pack(fill="both", expand=True)

    def _update_clock(self):
        try:
            self.clock_lbl.configure(text=datetime.datetime.now().strftime("%Y-%m-%d  %H:%M:%S"))
        except (tk.TclError, AttributeError):
            return
        self.root.after(1000, self._update_clock)

    # -- 视图切换 ----------------------------------------------------------
    def _set_nav(self, cat):
        for cid, parts in self.nav_items.items():
            active = cid == cat
            bg = C["hover"] if active else C["panel"]
            for w in (parts["frame"], parts["inner"]):
                w.configure(bg=bg)
            parts["icon"].configure(bg=bg, fg=C["accent"] if active else C["muted"])
            parts["text"].configure(bg=bg, fg=C["text"] if active else C["muted"])
            parts["bar"].configure(bg=C["accent"] if active else C["panel"])

    def _clear(self):
        self.view_token += 1
        for w in self.scroll.inner.winfo_children():
            w.destroy()

    def refresh_view(self):
        view = self.current_view
        if view.startswith("feat:"):
            self.open_feature(view.split(":", 1)[1], remember=False)
        elif view.startswith("cat:"):
            self.open_category(view.split(":", 1)[1])
        else:
            self.show_home()

    def switch_view(self, name):
        self.current_view = name

    def show_home(self):
        self.switch_view("home")
        self._set_nav("home")
        self._clear()
        self.title_lbl.configure(text="首页")
        self.sub_lbl.configure(text="%s · 左键+右键 同时按住，随时唤出我" % datetime.datetime.now().strftime("%Y年%m月%d日"))
        root = self.scroll.inner
        pad = tk.Frame(root, bg=C["bg"])
        pad.pack(fill="both", expand=True, padx=(0, 10))

        # 问候 + 快捷操作
        hello = tk.Frame(pad, bg=C["bg"])
        hello.pack(fill="x", pady=(6, 10))
        hour = datetime.datetime.now().hour
        greet = "凌晨好" if hour < 6 else "早上好" if hour < 11 else "中午好" if hour < 13 else "下午好" if hour < 18 else "晚上好"
        name = os.environ.get("USERNAME", "")
        tb = tk.Frame(hello, bg=C["bg"])
        tb.pack(side="left")
        label(tb, "%s，%s" % (greet, name), size=16, weight="bold").pack(anchor="w")
        hint(tb, "系统状态一目了然，点一下就能开干。").pack(anchor="w", pady=(2, 0))
        quick = tk.Frame(hello, bg=C["bg"])
        quick.pack(side="right")
        button(quick, "一键清理", lambda: self.open_feature("oneclick"), "primary", pady=7).pack(side="right", padx=(8, 0))
        button(quick, "内存释放", lambda: self.open_feature("memboost"), "ghost", pady=7).pack(side="right")

        # 状态卡片
        stats = tk.Frame(pad, bg=C["bg"])
        stats.pack(fill="x", pady=(2, 10))
        for i in range(4):
            stats.columnconfigure(i, weight=1, uniform="stat")
        self.stat_widgets = {}
        specs = [("cpu", "CPU 占用", "0%"), ("mem", "内存占用", "0%"), ("disk", "C 盘剩余", "0 GB"), ("up", "本次开机", "0 分钟")]
        for idx, (key, title, init) in enumerate(specs):
            box = tk.Frame(stats, bg=C["card"], highlightbackground=C["line"], highlightthickness=1)
            box.grid(row=0, column=idx, sticky="nsew", padx=(0 if idx == 0 else 8, 0))
            inner = tk.Frame(box, bg=C["card"])
            inner.pack(fill="both", expand=True, padx=14, pady=12)
            hint(inner, title).pack(anchor="w")
            val = label(inner, init, size=19, weight="bold")
            val.pack(anchor="w", pady=(4, 0))
            bar = tk.Canvas(inner, height=4, bg=C["card2"], highlightthickness=0)
            bar.pack(fill="x", pady=(8, 0))
            self.stat_widgets[key] = {"value": val, "bar": bar, "box": box}

        # 常用功能
        label(pad, "常用功能", size=12, weight="bold").pack(anchor="w", pady=(8, 8))
        grid = tk.Frame(pad, bg=C["bg"])
        grid.pack(fill="x")
        for i in range(3):
            grid.columnconfigure(i, weight=1, uniform="t")
        favs = ["oneclick", "maintenance", "appblock", "pomodoro", "nightlight", "proc"]
        for i, fid in enumerate(favs):
            if fid in FEATURE_MAP:
                self._tile(grid, FEATURE_MAP[fid], i // 3, i % 3)

        label(pad, "全部功能", size=12, weight="bold").pack(anchor="w", pady=(16, 8))
        allgrid = tk.Frame(pad, bg=C["bg"])
        allgrid.pack(fill="x")
        for i in range(3):
            allgrid.columnconfigure(i, weight=1, uniform="t")
        for i, feat in enumerate(FEATURES):
            self._tile(allgrid, feat, i // 3, i % 3, compact=True)

        self._home_live(self.view_token)

    def _tile(self, parent, feat, r, c, compact=False):
        badge_colors = {"clean": C["ok"], "monitor": C["accent"], "parent": C["warn"], "fun": C["accent2"], "system": C["muted"]}
        bg = C["card"]
        box = tk.Frame(parent, bg=bg, highlightbackground=C["line"], highlightthickness=1, cursor="hand2")
        box.grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else 8, 0), pady=(0, 8))
        inner = tk.Frame(box, bg=bg)
        inner.pack(fill="both", expand=True, padx=13, pady=(11, 11))
        head = tk.Frame(inner, bg=bg)
        head.pack(fill="x")
        badge = tk.Frame(head, bg=badge_colors.get(feat["cat"], C["accent"]), width=24, height=24)
        badge.pack(side="left")
        badge.pack_propagate(False)
        bl = tk.Label(badge, text=feat["badge"], bg=badge_colors.get(feat["cat"], C["accent"]), fg="#08111f", font=F(10, "bold"))
        bl.pack(expand=True)
        tl = tk.Label(head, text=feat["title"], bg=bg, fg=C["text"], font=F(10, "bold"), anchor="w")
        tl.pack(side="left", padx=(8, 0))
        dl = tk.Label(inner, text=feat["desc"], bg=bg, fg=C["muted"], font=F(9), anchor="w", justify="left",
                      wraplength=250 if not compact else 230)
        dl.pack(anchor="w", pady=(7, 0))

        widgets = [box, inner, head, tl, dl]

        def enter(_=None):
            for w in widgets:
                w.configure(bg=C["hover"])
            box.configure(highlightbackground=C["accent"])

        def leave(_=None):
            for w in widgets:
                w.configure(bg=C["card"])
            box.configure(highlightbackground=C["line"])

        def click(_=None):
            self.open_feature(feat["id"])

        for w in widgets:
            w.bind("<Button-1>", click)
            w.bind("<Enter>", enter)
            w.bind("<Leave>", leave)

    def _animate_bar(self, canvas, percent, color=None):
        try:
            w = max(1, canvas.winfo_width())
            canvas.delete("all")
            canvas.configure(bg=C["card2"])
            canvas.create_rectangle(0, 0, max(2, int(w * percent / 100.0)), 4,
                                    fill=color or C["accent"], outline="")
        except tk.TclError:
            pass

    def _home_live(self, token):
        if token != self.view_token or self.current_view != "home":
            return
        try:
            cur = cpu_times_raw()
            pct = cpu_percent_from(self._cpu_prev, cur)
            self._cpu_prev = cur
            mem = mem_status()
            disks = disk_usage_all()
            cdisk = next((d for d in disks if d["drive"].upper().startswith("C")), disks[0] if disks else None)
            up = uptime_seconds()
            self.stat_widgets["cpu"]["value"].configure(text="%.0f%%" % pct)
            self._animate_bar(self.stat_widgets["cpu"]["bar"], pct,
                              C["danger"] if pct > 85 else C["warn"] if pct > 60 else C["ok"])
            self.stat_widgets["mem"]["value"].configure(text="%d%%" % mem["percent"])
            self._animate_bar(self.stat_widgets["mem"]["bar"], mem["percent"],
                              C["danger"] if mem["percent"] > 88 else C["accent"])
            if cdisk:
                self.stat_widgets["disk"]["value"].configure(text=human_size(cdisk["free"]))
                self._animate_bar(self.stat_widgets["disk"]["bar"], cdisk["percent"],
                                  C["danger"] if cdisk["percent"] > 92 else C["ok"])
            self.stat_widgets["up"]["value"].configure(text=human_duration(up))
            self._animate_bar(self.stat_widgets["up"]["bar"], min(100, up / 86400 * 100), C["accent2"])
        except Exception:
            pass
        self.root.after(1600, lambda: self._home_live(token))

    def open_category(self, cid):
        if cid == "parent" and not self.parent_unlocked:
            if not self.ask_password("进入家长管制"):
                self.toast("密码错误，已取消")
                return
            self.parent_unlocked = True
        self.switch_view("cat:" + cid)
        self._set_nav(cid)
        self._clear()
        name = next((n for c, n, b, s in CATEGORIES if c == cid), "")
        sub = next((s for c, n, b, s in CATEGORIES if c == cid), "")
        self.title_lbl.configure(text=name)
        self.sub_lbl.configure(text=sub)
        root = self.scroll.inner
        pad = tk.Frame(root, bg=C["bg"])
        pad.pack(fill="both", expand=True, padx=(0, 10), pady=(6, 0))
        grid = tk.Frame(pad, bg=C["bg"])
        grid.pack(fill="x")
        for i in range(3):
            grid.columnconfigure(i, weight=1, uniform="t")
        items = [f for f in FEATURES if f["cat"] == cid]
        for i, feat in enumerate(items):
            self._tile(grid, feat, i // 3, i % 3)
        if not items:
            hint(pad, "这个分类还在施工中～").pack(anchor="w", pady=20)
        self.scroll.to_top()

    def open_feature(self, fid, remember=True):
        feat = FEATURE_MAP.get(fid)
        if not feat:
            self.toast("功能不存在：%s" % fid)
            return
        if feat["cat"] == "parent" and not self.parent_unlocked:
            if not self.ask_password("家长验证"):
                self.toast("密码错误")
                return
            self.parent_unlocked = True
        self.switch_view("feat:" + fid)
        self._set_nav(feat["cat"])
        self._clear()
        self.title_lbl.configure(text=feat["title"])
        self.sub_lbl.configure(text=feat["desc"])
        root = self.scroll.inner
        pad = tk.Frame(root, bg=C["bg"])
        pad.pack(fill="both", expand=True, padx=(0, 10), pady=(4, 0))

        back = tk.Frame(pad, bg=C["bg"])
        back.pack(fill="x", pady=(0, 10))
        button(back, "← 返回", lambda: self.open_category(feat["cat"]), "link", pady=2, padx=0).pack(side="left")

        body = tk.Frame(pad, bg=C["bg"])
        body.pack(fill="both", expand=True)
        try:
            feat["fn"](self, body)
        except Exception as e:
            log("面板构建失败 %s: %s" % (fid, traceback.format_exc()))
            hint(body, "这个功能加载出错了：%s" % e).pack(anchor="w", pady=12)
        self.scroll.to_top()

    # -- 窗口显示/隐藏 ------------------------------------------------------
    def show_window(self):
        if self.lock_win is not None:
            try:
                self.lock_win.lift()
            except tk.TclError:
                pass
            return
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(320, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
        except tk.TclError:
            pass

    def hide_window(self):
        try:
            self.root.withdraw()
        except tk.TclError:
            pass

    def on_close(self):
        if self.cfg.get("close_to_tray", True):
            self.hide_window()
            self.toast("已隐藏到后台，左键+右键 可再次唤出")
        else:
            self.quit_app()

    def rebuild(self):
        """主题/字号变化后重建外壳。"""
        try:
            self.shell.destroy()
        except tk.TclError:
            pass
        apply_palette(self.cfg.get("theme") or "midnight")
        style_ttk()
        self.root.configure(bg=C["bg"])
        self._build_shell()
        self.refresh_view()

    def quit_app(self, force=False):
        p = self.cfg.get("parental") or {}
        if p.get("enabled") and not force and not self.parent_unlocked:
            if not self.ask_password("退出验证", "家长管制开启中，请输入家长密码退出："):
                self.toast("已取消退出")
                return
        try:
            if self._night_light:
                set_gamma(0)
            self.cfg.save()
        except Exception:
            pass
        log("正常退出")
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    # -- 密码 --------------------------------------------------------------
    def ask_password(self, title="家长验证", prompt=""):
        if not prompt:
            prompt = "请输入家长密码：" if self.cfg.get("password.hash") else "请输入家长密码（首次使用默认 1234）："
        pwd = dialog_ask(self, title, prompt, password=True)
        if pwd is None:
            return False
        return verify_password(self.cfg, pwd)

    # -- 锁屏覆盖层 --------------------------------------------------------
    def show_lock(self, reason, kind="manual"):
        if self.lock_win is not None:
            try:
                self.lock_win.lift()
                return
            except tk.TclError:
                self.lock_win = None
        win = tk.Toplevel(self.root)
        self.lock_win = win
        # 主窗口处于隐藏状态时，Toplevel 可能跟着不显示，先临时显示再盖上锁屏
        was_hidden = str(self.root.state()) == "withdrawn"
        if was_hidden:
            try:
                self.root.deiconify()
            except tk.TclError:
                pass
        win.overrideredirect(True)
        sw, sh = screen_size()
        win.geometry("%dx%d+0+0" % (sw, sh))
        win.configure(bg="#070a10")
        win.attributes("-topmost", True)
        stage = tk.Frame(win, bg="#070a10")
        stage.place(relx=0.5, rely=0.44, anchor="center")

        clock_lbl = tk.Label(stage, text="", font=("Consolas", 76, "bold"), bg="#070a10", fg="#e8eefb")
        clock_lbl.pack()
        wd = "星期" + "一二三四五六日"[datetime.datetime.now().weekday()]
        tk.Label(stage, text="%s  %s" % (datetime.datetime.now().strftime("%Y年%m月%d日"), wd),
                 font=F(11), bg="#070a10", fg="#6b7c96").pack(pady=(0, 26))
        tk.Label(stage, text=reason, font=F(14, "bold"), bg="#070a10", fg="#e8eefb",
                 wraplength=720, justify="center").pack(pady=(0, 22))
        tk.Label(stage, text="输入家长密码解锁 · 云桌管家", font=F(9), bg="#070a10", fg="#5b6b85").pack(pady=(0, 10))

        rowf = tk.Frame(stage, bg="#070a10")
        rowf.pack()
        var = tk.StringVar()
        ent = tk.Entry(rowf, textvariable=var, show="●", font=F(12), width=18, bg="#111823", fg="#e8eefb",
                       insertbackground=C["accent"], relief="flat", justify="center")
        ent.pack(side="left", ipady=7)

        msg = tk.Label(stage, text="", font=F(9), bg="#070a10", fg="#5b6b85")
        msg.pack(pady=(10, 0))

        def tick_clock():
            try:
                if not win.winfo_exists():
                    return
                clock_lbl.configure(text=datetime.datetime.now().strftime("%H:%M"))
                win.after(1000, tick_clock)
            except tk.TclError:
                return

        tick_clock()

        def unlock(_=None):
            if verify_password(self.cfg, var.get()):
                self.cfg.set("parental.unlock_until", time.time() + 1800)
                win.grab_release()
                win.destroy()
                self.lock_win = None
                if was_hidden:
                    if kind == "manual":
                        self.show_window()
                    else:
                        self.hide_window()
                self.toast("已解锁（30 分钟内不再锁定）")
            else:
                var.set("")
                msg.configure(text="密码不对，再试一次～", fg=C["danger"])
                try:
                    win.bell()
                except tk.TclError:
                    pass

        b = button(stage, "解 锁", unlock, "primary", padx=30, pady=8)
        b.pack(pady=(16, 0))
        ent.bind("<Return>", unlock)
        win.bind("<Escape>", lambda e: "break")
        win.protocol("WM_DELETE_WINDOW", lambda: None)
        try:
            win.grab_set()
        except tk.TclError:
            pass
        ent.focus_force()
        win.lift()


# ================================================================================
#                          界面工具（表格 / 文本框）
# ================================================================================
def tree_view(parent, columns, height=9):
    wrap = tk.Frame(parent, bg=C["card"])
    tree = ttk.Treeview(wrap, columns=[c[0] for c in columns], show="headings",
                        style="Dark.Treeview", height=height)
    for name, width in columns:
        tree.heading(name, text=name)
        tree.column(name, width=width, anchor="w", stretch=True)
    vsb = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview, style="Dark.Vertical.TScrollbar")
    tree.configure(yscrollcommand=vsb.set)
    tree.pack(side="left", fill="both", expand=True)
    vsb.pack(side="right", fill="y")
    return wrap, tree


def textbox(parent, height=9):
    wrap = tk.Frame(parent, bg=C["card2"], highlightbackground=C["line"], highlightthickness=1)
    txt = tk.Text(wrap, height=height, bg=C["card2"], fg=C["text"], font=F(9), relief="flat",
                  wrap="word", padx=10, pady=8, insertbackground=C["accent"])
    vsb = ttk.Scrollbar(wrap, orient="vertical", command=txt.yview, style="Dark.Vertical.TScrollbar")
    txt.configure(yscrollcommand=vsb.set)
    vsb.pack(side="right", fill="y")
    txt.pack(side="left", fill="both", expand=True)
    return wrap, txt


def btnrow(parent, pady=(10, 0)):
    f = tk.Frame(parent, bg=parent["bg"])
    f.pack(fill="x", pady=pady)
    return f


def write_text(txt, lines):
    try:
        txt.configure(state="normal")
        txt.delete("1.0", "end")
        txt.insert("1.0", "\n".join(lines) if isinstance(lines, (list, tuple)) else str(lines))
        txt.configure(state="disabled")
    except tk.TclError:
        pass


def open_in_explorer(path, select=False):
    if not path:
        return
    path = os.path.abspath(path)
    try:
        if select and os.path.exists(path):
            subprocess.Popen(["explorer", "/select,", path], creationflags=no_window())
        elif os.path.isdir(path):
            subprocess.Popen(["explorer", path], creationflags=no_window())
        else:
            open_path(os.path.dirname(path))
    except OSError:
        open_path(os.path.dirname(path))


# ================================================================================
#                                清理加速
# ================================================================================
@feature("oneclick", "clean", "一键清理缓存", "净", "临时文件 / 浏览器缓存 / 回收站 / DNS 一把清", "最常用")
def panel_oneclick(app, p):
    body = card(p, "清理项目", "取消勾选不想清理的项目；显示“不存在”的目录会自动跳过。")
    grid = tk.Frame(body, bg=C["card"])
    grid.pack(fill="x")
    grid.columnconfigure(0, weight=1)
    grid.columnconfigure(1, weight=1)
    targets = cache_targets()
    vars = {}
    for i, (key, name, path, note, default_on) in enumerate(targets):
        exists = os.path.isdir(path)
        var = tk.BooleanVar(value=exists and default_on)
        cb = checkbox(grid, name, var)
        cb.grid(row=i // 2, column=i % 2, sticky="w", pady=1)
        if not exists:
            cb.configure(fg=C["muted"])
        vars[key] = (var, path, name)

    opt = card(p, "附加动作", "这三项几乎总能安全地做，建议保持勾选。")
    r_recycle = tk.BooleanVar(value=True)
    r_dns = tk.BooleanVar(value=True)
    r_recent = tk.BooleanVar(value=False)
    checkbox(opt, "清空回收站", r_recycle).pack(anchor="w")
    checkbox(opt, "刷新 DNS 缓存（清掉被改坏的域名记录）", r_dns).pack(anchor="w")
    checkbox(opt, "清空“最近使用的文档”列表", r_recent).pack(anchor="w")

    act = card(p, "开始动手", "清理不会动你的文档、照片、聊天记录。")
    row = btnrow(act)
    prog = ttk.Progressbar(row, style="Accent.Horizontal.TProgressbar", length=260, mode="determinate")
    prog.pack(side="right", padx=(0, 0))
    b_clean = button(row, "开始清理", lambda: do_clean(), "primary")
    b_clean.pack(side="left")
    b_scan = button(row, "先扫一扫", lambda: do_scan(), "ghost")
    b_scan.pack(side="left", padx=(8, 0))
    b_all = button(row, "全选 / 全不选", lambda: toggle_all(), "link", padx=6)
    b_all.pack(side="left", padx=(6, 0))
    total_lbl = label(act, "还没扫描。点“先扫一扫”看看能释放多少空间。", size=9, fg=C["muted"])
    total_lbl.pack(anchor="w", pady=(8, 0))

    res_wrap, res_txt = textbox(p, height=9)
    res_wrap.pack(fill="x", pady=(0, 12))
    write_text(res_txt, ["清理结果会显示在这里。"])

    def selected():
        return [(k, path, name) for k, (v, path, name) in vars.items() if v.get()]

    def toggle_all():
        any_on = any(v.get() for v, _, _ in vars.values())
        for k, (v, path, name) in vars.items():
            v.set(not any_on and os.path.isdir(path))

    def do_scan():
        sel = selected()
        if not sel:
            app.toast("先勾选至少一项吧")
            return
        total_lbl.configure(text="正在统计大小…", fg=C["muted"])
        prog.configure(value=0, maximum=max(1, len(sel)))

        def work():
            out = []
            for idx, (k, path, name) in enumerate(sel):
                size, cnt = target_size(k, path)
                out.append((name, size, cnt))
                app.post(lambda i=idx: prog.configure(value=i + 1))
            return out

        def done(out):
            tot = sum(x[1] for x in out)
            total_lbl.configure(text="可释放约 %s（%d 项）" % (human_size(tot), len(out)), fg=C["accent"])
            lines = ["扫描完成：共约 %s\n" % human_size(tot)]
            for name, size, cnt in out:
                lines.append("  %-22s %10s   %d 个文件" % (name, human_size(size), cnt))
            write_text(res_txt, lines)

        app.run_bg(work, done, busy=[b_scan, b_clean])

    def do_clean():
        sel = selected()
        if not sel:
            app.toast("先勾选至少一项吧")
            return
        if not dialog_confirm(app, "确认清理", "将清理 %d 个缓存目录，并%s%s。\n确定继续吗？" % (
                len(sel),
                "清空回收站、" if r_recycle.get() else "",
                "刷新 DNS" if r_dns.get() else "完成收尾"), ok_text="开始清理"):
            return
        before = free_space()
        total_lbl.configure(text="正在清理，请稍候…", fg=C["warn"])
        prog.configure(value=0, maximum=max(1, len(sel) + 2))

        def work():
            lines = []
            freed = 0
            failed = 0
            for idx, (k, path, name) in enumerate(sel):
                f, bad = clean_target(k, path)
                freed += f
                failed += bad
                lines.append("✔ %s：释放 %s%s" % (name, human_size(f), ("（%d 个文件被占用）" % bad) if bad else ""))
                app.post(lambda i=idx: prog.configure(value=i + 1))
            if r_recycle.get():
                size = recycle_bin_size()
                ok = empty_recycle_bin()
                freed += size if ok else 0
                lines.append(("✔ " if ok else "✘ ") + "回收站：%s" % (human_size(size) if ok else "清空失败"))
            if r_dns.get():
                ok, msg = flush_dns()
                lines.append(("✔ " if ok else "✘ ") + "DNS 缓存已刷新")
            if r_recent.get():
                f, _ = clean_recent()
                freed += f
                lines.append("✔ 最近文档列表已清空")
            return lines, freed, failed, before

        def done(pack):
            lines, freed, failed, before = pack
            after = free_space()
            delta = max(0, after - before)
            head = ["清理完成！共释放 %s（磁盘可用空间 +%s）" % (human_size(freed), human_size(delta)), ""]
            if failed:
                head.append("提示：有 %d 个文件正被程序占用，跳过即可。\n" % failed)
            write_text(res_txt, head + lines)
            total_lbl.configure(text="✔ 已释放 %s" % human_size(freed), fg=C["ok"])
            prog.configure(value=prog.cget("maximum"))
            app.toast("清理完成，释放 %s" % human_size(freed))

        app.run_bg(work, done, busy=[b_scan, b_clean])


@feature("maintenance", "clean", "系统维护修复", "修", "回收站 / 图标缓存 / 组件存储，修修补补", "")
def panel_maintenance(app, p):
    body = card(p, "一键维护动作", "都是 Windows 官方的维护命令，安全、可重复执行。")
    wrap, txt = textbox(body, height=6)
    write_text(txt, ["点下面的按钮，结果会显示在这里。"])
    wrap.pack(fill="x", pady=(0, 10))

    def do(action):
        restart_ok = False
        if action == "icon":
            restart_ok = dialog_confirm(app, "重建图标缓存",
                                        "将删除图标缓存数据库，需要重启“资源管理器”才会生效。\n这一步会执行吗？",
                                        ok_text="继续")

        def work():
            lines = []
            if action == "recycle":
                size = recycle_bin_size()
                ok = empty_recycle_bin()
                lines.append(("✔ " if ok else "✘ ") + "回收站已清空（%s）" % human_size(size))
            elif action == "dns":
                ok, out = flush_dns()
                lines.append(("✔ " if ok else "✘ ") + "DNS 缓存已刷新")
            elif action == "icon":
                if not restart_ok:
                    return ["已取消。"]
                ok = flush_icon_cache()
                restart_explorer()
                lines.append(("✔ " if ok else "✘ ") + "图标缓存已重建，资源管理器已重启")
            elif action == "recent":
                freed, _ = clean_recent()
                lines.append("✔ 最近文档记录已清空（%s）" % human_size(freed))
            elif action == "component":
                lines.append("正在执行 DISM 组件清理，可能需要几分钟…")
                rc, out, err = run_cmd(["dism", "/Online", "/Cleanup-Image", "/StartComponentCleanup"], timeout=1800)
                lines.append(("✔ 完成" if rc == 0 else "✘ 失败（需要管理员权限）") + "\n" + (out[-1500:] or err[-500:]))
            return lines

        app.run_bg(work, lambda lines: write_text(txt, lines))

    grid = tk.Frame(body, bg=C["card"])
    grid.pack(fill="x")
    actions = [
        ("清空回收站", "recycle", "ghost"),
        ("刷新 DNS 缓存", "dns", "ghost"),
        ("重建图标缓存", "icon", "ghost"),
        ("清理最近文档", "recent", "ghost"),
        ("组件存储深度清理（管理员）", "component", "ghost"),
    ]
    for i, (name, key, kind) in enumerate(actions):
        b = button(grid, name, lambda k=key: do(k), kind, pady=6)
        b.grid(row=i // 3, column=i % 3, sticky="w", padx=(0, 8), pady=4)
    for i in range(3):
        grid.columnconfigure(i, weight=1)

    extra = card(p, "系统信息速查", "")
    info = system_summary()
    for k in ("系统", "CPU", "内存", "显卡", "主板"):
        if info.get(k):
            row = tk.Frame(extra, bg=C["card"])
            row.pack(fill="x", pady=1)
            tk.Label(row, text=k, width=6, anchor="w", bg=C["card"], fg=C["muted"], font=F(9)).pack(side="left")
            tk.Label(row, text=info[k], anchor="w", bg=C["card"], fg=C["text"], font=F(9)).pack(side="left")


@feature("bigfiles", "clean", "大文件清理", "大", "揪出占地方的大块头，一键送走", "")
def panel_bigfiles(app, p):
    body = card(p, "扫描范围", "只扫描个人文件夹（桌面/下载/文档/图片/视频/音乐），不碰系统目录。")
    row = btnrow(body, (0, 0))
    label(row, "大于", size=10).pack(side="left")
    mb_var = tk.IntVar(value=100)
    tk.Spinbox(row, from_=10, to=10000, increment=50, textvariable=mb_var, width=7, font=F(10),
               bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
               highlightthickness=0).pack(side="left", padx=6, ipady=3)
    label(row, "MB 的文件", size=10).pack(side="left")
    b_scan = button(row, "开始扫描", lambda: scan(), "primary", padx=16)
    b_scan.pack(side="left", padx=(14, 0))
    status_lbl = hint(body, "建议从 100 MB 开始扫，几百 MB 的通常是视频/安装包。")
    status_lbl.pack(anchor="w", pady=(8, 0))

    wrap, tree = tree_view(body, [("大小", 90), ("修改时间", 120), ("路径", 520)], height=11)
    wrap.pack(fill="x", pady=(10, 0))
    found = {"list": []}

    def scan():
        status_lbl.configure(text="扫描中…（文件多的时候要几十秒）", fg=C["warn"])

        def work():
            return scan_big_files(min_mb=int(mb_var.get() or 100), limit=300)

        def done(items):
            found["list"] = items
            tree.delete(*tree.get_children())
            total = 0
            for it in items:
                total += it["size"]
                tree.insert("", "end", values=(human_size(it["size"]),
                                               datetime.datetime.fromtimestamp(it["mtime"]).strftime("%Y-%m-%d %H:%M"),
                                               it["path"]),
                            tags=(it["path"],))
            status_lbl.configure(text="共找到 %d 个文件，合计 %s" % (len(items), human_size(total)), fg=C["accent"])

        app.run_bg(work, done, busy=[b_scan])

    def open_sel():
        sel = tree.selection()
        if sel:
            open_in_explorer(tree.item(sel[0], "tags")[0], select=True)

    def delete_sel():
        sel = tree.selection()
        if not sel:
            app.toast("先选中一个文件")
            return
        path = tree.item(sel[0], "tags")[0]
        if not dialog_confirm(app, "删除文件", "确定永久删除吗？\n\n%s" % path, "永久删除", danger=True):
            return
        try:
            size = file_size(path)
            os.remove(path)
            tree.delete(sel[0])
            app.toast("已删除，释放 %s" % human_size(size))
        except OSError as e:
            app.toast("删除失败：%s" % e)

    btns = btnrow(body)
    button(btns, "打开所在位置", open_sel, "ghost").pack(side="left")
    button(btns, "删除选中文件", delete_sel, "danger").pack(side="left", padx=(8, 0))


@feature("dupes", "clean", "重复文件查找", "重", "同样的东西存了好几份？揪出来只留一份", "")
def panel_dupes(app, p):
    body = card(p, "选择文件夹", "按“大小 → 首段内容 → 完整 MD5”三层比对，结果很可靠。")
    row = btnrow(body, (0, 0))
    path_var = tk.StringVar(value=os.path.expanduser("~"))
    ent = entry(row, width=52, textvariable=path_var)
    ent.pack(side="left", ipady=4)

    def browse():
        d = filedialog.askdirectory(parent=app.root, initialdir=path_var.get() or os.path.expanduser("~"))
        if d:
            path_var.set(d)

    button(row, "浏览…", browse, "ghost").pack(side="left", padx=(8, 0))
    b_scan = button(row, "开始查找", lambda: scan(), "primary")
    b_scan.pack(side="left", padx=(8, 0))
    status_lbl = hint(body, "建议选“图片”“文档”这类文件夹，扫描更快。")
    status_lbl.pack(anchor="w", pady=(8, 0))

    wrap, tree = tree_view(body, [("浪费空间", 100), ("单份大小", 100), ("份数", 60), ("文件", 480)], height=11)
    wrap.pack(fill="x", pady=(10, 0))
    groups = {"g": []}

    def scan():
        root = path_var.get().strip()
        if not os.path.isdir(root):
            app.toast("文件夹不存在")
            return
        status_lbl.configure(text="对比中…", fg=C["warn"])

        def work():
            return find_duplicates(root, min_mb=1, max_files=15000)

        def done(gs):
            groups["g"] = gs
            tree.delete(*tree.get_children())
            for size, paths in gs:
                tree.insert("", "end", values=(human_size(size * (len(paths) - 1)), human_size(size),
                                               len(paths), paths[0]), tags=(len(paths),))
                for extra in paths[1:]:
                    tree.insert("", "end", values=("", "", "", "    └ " + extra), tags=(1,))
            waste = sum(s * (len(ps) - 1) for s, ps in gs)
            status_lbl.configure(text="找到 %d 组重复，最多可省 %s" % (len(gs), human_size(waste)), fg=C["accent"])

        app.run_bg(work, done, busy=[b_scan])

    def delete_extras():
        gs = groups["g"]
        if not gs:
            app.toast("先扫描一下")
            return
        if not dialog_confirm(app, "删除重复副本", "将删除每组中除第一个之外的所有副本，共约 %s。\n此操作不可恢复，确定吗？" %
                              human_size(sum(s * (len(ps) - 1) for s, ps in gs)), "删除副本", danger=True):
            return
        freed = 0
        for size, paths in gs:
            for extra in paths[1:]:
                try:
                    os.remove(extra)
                    freed += size
                except OSError:
                    pass
        app.toast("已删除重复副本，释放 %s" % human_size(freed))
        status_lbl.configure(text="✔ 已释放 %s" % human_size(freed), fg=C["ok"])
        tree.delete(*tree.get_children())
        groups["g"] = []

    btns = btnrow(body)
    button(btns, "删除多余副本", delete_extras, "danger").pack(side="left")
    hint(btns, "   每组保留第一个文件（通常是路径靠前的那个）").pack(side="left")


@feature("diskan", "clean", "磁盘空间分析", "析", "哪个文件夹最占地方？一眼看清", "")
def panel_diskan(app, p):
    body = card(p, "磁盘使用情况", "")
    for d in disk_usage_all():
        row = tk.Frame(body, bg=C["card"])
        row.pack(fill="x", pady=3)
        tk.Label(row, text=d["drive"], width=5, anchor="w", bg=C["card"], fg=C["text"], font=F(10, "bold")).pack(side="left")
        bar = tk.Canvas(row, height=8, bg=C["card2"], highlightthickness=0)
        bar.pack(side="left", fill="x", expand=True, padx=8)
        bar.update_idletasks()

        def draw(c=bar, pct=d["percent"]):
            try:
                w = max(10, c.winfo_width())
                c.delete("all")
                color = C["danger"] if pct > 90 else C["warn"] if pct > 75 else C["ok"]
                c.create_rectangle(0, 0, int(w * pct / 100.0), 8, fill=color, outline="")
            except tk.TclError:
                pass

        bar.after(120, draw)
        tk.Label(row, text="%s / %s（剩 %s）" % (human_size(d["used"]), human_size(d["total"]), human_size(d["free"])),
                 bg=C["card"], fg=C["muted"], font=F(9)).pack(side="right")

    ana = card(p, "文件夹占用排行", "选一个文件夹，看看里面谁最胖。")
    row = btnrow(ana, (0, 0))
    path_var = tk.StringVar(value=os.path.expanduser("~"))
    ent = entry(row, width=48, textvariable=path_var)
    ent.pack(side="left", ipady=4)

    def browse():
        d = filedialog.askdirectory(parent=app.root, initialdir=path_var.get())
        if d:
            path_var.set(d)

    button(row, "浏览…", browse, "ghost").pack(side="left", padx=(8, 0))
    b_go = button(row, "分析", lambda: analyze(), "primary")
    b_go.pack(side="left", padx=(8, 0))
    wrap, tree = tree_view(ana, [("大小", 110), ("占比", 90), ("路径", 470)], height=10)
    wrap.pack(fill="x", pady=(10, 0))

    def analyze():
        root = path_var.get().strip()
        if not os.path.isdir(root):
            app.toast("文件夹不存在")
            return

        def work():
            return analyze_dirs(root, 40)

        def done(items):
            tree.delete(*tree.get_children())
            total = sum(x[1] for x in items) or 1
            for path, size, _cnt in items:
                tree.insert("", "end", values=(human_size(size), "%.1f%%" % (size * 100.0 / total), path),
                            tags=(path,))
            app.toast("分析完成，共 %s" % human_size(total))

        app.run_bg(work, done, busy=[b_go])

    def open_sel():
        sel = tree.selection()
        if sel:
            open_in_explorer(tree.item(sel[0], "tags")[0])

    btns = btnrow(ana)
    button(btns, "打开选中文件夹", open_sel, "ghost").pack(side="left")


@feature("startup", "clean", "开机启动项管理", "启", "开机变慢的元凶，多半在这儿", "")
def panel_startup(app, p):
    body = card(p, "启动项列表", "“禁用”会把启动项暂存到管家配置里，随时可以恢复。")
    wrap, tree = tree_view(body, [("来源", 110), ("名称", 200), ("命令", 460)], height=11)
    wrap.pack(fill="x")
    items = {"list": []}

    def load():
        items["list"] = list_startup()
        tree.delete(*tree.get_children())
        for i, it in enumerate(items["list"]):
            tree.insert("", "end", iid=str(i), values=(it["scope"], it["name"], it["cmd"][:160]))

    def disable():
        sel = tree.selection()
        if not sel:
            app.toast("先选中一条")
            return
        it = items["list"][int(sel[0])]
        if it["name"].startswith(APP_ID):
            app.toast("别把自己关掉啦～")
            return
        if delete_startup(it, app.cfg):
            app.toast("已禁用：%s" % it["name"])
            load()
        else:
            app.toast("禁用失败（可能需要管理员权限）")

    def restore():
        backups = app.cfg.get("startup_backup") or {}
        if not backups:
            app.toast("没有可恢复的启动项")
            return
        fake = None
        for key in list(backups.keys()):
            scope, name = key.split("|", 1)
            fake = {"scope": scope, "name": name, "hive": 0, "path": ""}
            if scope == "当前用户":
                fake["hive"] = winreg.HKEY_CURRENT_USER
                fake["path"] = RUN_KEY
            elif scope == "所有用户":
                fake["hive"] = winreg.HKEY_LOCAL_MACHINE
                fake["path"] = RUN_KEY
            else:
                fake["hive"] = winreg.HKEY_LOCAL_MACHINE
                fake["path"] = r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"
            restore_startup(fake, app.cfg)
        app.toast("已恢复 %d 个启动项" % len(backups))
        load()

    btns = btnrow(body)
    button(btns, "刷新", load, "ghost").pack(side="left")
    button(btns, "禁用选中", disable, "primary").pack(side="left", padx=(8, 0))
    button(btns, "恢复已禁用", restore, "ghost").pack(side="left", padx=(8, 0))
    button(btns, "打开启动文件夹", lambda: open_in_explorer(
        os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", "Startup")),
        "ghost").pack(side="left", padx=(8, 0))
    load()


# ================================================================================
#                                系统监控
# ================================================================================
@feature("sysinfo", "monitor", "系统概览", "览", "CPU、内存、磁盘、电池、占用大户实时看", "")
def panel_sysinfo(app, p):
    stats = tk.Frame(p, bg=C["bg"])
    stats.pack(fill="x")
    for i in range(3):
        stats.columnconfigure(i, weight=1, uniform="s")
    widgets = {}
    specs = [("cpu", "CPU 占用"), ("mem", "内存占用"), ("net", "网络速率")]
    for i, (key, title) in enumerate(specs):
        box = tk.Frame(stats, bg=C["card"], highlightbackground=C["line"], highlightthickness=1)
        box.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0), pady=(0, 10))
        inner = tk.Frame(box, bg=C["card"])
        inner.pack(fill="both", expand=True, padx=14, pady=12)
        hint(inner, title).pack(anchor="w")
        val = label(inner, "—", size=18, weight="bold")
        val.pack(anchor="w", pady=(4, 0))
        sub = hint(inner, "")
        sub.pack(anchor="w")
        widgets[key] = (val, sub)

    info_card = card(p, "本机信息", "")
    info = system_summary()
    lines = [("系统", info.get("系统", "")), ("CPU", info.get("CPU", "")), ("内存", info.get("内存", "")),
             ("显卡", info.get("显卡", "")), ("主板", info.get("主板", ""))]
    for k, v in lines:
        if not v:
            continue
        row = tk.Frame(info_card, bg=C["card"])
        row.pack(fill="x", pady=1)
        tk.Label(row, text=k, width=6, anchor="w", bg=C["card"], fg=C["muted"], font=F(9)).pack(side="left")
        tk.Label(row, text=v, anchor="w", bg=C["card"], fg=C["text"], font=F(9), wraplength=620,
                 justify="left").pack(side="left")

    top_card = card(p, "占用最高的程序", "")
    wrap, tree = tree_view(top_card, [("进程", 260), ("PID", 90), ("内存", 120)], height=7)
    wrap.pack(fill="x")

    token = app.view_token
    state = {"prev": cpu_times_raw(), "net": net_io(), "at": time.time()}

    def tick():
        if token != app.view_token:
            return
        try:
            cur = cpu_times_raw()
            cpu = cpu_percent_from(state["prev"], cur)
            state["prev"] = cur
            mem = mem_status()
            ni, no = net_io()
            dt = max(0.2, time.time() - state["at"])
            rx = max(0, ni - state["net"][0]) / dt
            tx = max(0, no - state["net"][1]) / dt
            state["net"] = (ni, no)
            state["at"] = time.time()
            widgets["cpu"][0].configure(text="%.0f%%" % cpu)
            widgets["cpu"][1].configure(text="%d 个逻辑核心" % (os.cpu_count() or 0))
            widgets["mem"][0].configure(text="%d%%  %s" % (mem["percent"], human_size(mem["used"])))
            widgets["mem"][1].configure(text="共 %s，可用 %s" % (human_size(mem["total"]), human_size(mem["avail"])))
            widgets["net"][0].configure(text="↓ %.1f MB/s" % (rx / 1048576.0))
            widgets["net"][1].configure(text="↑ %.1f MB/s 合计 ↓%s" % (tx / 1048576.0, human_size(ni)))
            if tree.winfo_exists():
                tree.delete(*tree.get_children())
                for proc in list_processes()[:7]:
                    tree.insert("", "end", values=(proc["name"], proc["pid"], human_size(proc["mem"] * 1024)))
        except Exception:
            pass
        app.root.after(1500, tick)

    tick()


@feature("proc", "monitor", "进程管理器", "程", "看清每个程序吃了多少内存，一键结束", "")
def panel_proc(app, p):
    body = card(p, "正在运行的程序", "结束系统进程可能导致死机，管家会拦住关键进程。")
    row = btnrow(body, (0, 0))
    q_var = tk.StringVar()
    ent = entry(row, width=24, textvariable=q_var)
    ent.pack(side="left", ipady=4)
    label(row, "  搜索进程名", size=9, fg=C["muted"]).pack(side="left")

    auto_var = tk.BooleanVar(value=True)
    checkbox(row, "自动刷新(2秒)", auto_var).pack(side="right")
    wrap, tree = tree_view(body, [("进程名", 300), ("PID", 100), ("内存占用", 140)], height=13)
    wrap.pack(fill="x", pady=(10, 0))
    status = hint(body, "")
    status.pack(anchor="w", pady=(6, 0))
    PROTECTED = {"system", "system idle process", "csrss.exe", "wininit.exe", "services.exe", "lsass.exe",
                 "winlogon.exe", "smss.exe", "explorer.exe", "dwm.exe", "svchost.exe"}

    def refresh():
        if not tree.winfo_exists():
            return
        procs = list_processes()
        kw = q_var.get().strip().lower()
        if kw:
            procs = [x for x in procs if kw in x["name"].lower()]
        tree.delete(*tree.get_children())
        for proc in procs[:400]:
            tree.insert("", "end", values=(proc["name"], proc["pid"], human_size(proc["mem"] * 1024)))
        status.configure(text="共 %d 个进程 · 按内存排序" % len(procs))

    def kill_sel():
        sel = tree.selection()
        if not sel:
            app.toast("先选中一个进程")
            return
        vals = tree.item(sel[0], "values")
        name, pid = str(vals[0]), int(vals[1])
        if name.lower() in PROTECTED:
            dialog_info(app, "不能结束", "“%s”是系统关键进程，结束它会导致系统不稳定。\n管家已经帮你拦下了。" % name)
            return
        if not dialog_confirm(app, "结束进程", "确定结束 %s（PID %s）吗？\n未保存的数据可能会丢失。" % (name, pid), "结束", danger=True):
            return
        ok = kill_pid(pid)
        app.toast(("已结束 %s" % name) if ok else "结束失败（可能需要管理员权限）")
        refresh()

    def boost_sel():
        sel = tree.selection()
        if not sel:
            app.toast("先选中一个进程")
            return
        pid = int(tree.item(sel[0], "values")[1])
        ok = empty_working_set(pid)
        app.toast("已释放该进程工作集" if ok else "释放失败")
        refresh()

    btns = btnrow(body)
    button(btns, "刷新", refresh, "ghost").pack(side="left")
    button(btns, "结束进程", kill_sel, "danger").pack(side="left", padx=(8, 0))
    button(btns, "释放该进程内存", boost_sel, "ghost").pack(side="left", padx=(8, 0))
    tree.bind("<Double-1>", lambda e: kill_sel())

    def auto_loop():
        if not tree.winfo_exists():
            return
        if auto_var.get():
            refresh()
        app.root.after(2000, auto_loop)

    refresh()
    auto_loop()


@feature("netmon", "monitor", "网络监控测速", "网", "实时上下行速率 + 延迟测试，网慢了心里有数", "")
def panel_netmon(app, p):
    body = card(p, "实时速率", "")
    canvas = tk.Canvas(body, height=110, bg=C["card2"], highlightthickness=0)
    canvas.pack(fill="x")
    lbl = label(body, "↓ 0 KB/s    ↑ 0 KB/s", size=12, weight="bold")
    lbl.pack(anchor="w", pady=(8, 0))
    total_lbl = hint(body, "")
    total_lbl.pack(anchor="w")

    ping_card = card(p, "延迟测试", "测试到公共 DNS（223.5.5.5）的往返延迟。")
    res_lbl = label(ping_card, "还没有测试。", size=9, fg=C["muted"])
    b_ping = button(ping_card, "开始测速", lambda: ping(), "primary")
    b_ping.pack(side="left", pady=(6, 0))
    res_lbl.pack(side="left", padx=(12, 0), pady=(6, 0))

    samples = []
    state = {"prev": net_io(), "at": time.time()}

    def ping():
        res_lbl.configure(text="测试中…", fg=C["warn"])

        def work():
            return ping_test()

        def done(r):
            if r.get("ok"):
                res_lbl.configure(text="延迟 平均 %.0f ms（最低 %.0f / 最高 %.0f），丢包 %s%%" %
                                  (r["avg"], r["min"], r["max"], r["loss"] if r["loss"] is not None else "?"),
                                  fg=C["ok"] if (r["avg"] or 0) < 80 else C["warn"])
            else:
                res_lbl.configure(text="网络好像不通（%s）" % (r.get("raw", "")[:80] or "无响应"), fg=C["danger"])

        app.run_bg(work, done, busy=[b_ping])

    token = app.view_token

    def tick():
        if token != app.view_token:
            return
        try:
            ni, no = net_io()
            dt = max(0.2, time.time() - state["at"])
            rx = max(0, ni - state["prev"][0]) / dt
            tx = max(0, no - state["prev"][1]) / dt
            state["prev"] = (ni, no)
            state["at"] = time.time()
            lbl.configure(text="↓ %s/s    ↑ %s/s" % (human_size(rx), human_size(tx)))
            total_lbl.configure(text="本次开机累计：下载 %s / 上传 %s" % (human_size(ni), human_size(no)))
            samples.append(rx)
            del samples[:-58]
            w = max(40, canvas.winfo_width())
            h = 110
            canvas.delete("all")
            peak = max(samples + [1024]) or 1024
            step = w / 58.0
            pts = []
            for i, v in enumerate(samples):
                x = i * step
                y = h - 8 - (v / peak) * (h - 20)
                pts.extend([x, y])
            if len(pts) >= 4:
                canvas.create_line(*pts, fill=C["accent"], width=2, smooth=True)
            for gy in range(0, h, 26):
                canvas.create_line(0, gy, w, gy, fill=C["line"])
        except Exception:
            pass
        app.root.after(1000, tick)

    tick()


@feature("memboost", "monitor", "内存释放", "存", "把闲置程序占的内存还回来，老电脑福音", "")
def panel_memboost(app, p):
    body = card(p, "当前内存", "")
    big = label(body, "—", size=24, weight="bold")
    big.pack(anchor="w")
    sub = hint(body, "")
    sub.pack(anchor="w")
    bar = tk.Canvas(body, height=8, bg=C["card2"], highlightthickness=0)
    bar.pack(fill="x", pady=(10, 0))

    def draw():
        mem = mem_status()
        big.configure(text="%d%%  已用 %s" % (mem["percent"], human_size(mem["used"])))
        sub.configure(text="物理内存共 %s，可用 %s" % (human_size(mem["total"]), human_size(mem["avail"])))
        try:
            w = max(10, bar.winfo_width())
            bar.delete("all")
            color = C["danger"] if mem["percent"] > 85 else C["warn"] if mem["percent"] > 65 else C["ok"]
            bar.create_rectangle(0, 0, int(w * mem["percent"] / 100.0), 8, fill=color, outline="")
        except tk.TclError:
            pass

    def release():
        before = mem_status()["avail"]

        def work():
            n = 0
            for proc in list_processes(with_mem=False):
                if empty_working_set(proc["pid"]):
                    n += 1
            time.sleep(0.6)
            return n, before, mem_status()["avail"]

        def done(r):
            n, b, a = r
            draw()
            app.toast("已优化 %d 个进程，可用内存增加 %s" % (n, human_size(max(0, a - b))))

        app.run_bg(work, done, busy=[b_go])

    b_go = button(body, "立即释放内存", release, "primary")
    b_go.pack(anchor="w", pady=(12, 0))
    hint(body, "原理：把各程序闲置的物理内存换出到页面文件，不会关闭任何程序。")

    list_card = card(p, "内存占用排行", "")
    wrap, tree = tree_view(list_card, [("进程", 260), ("PID", 90), ("内存", 120)], height=8)
    wrap.pack(fill="x")
    for proc in list_processes()[:12]:
        tree.insert("", "end", values=(proc["name"], proc["pid"], human_size(proc["mem"] * 1024)))
    app.root.after(300, draw)


@feature("hwinfo", "monitor", "硬件信息 / WiFi", "硬", "配置、电池、保存过的 WiFi 都能查", "")
def panel_hwinfo(app, p):
    body = card(p, "硬件与系统", "")
    info = system_summary()
    for k in ("系统", "CPU", "核心数", "内存", "显卡", "主板", "计算机名", "用户名"):
        if not info.get(k):
            continue
        row = tk.Frame(body, bg=C["card"])
        row.pack(fill="x", pady=1)
        tk.Label(row, text=k, width=8, anchor="w", bg=C["card"], fg=C["muted"], font=F(9)).pack(side="left")
        tk.Label(row, text=info[k], anchor="w", bg=C["card"], fg=C["text"], font=F(9),
                 wraplength=600, justify="left").pack(side="left")

    bat = battery_status()
    bat_card = card(p, "电池与开机时长", "")
    if bat:
        hint(bat_card, "电池电量：%s%%　%s" % (bat["percent"] if bat["percent"] is not None else "未知",
                                          "正在充电" if bat["ac"] else "使用电池")).pack(anchor="w")
    else:
        hint(bat_card, "这是一台台式机（没有检测到电池）。").pack(anchor="w")
    hint(bat_card, "本次开机已运行：%s" % human_duration(uptime_seconds())).pack(anchor="w", pady=(4, 0))

    wifi_card = card(p, "已保存的 WiFi", "显示网络名称；密码可在系统设置里查看。")
    b_wifi = button(wifi_card, "列出 WiFi 名称", lambda: show_wifi(), "ghost")
    b_wifi.pack(anchor="w")
    wrap, tree = tree_view(wifi_card, [("WiFi 名称", 400)], height=5)
    wrap.pack(fill="x", pady=(8, 0))

    def show_wifi():
        def work():
            return wifi_profiles()

        def done(names):
            tree.delete(*tree.get_children())
            if not names:
                hint(wifi_card, "没找到已保存的 WiFi（可能是台式机或网卡被禁用）。").pack(anchor="w")
                return
            for n in names:
                tree.insert("", "end", values=(n,))
            app.toast("共 %s 个 WiFi" % len(names))

        app.run_bg(work, done, busy=[b_wifi])


# ================================================================================
#                                家长管制
# ================================================================================
def collect_web_domains(cfg):
    wb = cfg.get("parental.web_block") or {}
    domains = []
    for p in wb.get("presets") or []:
        domains.extend(WEB_PRESETS.get(p, []))
    for d in wb.get("custom") or []:
        d = (d or "").strip().lower()
        if d and d not in domains:
            domains.append(d)
    return sorted(set(domains))


def set_parental_enabled(app, on):
    app.cfg.set("parental.enabled", bool(on))
    p = app.cfg.get("parental") or {}
    if on:
        if (p.get("web_block") or {}).get("enabled"):
            domains = collect_web_domains(app.cfg)
            if domains:
                apply_hosts_block(domains)
    else:
        clear_hosts_block()
        app.cfg.set("parental.unlock_until", 0)
    app._refresh_sidebar_status()


@feature("pmaster", "parent", "管制总控台", "控", "一个开关，统管应用/网站/时长/作息", "家长")
def panel_pmaster(app, p):
    body = card(p, "当前状态", "")
    st_row = tk.Frame(body, bg=C["card"])
    st_row.pack(fill="x")
    enabled = bool(app.cfg.get("parental.enabled"))
    dot = tk.Canvas(st_row, width=12, height=12, bg=C["card"], highlightthickness=0)
    dot.pack(side="left", pady=4)
    dot.create_oval(1, 1, 11, 11, fill=C["ok"] if enabled else C["muted"], outline="")
    state_lbl = tk.Label(st_row, text="家长管制 已开启" if enabled else "家长管制 未开启",
                         bg=C["card"], fg=C["ok"] if enabled else C["text"], font=F(13, "bold"))
    state_lbl.pack(side="left", padx=(8, 0))

    def toggle():
        now = bool(app.cfg.get("parental.enabled"))
        if not now:
            if not dialog_confirm(app, "开启家长管制",
                                  "开启后：\n· 被禁用的应用会被自动结束\n· 网站拦截规则立即生效\n"
                                  "· 每日时长 / 作息时间会按时锁屏\n\n（解锁和修改都需要家长密码）",
                                  "开启"):
                return
            set_parental_enabled(app, True)
        else:
            set_parental_enabled(app, False)
            app.toast("家长管制已关闭")
        app.refresh_view()

    b = button(body, "关闭家长管制" if enabled else "开启家长管制", toggle,
               "danger" if enabled else "primary", pady=8, padx=22)
    b.pack(anchor="w", pady=(14, 0))
    hint(body, "关闭后所有限制立即失效，hosts 拦截规则会被移除。")

    child = card(p, "孩子信息", "锁屏提示里会用上这个名字。")
    row = tk.Frame(child, bg=C["card"])
    row.pack(fill="x")
    name_var = tk.StringVar(value=app.cfg.get("parental.child_name") or "小朋友")
    e = entry(row, width=24, textvariable=name_var)
    e.pack(side="left", ipady=4)

    def save_name():
        app.cfg.set("parental.child_name", name_var.get().strip() or "小朋友")
        app.toast("已保存")

    button(row, "保存", save_name, "ghost").pack(side="left", padx=(8, 0))

    over = card(p, "规则一览", "")
    pa = app.cfg.get("parental") or {}
    ab = pa.get("app_block") or {}
    tl = pa.get("time_limit") or {}
    cu = pa.get("curfew") or {}
    rows = [
        ("应用禁用", "%s（%d 个程序）" % ("开启" if ab.get("enabled") else "关闭", len(ab.get("list") or []))),
        ("网站拦截", "%s（%d 个域名）" % ("开启" if (pa.get("web_block") or {}).get("enabled") else "关闭",
                                       len(collect_web_domains(app.cfg)))),
        ("每日时长", "%s（每天 %d 分钟）" % ("开启" if tl.get("enabled") else "关闭", int(tl.get("daily_minutes") or 0))),
        ("作息时间", "%s（%s）" % ("开启" if cu.get("enabled") else "关闭", curfew_text(app.cfg))),
        ("今日已用", "%d 分钟" % usage_minutes(app.cfg)),
        ("今日拦截", "%d 次" % blocked_count(app.cfg)),
        ("严格模式", "开启（禁止任务管理器/注册表）" if pa.get("strict") else "关闭"),
    ]
    for k, v in rows:
        r = tk.Frame(over, bg=C["card"])
        r.pack(fill="x", pady=2)
        tk.Label(r, text=k, width=10, anchor="w", bg=C["card"], fg=C["muted"], font=F(9)).pack(side="left")
        tk.Label(r, text=v, anchor="w", bg=C["card"], fg=C["text"], font=F(9)).pack(side="left")

    extra = card(p, "严格模式", "有些孩子会自己开任务管理器结束管家、改注册表。严格模式会把这些入口一起管住。")
    strict_var = tk.BooleanVar(value=bool(pa.get("strict")))

    def save_strict():
        app.cfg.set("parental.strict", bool(strict_var.get()))
        app.toast("严格模式：" + ("已开启" if strict_var.get() else "已关闭"))

    checkbox(extra, "禁止 任务管理器 / 注册表编辑器 / 系统配置 等工具", strict_var, save_strict).pack(anchor="w")

    tip = card(p, "小提示", "")
    hint(tip, "· 忘记密码可以用命令行运行：python 电脑管家.py --reset").pack(anchor="w")
    hint(tip, "· 家长密码默认是 1234，请到“家长密码”里修改。").pack(anchor="w", pady=(3, 0))


@feature("appblock", "parent", "应用禁玩", "禁", "指定游戏/软件一启动就被请出去", "家长")
def panel_appblock(app, p):
    ab = app.cfg.get("parental.app_block") or {}
    body = card(p, "禁用的程序", "写 exe 文件名即可（例如 steam.exe）。后台每 2 秒检查一次，发现就结束。")
    enabled_var = tk.BooleanVar(value=bool(ab.get("enabled")))

    def save_enabled():
        app.cfg.set("parental.app_block.enabled", bool(enabled_var.get()))
        app.toast("应用禁用：" + ("已开启" if enabled_var.get() else "已关闭"))

    checkbox(body, "启用应用禁用", enabled_var, save_enabled).pack(anchor="w", pady=(0, 8))

    holder = tk.Frame(body, bg=C["card"])
    holder.pack(fill="x")
    lb = tk.Listbox(holder, height=6, bg=C["card2"], fg=C["text"], font=F(10), relief="flat",
                    highlightthickness=0, selectbackground=C["accent"], selectforeground="#08111f",
                    activestyle="none")
    lb.pack(side="left", fill="both", expand=True, ipady=4, ipadx=6)
    sb = ttk.Scrollbar(holder, orient="vertical", command=lb.yview, style="Dark.Vertical.TScrollbar")
    lb.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")

    def reload_list():
        lb.delete(0, "end")
        for name in app.cfg.get("parental.app_block.list") or []:
            lb.insert("end", name)

    reload_list()

    add_row = tk.Frame(body, bg=C["card"])
    add_row.pack(fill="x", pady=(8, 0))
    add_var = tk.StringVar()
    ent = entry(add_row, width=26, textvariable=add_var)
    ent.pack(side="left", ipady=4)

    def add():
        raw = add_var.get().strip()
        if not raw:
            return
        name = os.path.basename(raw.replace('"', ""))
        if not name.lower().endswith(".exe"):
            name += ".exe"
        lst = list(app.cfg.get("parental.app_block.list") or [])
        if name.lower() in [x.lower() for x in lst]:
            app.toast("已经在列表里了")
            return
        lst.append(name)
        app.cfg.set("parental.app_block.list", lst)
        add_var.set("")
        reload_list()
        app.toast("已加入禁用列表：%s" % name)

    button(add_row, "添加", add, "primary").pack(side="left", padx=(8, 0))
    ent.bind("<Return>", lambda e: add())

    def browse():
        f = filedialog.askopenfilename(parent=app.root, title="选择要禁用的程序",
                                       filetypes=[("程序", "*.exe"), ("所有文件", "*.*")])
        if f:
            add_var.set(os.path.basename(f))
            add()

    def remove():
        sel = lb.curselection()
        if not sel:
            return
        lst = list(app.cfg.get("parental.app_block.list") or [])
        name = lb.get(sel[0])
        lst = [x for x in lst if x.lower() != name.lower()]
        app.cfg.set("parental.app_block.list", lst)
        reload_list()
        app.toast("已移除：%s" % name)

    def preset():
        common = ["steam.exe", "WeGame.exe", "LeagueClient.exe", "TCLS.exe", "GenshinImpact.exe",
                  "YuanShen.exe", "DNF.exe", "CrossFire.exe", "QQ.exe", "WeChat.exe",
                  "Douyin.exe", "bilibili.exe", "CloudMusic.exe"]
        lst = list(app.cfg.get("parental.app_block.list") or [])
        lower = [x.lower() for x in lst]
        added = 0
        for c in common:
            if c.lower() not in lower:
                lst.append(c)
                added += 1
        app.cfg.set("parental.app_block.list", lst)
        reload_list()
        app.toast("已加入 %d 个常见程序" % added)

    btns = btnrow(body)
    button(btns, "浏览 exe…", browse, "ghost").pack(side="left")
    button(btns, "移除选中", remove, "ghost").pack(side="left", padx=(8, 0))
    button(btns, "加入常见游戏/软件", preset, "ghost").pack(side="left", padx=(8, 0))

    allow = card(p, "临时放行", "所有限制暂停 30 分钟（家长自己在用时很方便）。")
    hint(allow, "剩余放行时间：%s" % (
        "无" if float(app.cfg.get("parental.unlock_until") or 0) <= time.time()
        else human_duration(float(app.cfg.get("parental.unlock_until")) - time.time()))).pack(anchor="w")

    def relax():
        app.cfg.set("parental.unlock_until", time.time() + 1800)
        app.toast("已临时放行 30 分钟")
        app.refresh_view()

    def stop_relax():
        app.cfg.set("parental.unlock_until", 0)
        app.toast("已取消放行")
        app.refresh_view()

    r = btnrow(allow)
    button(r, "放行 30 分钟", relax, "ghost").pack(side="left")
    button(r, "立即恢复管制", stop_relax, "ghost").pack(side="left", padx=(8, 0))
    hint(p, "提示：结束程序需要相应权限，管家以管理员身份运行效果最好。").pack(anchor="w", pady=(4, 0))


@feature("webblock", "parent", "网站拦截", "网", "用 hosts 文件拦掉游戏/短视频/购物网站", "家长")
def panel_webblock(app, p):
    wb = app.cfg.get("parental.web_block") or {}
    body = card(p, "预设分类", "勾选后点“应用规则”，立即生效（无需重启浏览器）。")
    enabled_var = tk.BooleanVar(value=bool(wb.get("enabled")))
    checkbox(body, "启用网站拦截（取消勾选后点“应用规则”会解除全部拦截）", enabled_var).pack(anchor="w", pady=(0, 8))
    preset_vars = {}
    grid = tk.Frame(body, bg=C["card"])
    grid.pack(fill="x")
    for i, (name, domains) in enumerate(WEB_PRESETS.items()):
        var = tk.BooleanVar(value=name in (wb.get("presets") or []))
        preset_vars[name] = var
        checkbox(grid, "%s（%d 站）" % (name, len(domains)), var).grid(row=i // 3, column=i % 3, sticky="w", pady=2)

    custom = card(p, "自定义域名", "一行一个，例如：example.com（不用写 http://）")
    txt_wrap, txt = textbox(custom, height=4)
    txt_wrap.pack(fill="x")
    txt.insert("1.0", "\n".join(wb.get("custom") or []))

    cur = card(p, "当前生效", "")
    blocked = hosts_blocked_domains()
    cur_lbl = hint(cur, "尚未拦截任何网站" if not blocked else "已拦截 %d 个域名：%s" %
                   (len(blocked), "、".join(blocked[:12]) + ("…" if len(blocked) > 12 else "")))
    cur_lbl.pack(anchor="w")
    hint(cur, "需要管理员权限才能改 hosts；没权限时管家会提示你提权。").pack(anchor="w", pady=(4, 0))

    def apply_now():
        presets = [k for k, v in preset_vars.items() if v.get()]
        custom_list = [x.strip() for x in txt.get("1.0", "end").splitlines() if x.strip()]
        app.cfg.set("parental.web_block.enabled", bool(enabled_var.get()), save=False)
        app.cfg.set("parental.web_block.presets", presets, save=False)
        app.cfg.set("parental.web_block.custom", custom_list)
        if not enabled_var.get():
            ok, msg = clear_hosts_block()
            app.toast(msg)
            app.refresh_view()
            return
        domains = collect_web_domains(app.cfg)
        if not domains:
            app.toast("还没选任何网站")
            return
        if not dialog_confirm(app, "应用网站拦截", "将把 %d 个域名写入 hosts 文件（指向 127.0.0.1）。\n"
                              "确定应用吗？" % len(domains), "应用"):
            return
        ok, msg = apply_hosts_block(domains)
        if ok:
            app.toast(msg)
            app.refresh_view()
        else:
            dialog_info(app, "需要管理员权限", msg + "\n\n可以点下面的“以管理员身份重启”。")

    def clear_all():
        ok, msg = clear_hosts_block()
        app.toast(msg)
        app.refresh_view()

    btns = btnrow(body)
    button(btns, "应用规则", apply_now, "primary").pack(side="left")
    button(btns, "全部解除", clear_all, "ghost").pack(side="left", padx=(8, 0))

    tools = card(p, "高级", "")
    trow = btnrow(tools, (0, 0))
    button(trow, "打开 hosts 文件", lambda: open_path(HOSTS_PATH), "ghost").pack(side="left")
    button(trow, "还原 hosts 备份", lambda: restore_hosts_backup(app), "ghost").pack(side="left", padx=(8, 0))
    if not is_admin():
        button(trow, "以管理员身份重启管家", lambda: elevate(app), "danger").pack(side="left", padx=(8, 0))
    hint(tools, "hosts 备份文件：%s" % os.path.join(HOME_DIR, "hosts.backup")).pack(anchor="w", pady=(8, 0))


def restore_hosts_backup(app):
    backup = os.path.join(HOME_DIR, "hosts.backup")
    if not os.path.exists(backup):
        app.toast("没有备份文件")
        return
    try:
        with open(backup, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        with open(HOSTS_PATH, "w", encoding="utf-8", errors="replace") as f:
            f.write(content)
        flush_dns()
        app.toast("已还原 hosts 备份")
    except OSError as e:
        app.toast("还原失败：%s" % e)


def elevate(app):
    if relaunch_as_admin("--show"):
        app.cfg.save()
        app.quit_app(force=True)
    else:
        app.toast("提权被取消")


@feature("timelimit", "parent", "每日时长限制", "时", "每天玩多久，到点自动锁屏", "家长")
def panel_timelimit(app, p):
    tl = app.cfg.get("parental.time_limit") or {}
    body = card(p, "使用时长", "只统计真正在操作电脑的时间（90 秒无操作不计）。")
    en_var = tk.BooleanVar(value=bool(tl.get("enabled")))
    min_var = tk.IntVar(value=int(tl.get("daily_minutes") or 120))
    warn_var = tk.IntVar(value=int(tl.get("warn_minutes") or 10))

    def save():
        app.cfg.set("parental.time_limit.enabled", bool(en_var.get()), save=False)
        app.cfg.set("parental.time_limit.daily_minutes", int(min_var.get() or 0), save=False)
        app.cfg.set("parental.time_limit.warn_minutes", int(warn_var.get() or 0))
        app.toast("时长设置已保存")

    checkbox(body, "启用每日时长限制", en_var, save).pack(anchor="w", pady=(0, 8))
    row = tk.Frame(body, bg=C["card"])
    row.pack(fill="x")
    label(row, "每天最多", size=10).pack(side="left")
    tk.Spinbox(row, from_=10, to=1440, increment=10, textvariable=min_var, width=6, font=F(10),
               bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
               highlightthickness=0, command=save).pack(side="left", padx=6, ipady=3)
    label(row, "分钟，剩余", size=10).pack(side="left")
    tk.Spinbox(row, from_=1, to=60, increment=5, textvariable=warn_var, width=4, font=F(10),
               bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
               highlightthickness=0, command=save).pack(side="left", padx=6, ipady=3)
    label(row, "分钟时提醒", size=10).pack(side="left")

    used = usage_minutes(app.cfg)
    limit = int(tl.get("daily_minutes") or 0)
    prog_card = card(p, "今日进度", "")
    lbl = label(prog_card, "已用 %d 分钟 / 限制 %d 分钟" % (used, limit), size=13, weight="bold")
    lbl.pack(anchor="w")
    bar = tk.Canvas(prog_card, height=10, bg=C["card2"], highlightthickness=0)
    bar.pack(fill="x", pady=(8, 0))

    def draw():
        try:
            w = max(10, bar.winfo_width())
            bar.delete("all")
            pct = min(100.0, (used * 100.0 / limit) if limit else 0)
            color = C["danger"] if pct >= 100 else C["warn"] if pct >= 80 else C["ok"]
            bar.create_rectangle(0, 0, int(w * pct / 100.0), 10, fill=color, outline="")
        except tk.TclError:
            pass

    app.root.after(150, draw)

    def extend():
        app.cfg.set("parental.unlock_until", time.time() + 1800)
        app.toast("已额外放行 30 分钟")
        app.refresh_view()

    def reset_today():
        if not dialog_confirm(app, "重置今日计时", "把今天的已用时长清零？", "清零", danger=True):
            return
        usage = app.cfg.get("parental.usage") or {}
        usage.pop(today_key(), None)
        app.cfg.set("parental.usage", usage)
        app.toast("今日计时已清零")
        app.refresh_view()

    btns = btnrow(prog_card)
    button(btns, "延长 30 分钟", extend, "ghost").pack(side="left")
    button(btns, "重置今日计时", reset_today, "ghost").pack(side="left", padx=(8, 0))
    hint(p, "到点后会全屏锁屏，输入家长密码可以解锁并额外放行 30 分钟。")


@feature("curfew", "parent", "作息时间", "息", "晚上该睡觉就睡觉，到点自动锁屏", "家长")
def panel_curfew(app, p):
    cu = app.cfg.get("parental.curfew") or {}
    body = card(p, "可用时段", "在这个时段之外，电脑会自动锁屏；跨夜时段（如 21:00 → 07:00）也支持。")
    en_var = tk.BooleanVar(value=bool(cu.get("enabled")))
    start_var = tk.StringVar(value=cu.get("start") or "07:00")
    end_var = tk.StringVar(value=cu.get("end") or "21:30")
    day_vars = {}
    names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

    def save():
        for v in (start_var, end_var):
            if not re.match(r"^\d{1,2}:\d{2}$", v.get().strip()):
                app.toast("时间格式要写成 HH:MM，例如 21:30")
                return
        app.cfg.set("parental.curfew.enabled", bool(en_var.get()), save=False)
        app.cfg.set("parental.curfew.start", start_var.get().strip() or "07:00", save=False)
        app.cfg.set("parental.curfew.end", end_var.get().strip() or "21:30", save=False)
        app.cfg.set("parental.curfew.days", [i for i, v in day_vars.items() if v.get()])
        app.toast("作息时间已保存")
        app.refresh_view()

    checkbox(body, "启用作息时间", en_var, save).pack(anchor="w", pady=(0, 8))
    row = tk.Frame(body, bg=C["card"])
    row.pack(fill="x")
    label(row, "允许使用：", size=10).pack(side="left")
    entry(row, width=8, textvariable=start_var).pack(side="left", ipady=4, padx=6)
    label(row, "至", size=10).pack(side="left")
    entry(row, width=8, textvariable=end_var).pack(side="left", ipady=4, padx=6)
    hint(row, "格式 HH:MM").pack(side="left")

    days_card = card(p, "生效的日子", "")
    drow = tk.Frame(days_card, bg=C["card"])
    drow.pack(fill="x")
    for i, n in enumerate(names):
        var = tk.BooleanVar(value=i in (cu.get("days") or []))
        day_vars[i] = var
        checkbox(drow, n, var).pack(side="left", padx=(0, 10))

    prev = card(p, "现在能不能用？", "")
    allowed = in_curfew_window(app.cfg)
    label(prev, "✔ 现在在允许时段内" if allowed else "✘ 现在是休息时间（会自动锁屏）",
          size=12, weight="bold", fg=C["ok"] if allowed else C["danger"]).pack(anchor="w")
    hint(prev, "当前规则：" + curfew_text(app.cfg)).pack(anchor="w", pady=(4, 0))

    b = btnrow(body)
    button(b, "保存作息设置", save, "primary").pack(side="left")
    hint(p, "如果孩子周末可以晚一点，就把周六周日也勾上，并调整结束时间。")


@feature("locknow", "parent", "一键锁屏", "锁", "马上锁住屏幕，只有密码能解开", "家长")
def panel_locknow(app, p):
    body = card(p, "立即锁屏", "适合“说好了现在停”的场景。锁屏界面无法用 Esc / Alt+F4 关掉。")
    msg_var = tk.StringVar(value="休息一下吧，家长说现在不能用电脑。")
    ent = entry(body, width=52, textvariable=msg_var)
    ent.pack(fill="x", ipady=5)

    def do_lock():
        app.cfg.save()
        app.hide_window()
        app.show_lock(msg_var.get() or "该休息啦～", "manual")

    button(body, "立即锁屏", do_lock, "danger", pady=8, padx=24).pack(anchor="w", pady=(14, 0))
    hint(body, "解锁密码 = 家长密码。默认 1234，记得去改。")

    info = card(p, "别忘了", "")
    hint(info, "· 锁屏期间管家仍在后台运行，会继续执行其他管制规则。").pack(anchor="w")
    hint(info, "· 家长密码请务必记牢，忘了只能命令行 --reset 重置。").pack(anchor="w", pady=(3, 0))


@feature("usagelog", "parent", "使用记录", "记", "今天都玩了什么、玩了多久，一清二楚", "家长")
def panel_usagelog(app, p):
    body = card(p, "使用排行", "数据只存在本机，不会上传。")
    row = btnrow(body, (0, 0))
    date_var = tk.StringVar(value=today_key())
    dates = []
    today = datetime.date.today()
    for i in range(14):
        dates.append((today - datetime.timedelta(days=i)).isoformat())
    combo = ttk.Combobox(row, values=dates, textvariable=date_var, width=14, font=F(10), state="readonly",
                         style="Dark.TCombobox")
    combo.pack(side="left", ipady=3)
    hint(row, "  选日期").pack(side="left")
    wrap, tree = tree_view(body, [("程序", 320), ("使用时长", 160)], height=10)
    wrap.pack(fill="x", pady=(10, 0))
    total_lbl = hint(body, "")
    total_lbl.pack(anchor="w", pady=(6, 0))

    def load(_=None):
        date = date_var.get()
        items = app_ranking(app.cfg, date, top=40)
        tree.delete(*tree.get_children())
        for name, sec in items:
            tree.insert("", "end", values=(name, human_duration(sec)))
        usage = (app.cfg.get("parental.usage") or {}).get(date) or {}
        total_lbl.configure(text="%s 共使用 %s，拦截 %d 次" % (
            date, human_duration(usage.get("_total", 0)),
            sum(((app.cfg.get("parental.blocked") or {}).get(date) or {}).values())))

    combo.bind("<<ComboboxSelected>>", load)
    load()

    btns = btnrow(body)
    button(btns, "刷新", load, "ghost").pack(side="left")

    def clear_all():
        if not dialog_confirm(app, "清空记录", "清空全部使用记录（不可恢复）？", "清空", danger=True):
            return
        app.cfg.set("parental.usage", {})
        app.cfg.set("parental.blocked", {})
        app.toast("记录已清空")
        load()

    button(btns, "清空全部记录", clear_all, "ghost").pack(side="left", padx=(8, 0))


@feature("shotsreport", "parent", "定时截图", "截", "每隔一段时间截一张屏，留作记录", "家长")
def panel_shots(app, p):
    s = (app.cfg.get("parental") or {}).get("screenshot") or {}
    body = card(p, "截图监控", "截图保存在本机文件夹里，只保留最近 400 张，不会上传。")
    en_var = tk.BooleanVar(value=bool(s.get("enabled")))
    int_var = tk.IntVar(value=int(s.get("interval_min") or 10))

    def save():
        app.cfg.set("parental.screenshot.enabled", bool(en_var.get()), save=False)
        app.cfg.set("parental.screenshot.interval_min", max(1, int(int_var.get() or 10)))
        app.toast("截图设置已保存")

    checkbox(body, "启用定时截图", en_var, save).pack(anchor="w", pady=(0, 8))
    row = tk.Frame(body, bg=C["card"])
    row.pack(fill="x")
    label(row, "每隔", size=10).pack(side="left")
    tk.Spinbox(row, from_=1, to=120, increment=1, textvariable=int_var, width=5, font=F(10),
               bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
               highlightthickness=0, command=save).pack(side="left", padx=6, ipady=3)
    label(row, "分钟截一张", size=10).pack(side="left")
    hint(row, "  截图目录：%s" % SHOT_DIR).pack(side="left")

    btns = btnrow(body)
    button(btns, "立即截一张", lambda: shot_now(), "primary").pack(side="left")
    button(btns, "打开截图文件夹", lambda: open_path(SHOT_DIR), "ghost").pack(side="left", padx=(8, 0))
    button(btns, "清空截图", lambda: clear_shots(), "ghost").pack(side="left", padx=(8, 0))

    wrap, tree = tree_view(body, [("文件", 420), ("时间", 160)], height=6)
    wrap.pack(fill="x", pady=(10, 0))

    def reload_shots():
        tree.delete(*tree.get_children())
        ensure_dirs()
        files = sorted(glob.glob(os.path.join(SHOT_DIR, "*.png")), key=os.path.getmtime, reverse=True)[:60]
        for f in files:
            tree.insert("", "end", values=(os.path.basename(f),
                                           datetime.datetime.fromtimestamp(os.path.getmtime(f)).strftime("%m-%d %H:%M:%S")))

    def shot_now():
        ensure_dirs()
        path = os.path.join(SHOT_DIR, "shot_%s.png" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))

        def done(r):
            ok, msg = r
            if ok:
                app.toast("已截图：%s" % os.path.basename(path))
                reload_shots()
            else:
                app.toast("截图失败：%s" % str(msg)[:80])

        app.run_bg(lambda: capture_screen(path), done)

    def clear_shots():
        if not dialog_confirm(app, "清空截图", "删除全部截图文件？", "删除", danger=True):
            return
        n = 0
        for f in glob.glob(os.path.join(SHOT_DIR, "*.png")):
            try:
                os.remove(f)
                n += 1
            except OSError:
                pass
        app.toast("已删除 %d 张截图" % n)
        reload_shots()

    reload_shots()


@feature("preport", "parent", "每日报告", "报", "今天用了多久、玩了什么、拦了多少", "家长")
def panel_report(app, p):
    body = card(p, "生成报告", "把最近的使用情况汇总成一份清单。")
    out_wrap, out = textbox(body, height=14)
    out_wrap.pack(fill="x")

    def build_report(days=1):
        lines = []
        today = datetime.date.today()
        for i in range(days):
            d = (today - datetime.timedelta(days=i)).isoformat()
            usage = (app.cfg.get("parental.usage") or {}).get(d) or {}
            total = usage.get("_total", 0)
            if not total and i > 0:
                continue
            lines.append("═══ %s ═══" % d)
            lines.append("总使用时长：%s" % human_duration(total))
            lines.append("拦截次数：%d 次" % sum(((app.cfg.get("parental.blocked") or {}).get(d) or {}).values()))
            items = app_ranking(app.cfg, d, top=8)
            if items:
                lines.append("使用最多的程序：")
                for name, sec in items:
                    lines.append("   %-22s %s" % (name, human_duration(sec)))
            shots = glob.glob(os.path.join(SHOT_DIR, "shot_%s*.png" % d.replace("-", "")))
            if shots:
                lines.append("截图记录：%d 张" % len(shots))
            lines.append("")
        if not lines:
            lines.append("最近没有任何使用记录。")
        else:
            pa = app.cfg.get("parental") or {}
            lines.insert(0, "%s 使用报告 · 生成于 %s" % (pa.get("child_name") or "孩子", now_str()))
            lines.insert(1, "家长管制：%s   应用禁用：%d 个   网站拦截：%d 个" % (
                "开启" if pa.get("enabled") else "关闭",
                len((pa.get("app_block") or {}).get("list") or []),
                len(collect_web_domains(app.cfg))))
            lines.insert(2, "")
        return "\n".join(lines)

    btns = btnrow(body, (8, 0))
    button(btns, "今日报告", lambda: write_text(out, build_report(1)), "primary").pack(side="left")
    button(btns, "最近 7 天", lambda: write_text(out, build_report(7)), "ghost").pack(side="left", padx=(8, 0))

    def export():
        text = build_report(1)
        path = os.path.join(HOME_DIR, "report_%s.txt" % today_key())
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            app.toast("报告已导出：%s" % path)
            open_in_explorer(path, select=True)
        except OSError as e:
            app.toast("导出失败：%s" % e)

    button(btns, "导出到文件", export, "ghost").pack(side="left", padx=(8, 0))
    write_text(out, build_report(1))


@feature("ppassword", "parent", "家长密码", "密", "修改密码；忘了可以用 --reset 重置", "家长")
def panel_password(app, p):
    body = card(p, "修改家长密码", "密码用 SHA256 + 随机盐保存，配置里看不到明文。")
    row1 = tk.Frame(body, bg=C["card"])
    row1.pack(fill="x", pady=3)
    label(row1, "当前密码", size=10).pack(side="left")
    old_var = tk.StringVar()
    entry(row1, width=22, show="●", textvariable=old_var).pack(side="left", ipady=4, padx=(8, 0))

    row2 = tk.Frame(body, bg=C["card"])
    row2.pack(fill="x", pady=3)
    label(row2, "新密码", size=10).pack(side="left")
    new_var = tk.StringVar()
    entry(row2, width=22, show="●", textvariable=new_var).pack(side="left", ipady=4, padx=(8, 0))

    row3 = tk.Frame(body, bg=C["card"])
    row3.pack(fill="x", pady=3)
    label(row3, "再输一次", size=10).pack(side="left")
    new2_var = tk.StringVar()
    entry(row3, width=22, show="●", textvariable=new2_var).pack(side="left", ipady=4, padx=(8, 0))

    msg = hint(body, "")
    msg.pack(anchor="w", pady=(6, 0))

    def change():
        if app.cfg.get("password.hash") and not verify_password(app.cfg, old_var.get()):
            msg.configure(text="当前密码不对。", fg=C["danger"])
            return
        if len(new_var.get()) < 4:
            msg.configure(text="新密码至少 4 位。", fg=C["danger"])
            return
        if new_var.get() != new2_var.get():
            msg.configure(text="两次输入不一致。", fg=C["danger"])
            return
        set_password(app.cfg, new_var.get())
        app.cfg.save()
        old_var.set("")
        new_var.set("")
        new2_var.set("")
        msg.configure(text="✔ 密码已修改，请记牢。", fg=C["ok"])

    button(body, "保存新密码", change, "primary").pack(anchor="w", pady=(10, 0))

    tip = card(p, "忘记密码怎么办", "")
    hint(tip, "1. 在命令行运行：python 电脑管家.py --reset").pack(anchor="w")
    hint(tip, "2. 或者直接删除配置里的 password 字段：%s" % CONFIG_PATH).pack(anchor="w", pady=(3, 0))
    hint(tip, "默认密码是 1234（第一次使用时）。").pack(anchor="w", pady=(3, 0))

    danger = card(p, "清空家长数据", "会清掉禁用列表、网站规则、使用记录，并把密码恢复为 1234。")
    def wipe():
        if not dialog_confirm(app, "清空家长数据", "确定清空全部家长管制数据吗？此操作不可撤销。", "清空", danger=True):
            return
        app.cfg.set("parental", json.loads(json.dumps(DEFAULTS["parental"])))
        clear_hosts_block()
        app.cfg.set("password", {"salt": "", "hash": ""})
        app.toast("家长数据已清空，密码恢复为 1234")
        app.refresh_view()

    button(danger, "全部清空", wipe, "danger").pack(anchor="w")


# ================================================================================
#                                趣味工具
# ================================================================================
try:
    import winsound
except ImportError:  # 非 Windows
    winsound = None


def beep(times=2, freq=880):
    if not winsound:
        return
    try:
        for _ in range(times):
            winsound.Beep(freq, 160)
            time.sleep(0.05)
    except (RuntimeError, OSError):
        pass


@feature("pomodoro", "fun", "番茄专注钟", "钟", "25 分钟专注 + 5 分钟休息，拯救注意力", "")
def panel_pomodoro(app, p):
    cf = app.cfg.get("pomodoro") or {}
    body = card(p, "专注计时器", "时间到了会响铃提醒；专注期间别切窗口，效率会高很多。")
    big = label(body, "25:00", size=46, weight="bold", fg=C["accent"])
    big.pack(pady=(6, 0))
    mode_lbl = hint(body, "准备开始")
    mode_lbl.pack()
    bar = tk.Canvas(body, height=8, bg=C["card2"], highlightthickness=0)
    bar.pack(fill="x", pady=(14, 0))

    row = tk.Frame(body, bg=C["card"])
    row.pack(fill="x", pady=(14, 0))
    label(row, "专注", size=10).pack(side="left")
    work_var = tk.IntVar(value=int(cf.get("work") or 25))
    tk.Spinbox(row, from_=5, to=120, increment=5, textvariable=work_var, width=4, font=F(10),
               bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
               highlightthickness=0).pack(side="left", padx=6, ipady=3)
    label(row, "分钟 · 休息", size=10).pack(side="left")
    rest_var = tk.IntVar(value=int(cf.get("rest") or 5))
    tk.Spinbox(row, from_=1, to=60, increment=1, textvariable=rest_var, width=4, font=F(10),
               bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
               highlightthickness=0).pack(side="left", padx=6, ipady=3)
    label(row, "分钟", size=10).pack(side="left")

    state = {"run": False, "end": 0, "mode": "work", "done": 0, "total": 0, "token": app.view_token}

    def draw(pct, text, mode):
        try:
            w = max(10, bar.winfo_width())
            bar.delete("all")
            color = C["ok"] if mode == "rest" else C["accent"]
            bar.create_rectangle(0, 0, int(w * pct), 8, fill=color, outline="")
            big.configure(text=text, fg=color)
        except tk.TclError:
            pass

    def tick():
        if state["token"] != app.view_token:
            return
        if not state["run"]:
            return
        left = state["end"] - time.time()
        if left <= 0:
            state["run"] = False
            if state["mode"] == "work":
                state["done"] += 1
                mode_lbl.configure(text="✔ 完成第 %d 个番茄，休息一下吧" % state["done"], fg=C["ok"])
                beep(3, 980)
                app.show_window()
                dialog_info(app, "专注完成", "第 %d 个番茄完成！\n起来走两步，喝口水。" % state["done"])
                state.update({"mode": "rest", "end": time.time() + int(rest_var.get() or 5) * 60,
                              "run": True, "total": int(rest_var.get() or 5) * 60})
            else:
                mode_lbl.configure(text="休息结束，继续加油！", fg=C["accent"])
                beep(2, 660)
                draw(0, "%02d:00" % int(work_var.get() or 25), "work")
                return
        else:
            m, s = divmod(int(left), 60)
            total = max(1, state["total"])
            draw(1 - left / total, "%02d:%02d" % (m, s), state["mode"])
            if state["mode"] == "rest":
                mode_lbl.configure(text="休息中…", fg=C["ok"])
            else:
                mode_lbl.configure(text="专注中，别摸鱼～", fg=C["accent"])
        app.root.after(250, tick)

    def start():
        if state["run"]:
            state["run"] = False
            mode_lbl.configure(text="已暂停", fg=C["warn"])
            return
        if state["end"] <= time.time():
            state["mode"] = "work"
            state["total"] = int(work_var.get() or 25) * 60
            state["end"] = time.time() + state["total"]
        state["run"] = True
        app.cfg.set("pomodoro", {"work": int(work_var.get() or 25), "rest": int(rest_var.get() or 5),
                                 "total": state["done"]})
        tick()

    def reset():
        state.update({"run": False, "end": 0, "mode": "work", "done": 0, "total": 0})
        draw(0, "%02d:00" % int(work_var.get() or 25), "work")
        mode_lbl.configure(text="已重置", fg=C["muted"])

    btns = btnrow(body)
    b = button(btns, "开始 / 暂停", start, "primary", padx=18, pady=7)
    b.pack(side="left")
    button(btns, "重置", reset, "ghost").pack(side="left", padx=(8, 0))
    app.root.after(120, lambda: draw(0, "%02d:00" % int(work_var.get() or 25), "work"))


@feature("shutdowntimer", "fun", "定时关机", "关", "到点自动关机/重启/休眠，睡前必用", "")
def panel_shutdown(app, p):
    body = card(p, "定时任务", "执行前会弹确认；开始后随时可以取消。")
    row = tk.Frame(body, bg=C["card"])
    row.pack(fill="x")
    act_var = tk.StringVar(value="关机")
    combo = ttk.Combobox(row, values=["关机", "重启", "注销", "休眠"], textvariable=act_var, width=8,
                         state="readonly", font=F(10), style="Dark.TCombobox")
    combo.pack(side="left", ipady=3)
    label(row, "  在 ", size=10).pack(side="left")
    min_var = tk.IntVar(value=30)
    tk.Spinbox(row, from_=1, to=1440, increment=5, textvariable=min_var, width=6, font=F(10),
               bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
               highlightthickness=0).pack(side="left", ipady=3, padx=4)
    label(row, " 分钟后执行", size=10).pack(side="left")

    status = label(body, "当前没有定时任务。", size=11, fg=C["muted"])
    status.pack(anchor="w", pady=(16, 0))
    state = {"end": 0, "action": ""}

    def tick():
        if state["end"] > 0:
            left = int(state["end"] - time.time())
            if left > 0:
                status.configure(text="%s 将在 %s 后执行（还剩 %02d:%02d）" % (
                    state["action"], human_duration(left), left // 60, left % 60), fg=C["warn"])
            else:
                state["end"] = 0
                status.configure(text="任务已执行。", fg=C["muted"])
        app.root.after(1000, tick)

    def start():
        mins = max(1, int(min_var.get() or 1))
        action = act_var.get()
        if not dialog_confirm(app, "确认定时任务", "%d 分钟后%s，确定吗？" % (mins, action), "确定"):
            return
        mapping = {"关机": "shutdown", "重启": "restart", "注销": "logoff", "休眠": "hibernate"}
        ok, msg = shutdown_computer(mapping.get(action, "shutdown"), mins * 60)
        if ok:
            state["end"] = time.time() + mins * 60
            state["action"] = action
            app.toast("%d 分钟后%s" % (mins, action))
        else:
            app.toast("设置失败：%s" % msg)

    def cancel():
        ok, msg = cancel_shutdown()
        state["end"] = 0
        status.configure(text="已取消定时任务。", fg=C["muted"])
        app.toast("已取消" if ok else "取消失败（可能没有正在执行的任务）")

    btns = btnrow(body)
    button(btns, "开始倒计时", start, "primary").pack(side="left")
    button(btns, "取消任务", cancel, "ghost").pack(side="left", padx=(8, 0))
    tick()


@feature("reminder", "fun", "提醒事项", "提", "到点弹窗提醒，写作业/喝水/开会都行", "")
def panel_reminder(app, p):
    body = card(p, "我的提醒", "管家在后台也会守着，到点自动弹出来。")
    wrap, tree = tree_view(body, [("时间", 180), ("内容", 460)], height=8)
    wrap.pack(fill="x")
    items = app.cfg.get("reminders") or []

    def reload_list():
        tree.delete(*tree.get_children())
        for i, r in enumerate(items):
            tree.insert("", "end", iid=str(i), values=(r.get("at", ""), r.get("text", "")))

    reload_list()

    add = card(p, "新增提醒", "")
    row = tk.Frame(add, bg=C["card"])
    row.pack(fill="x")
    now = datetime.datetime.now() + datetime.timedelta(minutes=10)
    time_var = tk.StringVar(value=now.strftime("%Y-%m-%d %H:%M"))
    text_var = tk.StringVar()
    entry(row, width=18, textvariable=time_var).pack(side="left", ipady=4)
    entry(row, width=34, textvariable=text_var).pack(side="left", ipady=4, padx=(8, 0))

    def add_reminder():
        at = time_var.get().strip()
        try:
            datetime.datetime.strptime(at, "%Y-%m-%d %H:%M")
        except ValueError:
            app.toast("时间格式：2026-01-31 20:30")
            return
        txt = text_var.get().strip()
        if not txt:
            app.toast("写点要提醒的事")
            return
        items.append({"at": at, "text": txt, "done": False})
        items.sort(key=lambda x: x.get("at", ""))
        app.cfg.set("reminders", items)
        text_var.set("")
        reload_list()
        app.toast("提醒已添加：%s" % at)

    button(row, "添加", add_reminder, "primary").pack(side="left", padx=(8, 0))

    def remove():
        sel = tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(items):
            app.toast("已删除：%s" % items[idx].get("text"))
            items.pop(idx)
            app.cfg.set("reminders", items)
            reload_list()

    btns = btnrow(body)
    button(btns, "删除选中", remove, "ghost").pack(side="left")
    hint(btns, "  时间格式：2026-01-31 20:30").pack(side="left")


@feature("notes", "fun", "随手便签", "签", "想到什么写什么，自动保存", "")
def panel_notes(app, p):
    body = card(p, "便签", "输入后会自动保存，下次打开还在。")
    wrap, txt = textbox(body, height=14)
    wrap.pack(fill="x")
    txt.configure(state="normal")
    txt.insert("1.0", app.cfg.get("notes") or "")
    saved = {"job": None}

    def save_now(_=None):
        app.cfg.set("notes", txt.get("1.0", "end").rstrip("\n"))
        app.toast("便签已保存 %s" % datetime.datetime.now().strftime("%H:%M:%S"))

    def on_change(_=None):
        if saved["job"]:
            try:
                app.root.after_cancel(saved["job"])
            except (tk.TclError, ValueError):
                pass
        saved["job"] = app.root.after(1500, save_now)

    txt.bind("<<Modified>>", lambda e: (txt.edit_modified(False), on_change()))
    btns = btnrow(body)
    button(btns, "立即保存", save_now, "primary").pack(side="left")
    button(btns, "清空", lambda: (txt.delete("1.0", "end"), save_now()), "ghost").pack(side="left", padx=(8, 0))
    hint(btns, "  共 %d 字" % len(app.cfg.get("notes") or "")).pack(side="left")


@feature("pwdgen", "fun", "密码生成器", "码", "生成又长又硬的随机密码", "")
def panel_pwdgen(app, p):
    body = card(p, "生成强密码", "用 secrets 模块生成，比随手敲的靠谱得多。")
    out_var = tk.StringVar()
    out = entry(body, width=46, textvariable=out_var)
    out.configure(font=("Consolas", 13))
    out.pack(fill="x", ipady=7)
    strength = hint(body, "")
    strength.pack(anchor="w", pady=(6, 0))

    opt = card(p, "选项", "")
    len_var = tk.IntVar(value=16)
    up_var = tk.BooleanVar(value=True)
    dig_var = tk.BooleanVar(value=True)
    sym_var = tk.BooleanVar(value=True)
    row = tk.Frame(opt, bg=C["card"])
    row.pack(fill="x")
    label(row, "长度", size=10).pack(side="left")
    lbl_len = label(row, "16", size=10, fg=C["accent"])
    lbl_len.pack(side="left", padx=6)

    def on_slide(v):
        len_var.set(int(float(v)))
        lbl_len.configure(text=str(int(float(v))))

    sc = tk.Scale(row, from_=6, to=48, orient="horizontal", variable=len_var, command=on_slide,
                  bg=C["card"], fg=C["text"], troughcolor=C["card2"], highlightthickness=0,
                  sliderrelief="flat", showvalue=False, bd=0, length=200)
    sc.pack(side="left", padx=6)
    for text, var in (("大写字母", up_var), ("数字", dig_var), ("符号", sym_var)):
        checkbox(opt, text, var).pack(anchor="w")

    def gen():
        chars = string.ascii_lowercase
        if up_var.get():
            chars += string.ascii_uppercase
        if dig_var.get():
            chars += string.digits
        if sym_var.get():
            chars += "!@#$%^&*()-_=+[]{};:,.?"
        n = max(6, int(len_var.get()))
        pwd = "".join(secrets.choice(chars) for _ in range(n))
        out_var.set(pwd)
        score = min(100, n * 4 + (15 if up_var.get() else 0) + (10 if dig_var.get() else 0) +
                    (15 if sym_var.get() else 0))
        label_txt = "强度：很强 💪" if score >= 85 else "强度：还行" if score >= 60 else "强度：偏弱"
        strength.configure(text=label_txt, fg=C["ok"] if score >= 85 else C["warn"] if score >= 60 else C["danger"])

    def copy():
        if out_var.get():
            app.root.clipboard_clear()
            app.root.clipboard_append(out_var.get())
            app.toast("已复制到剪贴板")

    btns = btnrow(body)
    button(btns, "生成", gen, "primary").pack(side="left")
    button(btns, "复制", copy, "ghost").pack(side="left", padx=(8, 0))
    gen()


@feature("colorpicker", "fun", "屏幕取色器", "色", "鼠标指哪儿取哪儿，设计/写代码都能用", "")
def panel_colorpicker(app, p):
    body = card(p, "实时取色", "把鼠标移到想要的颜色上，实时显示色值；点击按钮复制。")
    row = tk.Frame(body, bg=C["card"])
    row.pack(fill="x")
    swatch = tk.Canvas(row, width=88, height=88, bg=C["card2"], highlightthickness=0)
    swatch.pack(side="left")
    info = tk.Frame(row, bg=C["card"])
    info.pack(side="left", padx=(16, 0), fill="x", expand=True)
    hex_lbl = label(info, "#000000", size=22, weight="bold")
    hex_lbl.pack(anchor="w")
    rgb_lbl = hint(info, "RGB (0, 0, 0)　位置：0, 0")
    rgb_lbl.pack(anchor="w", pady=(4, 0))
    hsl_lbl = hint(info, "")
    hsl_lbl.pack(anchor="w")

    mag = tk.Canvas(p, width=264, height=264, bg=C["card2"], highlightthickness=1,
                    highlightbackground=C["line"])
    mag.pack(anchor="w", pady=(12, 0))

    hist_card = card(p, "取色历史", "")
    hist = tk.Frame(hist_card, bg=C["card"])
    hist.pack(fill="x")
    history = []
    token = app.view_token
    current = {"rgb": (0, 0, 0), "hex": "#000000"}

    def tick():
        if token != app.view_token:
            return
        try:
            x, y = cursor_pos()
            rgb = pixel_at(x, y)
            hx = "#%02X%02X%02X" % rgb
            current["rgb"] = rgb
            current["hex"] = hx
            hex_lbl.configure(text=hx)
            r, g, b = rgb
            rgb_lbl.configure(text="RGB (%d, %d, %d)　位置：%d, %d" % (r, g, b, x, y))
            mx, my = max(r, g, b), min(r, g, b)
            ln = (mx + my) / 2.0 / 255
            s = 0 if mx == my else (mx - my) / (255 - abs(mx + my - 255))
            hsl_lbl.configure(text="亮度 %.0f%%　饱和度 %.0f%%" % (ln * 100, s * 100))
            swatch.delete("all")
            swatch.create_rectangle(0, 0, 88, 88, fill=hx, outline="")
            # 放大镜：以光标为中心 21x21 像素，放大 12 倍
            cell = 12
            mag.delete("all")
            for i in range(-10, 11):
                for j in range(-10, 11):
                    c = pixel_at(x + i, y + j)
                    mag.create_rectangle((i + 10) * cell / 1.0 * 1, (j + 10) * cell,
                                         (i + 11) * cell, (j + 11) * cell,
                                         fill="#%02X%02X%02X" % c, outline="")
            mag.create_rectangle(9 * cell, 9 * cell, 12 * cell, 12 * cell, outline=C["accent"], width=2)
        except Exception:
            pass
        app.root.after(160, tick)

    def copy():
        hx = current["hex"]
        app.root.clipboard_clear()
        app.root.clipboard_append(hx)
        app.toast("已复制 %s" % hx)
        history.insert(0, hx)
        del history[12:]
        for w in hist.winfo_children():
            w.destroy()
        for h in history:
            btn = tk.Button(hist, text=h, bg=h, fg="#000" if sum(current["rgb"]) > 380 else "#fff",
                            font=F(8, "bold"), relief="flat", width=8, cursor="hand2",
                            command=lambda v=h: (app.root.clipboard_clear(), app.root.clipboard_append(v),
                                                 app.toast("已复制 %s" % v)))
            btn.pack(side="left", padx=(0, 6), pady=2, ipady=3)

    btns = btnrow(p)
    button(btns, "复制当前颜色", copy, "primary").pack(side="left")
    hint(btns, "  提示：把鼠标停在目标颜色上再点复制").pack(side="left")
    tick()


@feature("nightlight", "fun", "护眼夜间模式", "眼", "调低蓝光，晚上看屏幕不刺眼", "")
def panel_nightlight(app, p):
    body = card(p, "蓝光过滤强度", "0 = 关闭；数值越大越暖。重启电脑后失效，需要重新开。")
    val = tk.IntVar(value=int(app.cfg.get("night_light") or 0))
    big = label(body, str(val.get()), size=30, weight="bold", fg=C["warn"])
    big.pack(anchor="w")
    sc = tk.Scale(body, from_=0, to=100, orient="horizontal", variable=val,
                  bg=C["card"], fg=C["text"], troughcolor=C["card2"], highlightthickness=0,
                  sliderrelief="flat", showvalue=False, bd=0, length=420)
    sc.pack(fill="x", pady=(4, 0))

    def apply(v=None):
        strength = int(float(v if v is not None else val.get()))
        val.set(strength)
        big.configure(text=str(strength))
        ok = set_gamma(strength)
        app.cfg.set("night_light", strength)
        app._night_light = strength
        if v is not None and not ok:
            app.toast("这台电脑的显卡驱动不支持调节（已保存设置）")

    sc.configure(command=apply)
    row = btnrow(body)
    button(row, "应用", apply, "primary").pack(side="left")
    button(row, "关闭（恢复原色）", lambda: (val.set(0), apply(0)), "ghost").pack(side="left", padx=(8, 0))
    hint(p, "小贴士：晚上 30～50 的强度比较舒服；白天建议关掉。")

    quick = card(p, "快捷档位", "")
    qr = tk.Frame(quick, bg=C["card"])
    qr.pack(fill="x")
    for name, v in (("关闭", 0), ("轻度 25", 25), ("中度 50", 50), ("重度 75", 75)):
        button(qr, name, lambda x=v: (val.set(x), apply(x)), "ghost").pack(side="left", padx=(0, 8))


@feature("volume", "fun", "音量与媒体", "音", "调音量、切歌，不用找键盘上的小按钮", "")
def panel_volume(app, p):
    body = card(p, "音量控制", "通过系统媒体键实现，所有播放器都通用。")
    big = label(body, "♪", size=40, fg=C["accent"])
    big.pack(pady=(0, 6))
    row = tk.Frame(body, bg=C["card"])
    row.pack()
    button(row, "音量 -", lambda: (press_key(VK_VOLUME_DOWN, 3), app.toast("音量 -")),
           "ghost", padx=18, pady=10).pack(side="left", padx=6)
    button(row, "静音", lambda: (press_key(VK_VOLUME_MUTE), app.toast("已静音 / 取消静音")),
           "ghost", padx=18, pady=10).pack(side="left", padx=6)
    button(row, "音量 +", lambda: (press_key(VK_VOLUME_UP, 3), app.toast("音量 +")),
           "ghost", padx=18, pady=10).pack(side="left", padx=6)

    media = card(p, "媒体播放", "")
    mrow = tk.Frame(media, bg=C["card"])
    mrow.pack()
    button(mrow, "上一首", lambda: press_key(VK_MEDIA_PREV), "ghost", padx=14, pady=8).pack(side="left", padx=6)
    button(mrow, "播放 / 暂停", lambda: press_key(VK_MEDIA_PLAY), "primary", padx=14, pady=8).pack(side="left", padx=6)
    button(mrow, "下一首", lambda: press_key(VK_MEDIA_NEXT), "ghost", padx=14, pady=8).pack(side="left", padx=6)

    more = card(p, "更多", "")
    button(more, "打开系统声音设置", lambda: open_path("ms-settings:sound"), "ghost").pack(side="left")


@feature("quicklaunch", "fun", "快捷启动器", "启", "把常用软件放这里，一点就开", "")
def panel_quicklaunch(app, p):
    body = card(p, "我的快捷方式", "收藏常用的 exe / 文件夹，比找桌面图标快。")
    wrap, tree = tree_view(body, [("名称", 220), ("路径", 460)], height=7)
    wrap.pack(fill="x")
    items = app.cfg.get("quick_launch") or []

    def reload_list():
        tree.delete(*tree.get_children())
        for i, path in enumerate(items):
            tree.insert("", "end", iid=str(i), values=(os.path.basename(path), path))

    reload_list()

    def add():
        f = filedialog.askopenfilename(parent=app.root, title="选择要收藏的程序",
                                       filetypes=[("程序", "*.exe"), ("所有文件", "*.*")])
        if not f:
            return
        if f in items:
            app.toast("已经收藏过了")
            return
        items.append(f)
        app.cfg.set("quick_launch", items)
        reload_list()
        app.toast("已收藏：%s" % os.path.basename(f))

    def launch():
        sel = tree.selection()
        if not sel:
            app.toast("先选中一个")
            return
        path = items[int(sel[0])]
        try:
            if path.lower().endswith(".exe"):
                subprocess.Popen([path], cwd=os.path.dirname(path) or None, creationflags=no_window())
            else:
                open_path(path)
            app.toast("已启动：%s" % os.path.basename(path))
        except OSError as e:
            app.toast("启动失败：%s" % e)

    def remove():
        sel = tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        items.pop(idx)
        app.cfg.set("quick_launch", items)
        reload_list()

    btns = btnrow(body)
    button(btns, "添加程序…", add, "primary").pack(side="left")
    button(btns, "启动选中", launch, "ghost").pack(side="left", padx=(8, 0))
    button(btns, "移除", remove, "ghost").pack(side="left", padx=(8, 0))
    tree.bind("<Double-1>", lambda e: launch())


@feature("clip", "fun", "剪贴板历史", "剪", "复制过的东西不再丢，点一下就粘回来", "")
def panel_clipboard(app, p):
    body = card(p, "最近复制的内容", "只在管家打开这个页面时记录，出于隐私不会存到硬盘。")
    wrap, tree = tree_view(body, [("时间", 100), ("内容", 560)], height=10)
    wrap.pack(fill="x")
    items = []

    def add_item(text):
        if not text or len(text) > 2000:
            return
        if items and items[0][1] == text:
            return
        items.insert(0, (datetime.datetime.now().strftime("%H:%M:%S"), text))
        del items[18:]
        tree.delete(*tree.get_children())
        for i, (t, s) in enumerate(items):
            tree.insert("", "end", iid=str(i), values=(t, s.replace("\n", " ⏎ ")[:160]))

    def tick():
        try:
            if not tree.winfo_exists():
                return
            try:
                text = app.root.clipboard_get()
            except tk.TclError:
                text = ""
            add_item(text)
        except Exception:
            pass
        app.root.after(900, tick)

    def copy_back():
        sel = tree.selection()
        if not sel:
            return
        text = items[int(sel[0])][1]
        app.root.clipboard_clear()
        app.root.clipboard_append(text)
        app.toast("已放回剪贴板")

    btns = btnrow(body)
    button(btns, "复制选中", copy_back, "primary").pack(side="left")

    def clear():
        items.clear()
        tree.delete(*tree.get_children())
        app.toast("已清空历史")

    button(btns, "清空", clear, "ghost").pack(side="left", padx=(8, 0))
    tree.bind("<Double-1>", lambda e: copy_back())
    tick()


@feature("shred", "fun", "文件粉碎机", "碎", "多次覆写再删除，普通恢复软件找不回来", "")
def panel_shred(app, p):
    body = card(p, "选择要粉碎的文件", "会用随机数据覆写 3 遍再删除。请确认不是重要文件！")
    listbox_holder = tk.Frame(body, bg=C["card"])
    listbox_holder.pack(fill="x")
    lb = tk.Listbox(listbox_holder, height=6, bg=C["card2"], fg=C["text"], font=F(9), relief="flat",
                    highlightthickness=0, selectbackground=C["danger"], selectforeground="#fff")
    lb.pack(side="left", fill="both", expand=True, ipady=4, ipadx=6)
    sb = ttk.Scrollbar(listbox_holder, orient="vertical", command=lb.yview, style="Dark.Vertical.TScrollbar")
    lb.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    files = []
    status = hint(body, "")
    status.pack(anchor="w", pady=(6, 0))

    def add():
        fs = filedialog.askopenfilenames(parent=app.root, title="选择文件")
        for f in fs:
            if f not in files:
                files.append(f)
                lb.insert("end", f)
        status.configure(text="已选 %d 个文件" % len(files))

    def shred_files():
        sel = lb.curselection()
        targets = [files[i] for i in sel] if sel else list(files)
        if not targets:
            app.toast("先添加文件")
            return
        if not dialog_confirm(app, "确认粉碎",
                              "将永久粉碎 %d 个文件，无法恢复！\n确定吗？" % len(targets), "粉碎", danger=True):
            return

        def work():
            done = 0
            total = 0
            for path in targets:
                try:
                    size = os.path.getsize(path)
                    with open(path, "r+b", buffering=0) as f:
                        for _ in range(3):
                            f.seek(0)
                            f.write(os.urandom(min(size, 1024 * 1024)))
                            f.flush()
                            os.fsync(f.fileno())
                            if size > 1024 * 1024:
                                f.seek(max(0, size - 1024 * 1024))
                                f.write(os.urandom(1024 * 1024))
                                f.flush()
                    os.remove(path)
                    done += 1
                    total += size
                except OSError:
                    pass
            return done, total

        def finished(r):
            done, total = r
            files.clear()
            lb.delete(0, "end")
            status.configure(text="✔ 已粉碎 %d 个文件，释放 %s" % (done, human_size(total)), fg=C["ok"])
            app.toast("粉碎完成")

        app.run_bg(work, finished)

    btns = btnrow(body)
    button(btns, "添加文件…", add, "ghost").pack(side="left")
    button(btns, "开始粉碎", shred_files, "danger").pack(side="left", padx=(8, 0))

    def clear_list():
        files.clear()
        lb.delete(0, "end")

    button(btns, "清空列表", clear_list, "ghost").pack(side="left", padx=(8, 0))
    hint(p, "注意：固态硬盘（SSD）有磨损均衡，物理层面无法保证 100% 覆写，但常规恢复工具已读不到。")


@feature("spin", "fun", "帮我做决定", "定", "选择困难症救星，点一下就出结果", "")
def panel_spin(app, p):
    body = card(p, "把选项写在下面", "一行一个。比如：火锅 / 烤肉 / 面 / 随便。")
    wrap, txt = textbox(body, height=7)
    wrap.pack(fill="x")
    txt.insert("1.0", "火锅\n烤肉\n日料\n面条\n沙拉\n汉堡")
    result = label(body, "？", size=34, weight="bold", fg=C["accent"])
    result.pack(anchor="w", pady=(14, 0))

    def choose():
        opts = [x.strip() for x in txt.get("1.0", "end").splitlines() if x.strip()]
        if not opts:
            app.toast("先写几个选项")
            return
        import random as _r
        final = _r.choice(opts)
        steps = [12]

        def roll():
            if steps[0] <= 0:
                result.configure(text="答：" + final, fg=C["ok"])
                beep(1, 760)
                return
            steps[0] -= 1
            result.configure(text="答：" + _r.choice(opts), fg=C["accent"])
            app.root.after(70, roll)

        roll()

    button(body, "帮我选一个", choose, "primary", padx=20, pady=8).pack(anchor="w", pady=(10, 0))


# ================================================================================
#                                系统工具
# ================================================================================
@feature("autostart", "system", "开机自启动", "自", "开机自动躲在后台，随时待命", "")
def panel_autostart(app, p):
    body = card(p, "开机自启动", "写入当前用户的启动项（HKCU），不需要管理员权限，也不写系统目录。")
    current = get_autostart()
    state_lbl = label(body, "✔ 已设置为开机自启动" if current else "✘ 当前未开启",
                      size=12, weight="bold", fg=C["ok"] if current else C["warn"])
    state_lbl.pack(anchor="w")
    hint(body, "启动命令：%s" % (current or "（未设置）")).pack(anchor="w", pady=(6, 0))

    def toggle():
        on = not bool(get_autostart())
        if set_autostart(on):
            app.cfg.set("autostart", on)
            app.toast("已开启开机自启动" if on else "已关闭开机自启动")
            app.refresh_view()
        else:
            app.toast("设置失败（可能被安全软件拦截）")

    button(body, "关闭自启动" if current else "开启自启动", toggle,
           "danger" if current else "primary", pady=8, padx=20).pack(anchor="w", pady=(12, 0))

    note = card(p, "说明", "")
    hint(note, "· 自启动使用 pythonw.exe，不会弹出黑色控制台窗口。").pack(anchor="w")
    hint(note, "· 如果移动了本 .py 文件的位置，需要重新点一次“开启自启动”。").pack(anchor="w", pady=(4, 0))
    hint(note, "· 也可以把本文件放到：%s" % os.path.join(os.environ.get("APPDATA", ""),
                                                     "Microsoft", "Windows", "Start Menu", "Programs", "Startup")).pack(anchor="w", pady=(4, 0))


@feature("trigger", "system", "唤出方式", "唤", "调一调左键+右键的手感，或者改用热键", "")
def panel_trigger(app, p):
    tr = app.cfg.get("trigger") or {}
    body = card(p, "鼠标手势（左键 + 右键 同时按住）", "按住的时间越短，越容易误触；越长越稳。")
    en_var = tk.BooleanVar(value=bool(tr.get("enabled", True)))
    hot_var = tk.BooleanVar(value=bool(tr.get("hotkey", True)))
    hold_var = tk.IntVar(value=int(tr.get("hold_ms") or 450))
    cool_var = tk.IntVar(value=int(float(tr.get("cooldown") or 2.0) * 10))

    def save():
        app.cfg.set("trigger.enabled", bool(en_var.get()), save=False)
        app.cfg.set("trigger.hotkey", bool(hot_var.get()), save=False)
        app.cfg.set("trigger.hold_ms", max(150, int(hold_var.get())), save=False)
        app.cfg.set("trigger.cooldown", max(0.5, int(cool_var.get()) / 10.0))
        app.toast("触发设置已保存，立即生效")

    checkbox(body, "启用“左键 + 右键 同时按住”呼出", en_var, save).pack(anchor="w")
    checkbox(body, "启用热键 Ctrl + Alt + M", hot_var, save).pack(anchor="w", pady=(4, 0))

    row = tk.Frame(body, bg=C["card"])
    row.pack(fill="x", pady=(12, 0))
    label(row, "需要按住", size=10).pack(side="left")
    sp = tk.Spinbox(row, from_=150, to=2000, increment=50, textvariable=hold_var, width=6, font=F(10),
                    bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
                    highlightthickness=0, command=save)
    sp.pack(side="left", ipady=3, padx=6)
    label(row, "毫秒（450 比较舒服，800 更防误触）", size=10).pack(side="left")

    row2 = tk.Frame(body, bg=C["card"])
    row2.pack(fill="x", pady=(8, 0))
    label(row2, "两次触发间隔至少", size=10).pack(side="left")
    tk.Spinbox(row2, from_=5, to=100, increment=5, textvariable=cool_var, width=6, font=F(10),
               bg=C["card2"], fg=C["text"], relief="flat", buttonbackground=C["card2"],
               highlightthickness=0, command=save).pack(side="left", ipady=3, padx=6)
    label(row2, "× 0.1 秒", size=10).pack(side="left")

    btns = btnrow(body)
    button(btns, "保存设置", save, "primary").pack(side="left")
    button(btns, "测试一下（显示界面）", app.show_window, "ghost").pack(side="left", padx=(8, 0))

    why = card(p, "为什么是“左右键一起按”？", "")
    hint(why, "· 单手就能触发，比记热键轻松；").pack(anchor="w")
    hint(why, "· 正常操作里几乎不会同时按住左右键，误触率低；").pack(anchor="w", pady=(3, 0))
    hint(why, "· 全程用 GetAsyncKeyState 轮询，不安装驱动、不注入任何东西。").pack(anchor="w", pady=(3, 0))


@feature("appearance", "system", "主题外观", "貌", "四种配色，喜欢哪个用哪个", "")
def panel_appearance(app, p):
    body = card(p, "配色方案", "切换会重建界面，但不会丢数据。")
    cur = app.cfg.get("theme") or "midnight"
    grid = tk.Frame(body, bg=C["card"])
    grid.pack(fill="x")

    def set_theme(name):
        app.cfg.set("theme", name)
        app.rebuild()
        app.toast("配色已切换")

    for i, (key, (accent, accent2, label_txt)) in enumerate(PALETTES.items()):
        box = tk.Frame(grid, bg=C["card2"], highlightbackground=C["accent"] if key == cur else C["line"],
                       highlightthickness=2, cursor="hand2")
        box.grid(row=0, column=i, padx=(0, 10), pady=4)
        inner = tk.Frame(box, bg=C["card2"])
        inner.pack(padx=12, pady=10)
        sw = tk.Canvas(inner, width=96, height=34, bg=C["card2"], highlightthickness=0)
        sw.create_rectangle(0, 0, 48, 34, fill=accent, outline="")
        sw.create_rectangle(48, 0, 96, 34, fill=accent2, outline="")
        sw.pack()
        tk.Label(inner, text=label_txt, bg=C["card2"], fg=C["text"], font=F(9)).pack(pady=(6, 0))
        for w in (box, inner, sw):
            w.bind("<Button-1>", lambda e, k=key: set_theme(k))

    behavior = card(p, "行为习惯", "")
    tray_var = tk.BooleanVar(value=bool(app.cfg.get("close_to_tray", True)))
    hidden_var = tk.BooleanVar(value=bool(app.cfg.get("start_hidden", True)))
    sound_var = tk.BooleanVar(value=bool(app.cfg.get("sound", True)))

    def save_b():
        app.cfg.set("close_to_tray", bool(tray_var.get()), save=False)
        app.cfg.set("start_hidden", bool(hidden_var.get()), save=False)
        app.cfg.set("sound", bool(sound_var.get()))
        app.toast("已保存")

    checkbox(behavior, "点关闭按钮时隐藏到后台（不退出）", tray_var, save_b).pack(anchor="w")
    checkbox(behavior, "开机启动时保持静默（不弹界面）", hidden_var, save_b).pack(anchor="w", pady=(4, 0))
    checkbox(behavior, "操作时播放提示音", sound_var, save_b).pack(anchor="w", pady=(4, 0))

    win = card(p, "窗口尺寸", "")
    hint(win, "当前窗口：%d × %d" % (app.root.winfo_width(), app.root.winfo_height())).pack(anchor="w")

    def save_size():
        app.cfg.set("window", {"w": app.root.winfo_width(), "h": app.root.winfo_height()})
        app.toast("已记住当前窗口大小")

    button(win, "记住当前尺寸", save_size, "ghost").pack(anchor="w", pady=(8, 0))


@feature("backup", "system", "配置备份恢复", "备", "换电脑、重装系统前先备份一下", "")
def panel_backup(app, p):
    body = card(p, "数据位置", "")
    hint(body, "配置：%s" % CONFIG_PATH).pack(anchor="w")
    hint(body, "日志：%s" % LOG_PATH).pack(anchor="w", pady=(3, 0))
    hint(body, "截图：%s" % SHOT_DIR).pack(anchor="w", pady=(3, 0))

    def export_cfg():
        path = filedialog.asksaveasfilename(parent=app.root, title="保存配置文件",
                                            defaultextension=".json",
                                            initialfile="clouddesk_backup.json",
                                            filetypes=[("JSON", "*.json")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(app.cfg.data, f, ensure_ascii=False, indent=2)
            app.toast("已导出：%s" % path)
        except OSError as e:
            app.toast("导出失败：%s" % e)

    def import_cfg():
        path = filedialog.askopenfilename(parent=app.root, title="选择配置文件",
                                          filetypes=[("JSON", "*.json")])
        if not path:
            return
        if not dialog_confirm(app, "导入配置", "导入会覆盖当前全部设置（含家长密码），确定吗？", "导入", danger=True):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            app.cfg.data = _deep_merge(json.loads(json.dumps(DEFAULTS)), data)
            app.cfg.save()
            apply_palette(app.cfg.get("theme") or "midnight")
            app.toast("导入成功，正在重启界面…")
            app.rebuild()
        except (OSError, ValueError) as e:
            app.toast("导入失败：%s" % e)

    btns = btnrow(body)
    button(btns, "导出配置", export_cfg, "primary").pack(side="left")
    button(btns, "导入配置", import_cfg, "ghost").pack(side="left", padx=(8, 0))
    button(btns, "打开数据文件夹", lambda: open_path(HOME_DIR), "ghost").pack(side="left", padx=(8, 0))

    reset = card(p, "恢复出厂设置", "会清空所有设置（包括家长密码和拦截规则），但不会删除你的文件。")
    def factory():
        if not dialog_confirm(app, "恢复出厂设置", "确定清空全部设置吗？说完就反悔不了了。", "清空", danger=True):
            return
        clear_hosts_block()
        app.cfg.data = json.loads(json.dumps(DEFAULTS))
        app.cfg.save()
        set_autostart(True)
        app.cfg.set("autostart", True)
        app.toast("已恢复出厂设置，密码回到 1234")
        app.rebuild()

    button(reset, "恢复出厂设置", factory, "danger").pack(anchor="w")


@feature("about", "system", "关于与帮助", "关", "使用说明、快捷键、更新日志", "")
def panel_about(app, p):
    body = card(p, "%s  v%s" % (APP_NAME, VERSION), "纯 Python 标准库实现 · 不联网 · 不上传任何数据")
    intro = (
        "这是一个常驻后台的电脑管家，全部功能都在本机完成。\n\n"
        "【怎么呼出】\n"
        "  ① 鼠标左键 + 右键 同时按住 0.45 秒\n"
        "  ② Ctrl + Alt + M\n"
        "  ③ 再次双击本文件（会唤醒已运行的实例）\n\n"
        "【怎么退出】\n"
        "  界面左下角“退出管家”。家长管制开启时需要家长密码。\n"
        "  也可以在命令行执行：python 电脑管家.py --quit（家长管制开启时要带密码）\n\n"
        "【默认家长密码】1234（第一次进入家长管制后请立刻修改）\n\n"
        "【忘记密码】python 电脑管家.py --reset\n\n"
        "【数据存放】%s\n"
        "  配置、日志、截图都在这个文件夹，删掉它就等于全新开始。\n" % HOME_DIR
    )
    wrap, txt = textbox(body, height=12)
    wrap.pack(fill="x")
    txt.configure(state="normal")
    txt.insert("1.0", intro)
    txt.configure(state="disabled")

    shortcuts = card(p, "功能一览", "共 %d 个功能模块，每个模块里还有细分操作。" % len(FEATURES))
    cats = {}
    for f in FEATURES:
        cats.setdefault(f["cat"], []).append(f["title"])
    for cid, name, badge, _s in CATEGORIES:
        if cid in cats:
            r = tk.Frame(shortcuts, bg=C["card"])
            r.pack(fill="x", pady=2)
            tk.Label(r, text=name, width=10, anchor="w", bg=C["card"], fg=C["accent"], font=F(9, "bold")).pack(side="left")
            tk.Label(r, text="、".join(cats[cid]), anchor="w", bg=C["card"], fg=C["muted"], font=F(9),
                     wraplength=640, justify="left").pack(side="left")

    btns = btnrow(body)
    button(btns, "打开日志", lambda: open_path(LOG_PATH), "ghost").pack(side="left")
    button(btns, "打开数据文件夹", lambda: open_path(HOME_DIR), "ghost").pack(side="left", padx=(8, 0))

    danger = card(p, "安全说明", "")
    hint(danger, "· 管家不会记录键盘输入、不会上传任何数据、不会修改系统文件（除了你主动开启的 hosts 拦截）。").pack(anchor="w")
    hint(danger, "· 家长管制的锁屏、进程结束、hosts 修改都属于本机可见、可关闭的功能。").pack(anchor="w", pady=(3, 0))
    hint(danger, "· 清理功能只处理缓存/临时目录，不会碰你的文档和照片。").pack(anchor="w", pady=(3, 0))


# ================================================================================
#                                  入口
# ================================================================================
def message_box(title, text, style=0x40):
    """无控制台时也能弹提示。"""
    try:
        user32.MessageBoxW(None, text, title, style)
    except OSError:
        print(text)


def reset_all(cfg):
    cfg.set("parental", json.loads(json.dumps(DEFAULTS["parental"])))
    cfg.set("password", {"salt": "", "hash": ""})
    clear_hosts_block()
    message_box(APP_NAME, "已重置：家长管制已关闭，密码恢复为默认的 1234。")


def selftest(app):
    ensure_dirs()
    fails = []
    for feat in FEATURES:
        frame = tk.Frame(app.root, bg=C["bg"])
        try:
            feat["fn"](app, frame)
        except Exception:
            fails.append((feat["id"], traceback.format_exc()))
        try:
            frame.destroy()
        except tk.TclError:
            pass
    try:
        app.show_home()
    except Exception:
        fails.append(("home", traceback.format_exc()))
    print("=" * 60)
    print("功能总数：%d" % len(FEATURES))
    print("构建失败：%d" % len(fails))
    for fid, tb in fails:
        print("-" * 60)
        print("[%s]\n%s" % (fid, tb))
    print("=" * 60)
    return len(fails)


def main():
    global IS_ADMIN
    ensure_dirs()
    args = [a.lower() for a in sys.argv[1:]]
    cfg = Config()
    IS_ADMIN = is_admin()

    if "--reset" in args:
        send_ipc("QUIT")
        time.sleep(1.2)
        cfg.load()
        reset_all(cfg)
        return

    if "--quit" in args:
        if cfg.get("parental.enabled"):
            idx = args.index("--quit")
            pwd = sys.argv[idx + 2] if len(sys.argv) > idx + 2 else ""
            if not verify_password(cfg, pwd):
                message_box(APP_NAME, "家长管制开启中，退出需要密码：\n\npython 电脑管家.py --quit 你的家长密码")
                return
        if send_ipc("QUIT"):
            return
        message_box(APP_NAME, "没有发现正在运行的管家。")
        return

    selftest_mode = "--selftest" in args
    open_id = ""
    if "--open" in args:
        try:
            open_id = sys.argv[sys.argv.index("--open") + 1]
        except (ValueError, IndexError):
            open_id = ""

    # 单实例：已经有管家在跑，就唤醒它
    if not selftest_mode and send_ipc("SHOW"):
        return

    # 首次运行：注册开机自启 + 默认密码
    if cfg.get("first_run", True) and not selftest_mode:
        if cfg.get("autostart", True):
            set_autostart(True)
        cfg.set("first_run", False)
        log("首次运行，已配置开机自启")

    if not cfg.get("password.hash"):
        pass  # 未设置时 verify_password 接受默认密码 1234

    app = App(cfg, start_hidden="--show" not in args, selftest=selftest_mode)
    if not selftest_mode:
        hide_console()
    try:
        if int(cfg.get("night_light") or 0) > 0:
            set_gamma(int(cfg.get("night_light")))
    except Exception:
        pass

    if selftest_mode:
        fails = selftest(app)
        try:
            app.root.destroy()
        except tk.TclError:
            pass
        sys.exit(1 if fails else 0)

    Guard(app).start()
    MouseTrigger(app).start()
    IPCServer(app).start()
    log("管家已启动（pid=%s, admin=%s）" % (os.getpid(), IS_ADMIN))

    hidden = (not open_id) and "--show" not in args and bool(cfg.get("start_hidden", True))
    if not hidden:
        app.root.after(300, app.show_window)
    if open_id:
        app.root.after(600, lambda: app.open_feature(open_id))
    app.root.after(1200, lambda: app.toast("管家已在后台待命 · 左键+右键 同时按住即可唤出"))

    try:
        if cfg.get("first_run") is False and cfg.get("password.hash"):
            pass
    except Exception:
        pass
    app.root.mainloop()


if __name__ == "__main__":
    if IS_WIN:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except (AttributeError, OSError):
                pass
    try:
        main()
    except Exception:
        log("主程序崩溃: %s" % traceback.format_exc())
        message_box(APP_NAME, "启动失败：\n%s" % traceback.format_exc()[-800:], 0x10)
        raise
