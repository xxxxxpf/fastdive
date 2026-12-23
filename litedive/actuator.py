"""Lean cross-platform desktop actuator (Windows SendInput / macOS Quartz / DryRun).

- Windows: pure ctypes SendInput with OUR_TAG in dwExtraInfo, Per-Monitor DPI awareness,
  virtual-screen 0..65535 absolute mapping, UIPI detection, and cursor takeover check.
- macOS: Quartz CGEvent fallback for local dev/testing.
- DryRun: logs actions with zero OS side effects.
"""

from __future__ import annotations

import asyncio
import atexit
import ctypes
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import urlsplit

from .dsl import Action
from .screen import CapturedFrame

OUR_TAG = 0xFA57D17E  # Tag injected events so hooks/detectors distinguish them from user input

# Canonical web URLs used for instant zero-retry fallback when a desktop app is not installed locally.
# Intentionally excludes bare single-letter keys (like "x") so ASR typos never accidentally open random sites.
_WEB_FALLBACKS: dict[str, str] = {
    "抖音": "https://www.douyin.com",
    "douyin": "https://www.douyin.com",
    "b站": "https://www.bilibili.com",
    "哔哩哔哩": "https://www.bilibili.com",
    "bilibili": "https://www.bilibili.com",
    "小红书": "https://www.xiaohongshu.com",
    "xiaohongshu": "https://www.xiaohongshu.com",
    "rednote": "https://www.xiaohongshu.com",
    "知乎": "https://www.zhihu.com",
    "zhihu": "https://www.zhihu.com",
    "微博": "https://weibo.com",
    "weibo": "https://weibo.com",
    "快手": "https://www.kuaishou.com",
    "kuaishou": "https://www.kuaishou.com",
    "youtube": "https://www.youtube.com",
    "油管": "https://www.youtube.com",
    "爱奇艺": "https://www.iqiyi.com",
    "iqiyi": "https://www.iqiyi.com",
    "腾讯视频": "https://v.qq.com",
    "优酷": "https://www.youku.com",
    "youku": "https://www.youku.com",
    "斗鱼": "https://www.douyu.com",
    "douyu": "https://www.douyu.com",
    "虎牙": "https://www.huya.com",
    "huya": "https://www.huya.com",
    "百度": "https://www.baidu.com",
    "baidu": "https://www.baidu.com",
    "谷歌": "https://www.google.com",
    "google": "https://www.google.com",
    "必应": "https://www.bing.com",
    "bing": "https://www.bing.com",
    "github": "https://github.com",
    "淘宝": "https://www.taobao.com",
    "taobao": "https://www.taobao.com",
    "京东": "https://www.jd.com",
    "jd": "https://www.jd.com",
    "豆瓣": "https://www.douban.com",
    "douban": "https://www.douban.com",
    "高德地图": "https://ditu.amap.com",
    "高德": "https://ditu.amap.com",
    "百度地图": "https://map.baidu.com",
    "网易云音乐": "https://music.163.com",
    "qq音乐": "https://y.qq.com",
    "chatgpt": "https://chatgpt.com",
    "deepseek": "https://chat.deepseek.com",
    "kimi": "https://kimi.moonshot.cn",
    "豆包": "https://www.doubao.com",
    "doubao": "https://www.doubao.com",
    "通义千问": "https://tongyi.aliyun.com",
    "千问": "https://tongyi.aliyun.com",
    "qwen": "https://tongyi.aliyun.com",
    "腾讯文档": "https://docs.qq.com",
    "飞书文档": "https://www.feishu.cn",
    "gmail": "https://mail.google.com",
    "qq邮箱": "https://mail.qq.com",
    "163邮箱": "https://mail.163.com",
    "网易邮箱": "https://mail.163.com",
    "twitter": "https://x.com",
    "推特": "https://x.com",
    "x.com": "https://x.com",
    "携程": "https://www.ctrip.com",
    "notion": "https://www.notion.so",
    "figma": "https://www.figma.com",
}

_WEB_EXPLICIT_SUFFIXES: tuple[str, ...] = ("网页版", "网页", "官网", "网站", "首页")


def _norm_app_key(name: str) -> str:
    s = (name or "").strip().lower()
    for ext in (".app", ".exe", ".lnk"):
        if s.endswith(ext):
            s = s[: -len(ext)]
    return s.strip()


def _lookup_web_fallback(raw: str) -> tuple[str | None, bool]:
    """Return (url, explicit_web) for common web services.

    explicit_web=True when the user explicitly asked for '网页版'/'官网' etc., meaning
    we should open the browser directly even if a desktop app happens to be installed.
    """
    key = (raw or "").strip().lower()
    if not key:
        return None, False
    for suf in _WEB_EXPLICIT_SUFFIXES:
        if key.endswith(suf) and len(key) > len(suf):
            base = key[: -len(suf)].strip()
            url = _WEB_FALLBACKS.get(base) or _WEB_FALLBACKS.get(base.replace(" ", ""))
            if url:
                return url, True
    url = _WEB_FALLBACKS.get(key) or _WEB_FALLBACKS.get(key.replace(" ", ""))
    return url, False


def _scan_mac_apps() -> dict[str, str]:
    """Fast (~1-3ms) top-level .app bundle scan across standard macOS app directories."""
    index: dict[str, str] = {}
    dirs = [
        Path("/Applications"),
        Path("/Applications/Utilities"),
        Path("/System/Applications"),
        Path("/System/Applications/Utilities"),
        Path.home() / "Applications",
        Path("/System/Library/CoreServices"),
    ]
    for d in dirs:
        try:
            with os.scandir(d) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith(".app"):
                        continue
                    stem = _norm_app_key(name)
                    if not stem:
                        continue
                    index.setdefault(stem, entry.path)
                    compact = stem.replace(" ", "")
                    if compact:
                        index.setdefault(compact, entry.path)
        except OSError:
            continue
    return index


def _scan_win_apps() -> dict[str, str]:
    """Fast (~3-8ms) Windows Start Menu (.lnk) + Registry App Paths index."""
    index: dict[str, str] = {}

    def _put(raw_key: str, target: str) -> None:
        k = _norm_app_key(raw_key)
        if not k or not target:
            return
        index.setdefault(k, target)
        compact = k.replace(" ", "")
        if compact:
            index.setdefault(compact, target)

    # 1. Registry App Paths (HKLM & HKCU) — ~0.2ms, covers Chrome/Office/WeChat/etc.
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore[import-not-found]

            subpath = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(hive, subpath) as root_key:
                        cnt = winreg.QueryInfoKey(root_key)[0]
                        for i in range(cnt):
                            try:
                                sub_name = winreg.EnumKey(root_key, i)
                                exe_val = ""
                                with winreg.OpenKey(root_key, sub_name) as sk:
                                    try:
                                        val, _ = winreg.QueryValueEx(sk, "")
                                        if isinstance(val, str):
                                            exe_val = val.strip().strip('"')
                                    except OSError:
                                        pass
                                launch = exe_val if (exe_val and os.path.exists(exe_val)) else sub_name
                                _put(sub_name, launch)
                            except OSError:
                                continue
                except OSError:
                    continue
        except Exception:
            pass

    # 2. Start Menu .lnk shortcuts (~3-8ms for 100-300 shortcuts)
    sm_dirs: list[Path] = []
    for env_key in ("ProgramData", "APPDATA"):
        base = os.environ.get(env_key, "")
        if base:
            sm_dirs.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    for sm in sm_dirs:
        if not sm.is_dir():
            continue
        try:
            for root_dir, _dirs, files in os.walk(sm):
                for fn in files:
                    if not fn.lower().endswith(".lnk"):
                        continue
                    stem = fn[:-4].strip()
                    low = stem.lower()
                    if any(skip in low for skip in ("uninstall", "卸载", "readme", "help", "帮助")):
                        continue
                    full_path = os.path.join(root_dir, fn)
                    _put(stem, full_path)
        except OSError:
            continue
    return index


class _LocalAppIndex:
    """Async-warmed in-memory local application index (<0.01ms lookup, 0ms startup blocking)."""

    def __init__(self, scanner: Callable[[], dict[str, str]], *, ttl_s: float = 300.0) -> None:
        self._scanner = scanner
        self._ttl_s = max(30.0, float(ttl_s))
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._apps: dict[str, str] = {}
        self._built_at: float = 0.0
        t = threading.Thread(target=self._refresh_sync, name="litedive-app-index", daemon=True)
        t.start()

    def _refresh_sync(self) -> None:
        try:
            scanned = self._scanner()
        except Exception:
            scanned = {}
        with self._lock:
            self._apps = scanned
            self._built_at = time.monotonic()
            self._ready.set()

    def lookup(self, candidates: list[str] | tuple[str, ...]) -> str | None:
        if not self._ready.is_set():
            self._ready.wait(timeout=0.5)
        with self._lock:
            apps = self._apps
            stale = (time.monotonic() - self._built_at) > self._ttl_s
        hit = self._match(apps, candidates)
        if hit is not None:
            return hit
        if stale:
            self._refresh_sync()
            with self._lock:
                apps = self._apps
            return self._match(apps, candidates)
        return None

    @staticmethod
    def _match(apps: dict[str, str], candidates: list[str] | tuple[str, ...]) -> str | None:
        for cand in candidates:
            k = _norm_app_key(cand)
            if not k:
                continue
            if k in apps:
                return apps[k]
            compact = k.replace(" ", "")
            if compact in apps:
                return apps[compact]
        return None


@dataclass(frozen=True)
class ExecOutcome:
    ok: bool
    note: str = ""
    takeover: bool = False


class Actuator(Protocol):
    async def execute(self, action: Action, frame: CapturedFrame | None) -> ExecOutcome: ...
    def user_took_over(self) -> bool: ...
    def reset_takeover(self) -> None: ...
    def arm_takeover_baseline(self) -> None: ...
    def set_takeover_armed(self, armed: bool, *, watch_mouse: bool = True) -> None: ...
    def register_takeover_callback(self, cb: Callable[[str], None] | None) -> None: ...
    def has_hardware_takeover_hook(self) -> bool: ...
    def takeover_reason(self) -> str: ...
    def close(self) -> None: ...


class _BaseTakeoverMixin:
    """Shared low-latency hardware takeover state (threading.Event + instant wake callback)."""

    def _init_takeover_state(self, takeover_px: int) -> None:
        self._takeover_px = max(20, int(takeover_px))
        # Hardware event hooks use a snappier deadband (default 45px) because they only see genuine
        # physical HID deltas rather than noisy coordinate diffs against async OS cursor positions.
        self._hook_move_px = max(20, min(self._takeover_px, 45))
        self._last_agent_pos: tuple[float, float] | None = None
        self._pre_move_pos: tuple[float, float] | None = None
        self._last_move_at: float = 0.0
        self._last_key_at: float = 0.0
        self._injecting_pointer: bool = False
        self._injecting_key: bool = False
        self._takeover = False
        self._takeover_ev = threading.Event()
        self._takeover_reason_text: str = ""
        self._hook_armed: bool = False
        self._hook_watch_mouse: bool = True
        self._hook_active: bool = False
        self._hook_cb_lock = threading.Lock()
        self._takeover_callback: Callable[[str], None] | None = None
        self._phys_acc_x: float = 0.0
        self._phys_acc_y: float = 0.0
        self._phys_acc_ts: float = 0.0
        self._last_esc_ts: float = 0.0

    def has_hardware_takeover_hook(self) -> bool:
        return bool(self._hook_active)

    def takeover_reason(self) -> str:
        return self._takeover_reason_text or "抢鼠标自动让权"

    def register_takeover_callback(self, cb: Callable[[str], None] | None) -> None:
        with self._hook_cb_lock:
            self._takeover_callback = cb

    def set_takeover_armed(self, armed: bool, *, watch_mouse: bool = True) -> None:
        was_armed = self._hook_armed
        self._hook_watch_mouse = bool(watch_mouse)
        self._hook_armed = bool(armed)
        if not armed or not was_armed:
            self._phys_acc_x = 0.0
            self._phys_acc_y = 0.0
            self._phys_acc_ts = 0.0
            if not armed:
                self._last_esc_ts = 0.0

    def _trigger_hardware_takeover(self, reason: str) -> None:
        if self._takeover_ev.is_set():
            return
        self._takeover_reason_text = reason
        self._takeover = True
        self._takeover_ev.set()
        with self._hook_cb_lock:
            cb = self._takeover_callback
        if cb is not None:
            try:
                cb(reason)
            except Exception:
                pass

    def _interruptible_sleep(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning True immediately (<1ms) if takeover fires."""
        if seconds <= 0:
            return self._takeover_ev.is_set()
        return self._takeover_ev.wait(timeout=seconds)

    def close(self) -> None:
        self._hook_armed = False
        self._hook_active = False


class _MacTakeoverHook:
    """macOS listen-only CGEventTap daemon thread for ~10ms physical mouse / double-Esc abort.

    Uses kCGEventTapOptionListenOnly (never blocks or swallows OS input) and identifies genuine
    physical HID events via kCGEventSourceUnixProcessID == 0 plus injection-window guards,
    so kCGEventSourceUserData is NEVER touched (preserving Safari/WebKit scroll compatibility).
    """

    _kCGHIDEventTap = 0
    _kCGHeadInsertEventTap = 0
    _kCGEventTapOptionListenOnly = 1
    _kCGEventLeftMouseDown = 1
    _kCGEventRightMouseDown = 3
    _kCGEventMouseMoved = 5
    _kCGEventLeftMouseDragged = 6
    _kCGEventKeyDown = 10
    _kCGEventTapDisabledByTimeout = 0xFFFFFFFE
    _kCGEventTapDisabledByUserInput = 0xFFFFFFFF
    _kCGMouseEventDeltaX = 4
    _kCGMouseEventDeltaY = 5
    _kCGKeyboardEventKeycode = 9
    _kCGEventSourceUnixProcessID = 41
    _ESC_KC = 53

    def __init__(self, owner: "MacOSActuator") -> None:
        self._owner = owner
        self._tap: int | None = None
        self._runloop: int | None = None
        self._thread: threading.Thread | None = None
        self._ready_ev = threading.Event()
        self._ok = False
        self._cb_ref = None
        self._stopped = False

    def start(self) -> bool:
        try:
            asvc = self._owner._asvc
            cf = self._owner._cf

            cb_type = ctypes.CFUNCTYPE(
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )
            asvc.CGEventTapCreate.argtypes = [
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint64,
                cb_type,
                ctypes.c_void_p,
            ]
            asvc.CGEventTapCreate.restype = ctypes.c_void_p
            asvc.CGEventTapEnable.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            asvc.CGEventTapEnable.restype = None
            asvc.CGEventGetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            asvc.CGEventGetIntegerValueField.restype = ctypes.c_int64

            cf.CFMachPortCreateRunLoopSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long]
            cf.CFMachPortCreateRunLoopSource.restype = ctypes.c_void_p
            cf.CFMachPortInvalidate.argtypes = [ctypes.c_void_p]
            cf.CFMachPortInvalidate.restype = None
            cf.CFRunLoopGetCurrent.argtypes = []
            cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
            cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            cf.CFRunLoopAddSource.restype = None
            cf.CFRunLoopRun.argtypes = []
            cf.CFRunLoopRun.restype = None
            cf.CFRunLoopStop.argtypes = [ctypes.c_void_p]
            cf.CFRunLoopStop.restype = None

            common_modes = ctypes.c_void_p.in_dll(cf, "kCFRunLoopCommonModes").value
            mask = (
                (1 << self._kCGEventLeftMouseDown)
                | (1 << self._kCGEventRightMouseDown)
                | (1 << self._kCGEventMouseMoved)
                | (1 << self._kCGEventLeftMouseDragged)
                | (1 << self._kCGEventKeyDown)
            )
            owner = self._owner

            def _on_event(_proxy, ev_type, event, _refcon):
                try:
                    if ev_type in (self._kCGEventTapDisabledByTimeout, self._kCGEventTapDisabledByUserInput):
                        if self._tap and not self._stopped:
                            asvc.CGEventTapEnable(self._tap, True)
                        return event
                    if not event or not owner._hook_armed or owner._takeover_ev.is_set():
                        return event

                    src_pid = int(asvc.CGEventGetIntegerValueField(event, self._kCGEventSourceUnixProcessID))
                    if src_pid != 0:
                        return event

                    now = time.monotonic()
                    if ev_type == self._kCGEventKeyDown:
                        if owner._injecting_key or (now - owner._last_key_at) < 0.04:
                            return event
                        kc = int(asvc.CGEventGetIntegerValueField(event, self._kCGKeyboardEventKeycode))
                        if kc == self._ESC_KC:
                            if owner._last_esc_ts > 0.0 and (now - owner._last_esc_ts) <= 0.40:
                                owner._last_esc_ts = 0.0
                                owner._trigger_hardware_takeover("双击 Esc 急停")
                            else:
                                owner._last_esc_ts = now
                        return event

                    if not owner._hook_watch_mouse:
                        return event
                    if owner._injecting_pointer:
                        return event

                    # Guard against our own NULL-source synthetic CGEvents echoing through HID tap
                    recently_injected = (now - owner._last_move_at) < 0.04
                    if recently_injected and owner._last_agent_pos is not None:
                        pt = asvc.CGEventGetLocation(event)
                        if math.hypot(float(pt.x) - owner._last_agent_pos[0], float(pt.y) - owner._last_agent_pos[1]) <= 14.0:
                            return event

                    if ev_type in (self._kCGEventLeftMouseDown, self._kCGEventRightMouseDown):
                        if not recently_injected:
                            owner._trigger_hardware_takeover("抢鼠标自动让权")
                        return event

                    if ev_type in (self._kCGEventMouseMoved, self._kCGEventLeftMouseDragged):
                        dx = float(asvc.CGEventGetIntegerValueField(event, self._kCGMouseEventDeltaX))
                        dy = float(asvc.CGEventGetIntegerValueField(event, self._kCGMouseEventDeltaY))
                        if dx == 0.0 and dy == 0.0:
                            return event
                        if owner._phys_acc_ts <= 0.0 or (now - owner._phys_acc_ts) > 0.35:
                            owner._phys_acc_x = 0.0
                            owner._phys_acc_y = 0.0
                        owner._phys_acc_x += dx
                        owner._phys_acc_y += dy
                        owner._phys_acc_ts = now
                        if math.hypot(owner._phys_acc_x, owner._phys_acc_y) >= owner._hook_move_px:
                            owner._trigger_hardware_takeover("抢鼠标自动让权")
                except Exception:
                    pass
                return event

            self._cb_ref = cb_type(_on_event)

            def _worker() -> None:
                tap = asvc.CGEventTapCreate(
                    self._kCGHIDEventTap,
                    self._kCGHeadInsertEventTap,
                    self._kCGEventTapOptionListenOnly,
                    mask,
                    self._cb_ref,
                    None,
                )
                if not tap:
                    self._ok = False
                    self._ready_ev.set()
                    return
                src = cf.CFMachPortCreateRunLoopSource(None, tap, 0)
                if not src:
                    cf.CFMachPortInvalidate(tap)
                    cf.CFRelease(tap)
                    self._ok = False
                    self._ready_ev.set()
                    return
                rl = cf.CFRunLoopGetCurrent()
                self._tap = tap
                self._runloop = rl
                cf.CFRunLoopAddSource(rl, src, common_modes)
                asvc.CGEventTapEnable(tap, True)
                self._ok = True
                self._ready_ev.set()
                try:
                    cf.CFRunLoopRun()
                finally:
                    try:
                        asvc.CGEventTapEnable(tap, False)
                    except Exception:
                        pass
                    try:
                        cf.CFMachPortInvalidate(tap)
                    except Exception:
                        pass
                    try:
                        cf.CFRelease(src)
                        cf.CFRelease(tap)
                    except Exception:
                        pass
                    self._tap = None
                    self._runloop = None

            self._thread = threading.Thread(target=_worker, name="litedive-mac-takeover", daemon=True)
            self._thread.start()
            self._ready_ev.wait(timeout=0.5)
            return self._ok
        except Exception:
            return False

    def stop(self) -> None:
        self._stopped = True
        rl = self._runloop
        if rl:
            try:
                self._owner._cf.CFRunLoopStop(rl)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.3)


class _WinTakeoverHook:
    """Windows WH_MOUSE_LL + WH_KEYBOARD_LL daemon thread for ~10ms physical abort."""

    _WH_KEYBOARD_LL = 13
    _WH_MOUSE_LL = 14
    _WM_QUIT = 0x0012
    _WM_KEYDOWN = 0x0100
    _WM_MOUSEMOVE = 0x0200
    _WM_LBUTTONDOWN = 0x0201
    _WM_RBUTTONDOWN = 0x0204
    _VK_ESCAPE = 0x1B
    _LLMHF_INJECTED = 0x00000001
    _LLMHF_LOWER_IL_INJECTED = 0x00000002
    _LLKHF_INJECTED = 0x00000010
    _LLKHF_LOWER_IL_INJECTED = 0x00000002

    def __init__(self, owner: "WindowsActuator") -> None:
        self._owner = owner
        self._thread: threading.Thread | None = None
        self._tid: int = 0
        self._ready_ev = threading.Event()
        self._ok = False
        self._mouse_cb = None
        self._kbd_cb = None
        self._last_phys_pt: tuple[int, int] | None = None

    def start(self) -> bool:
        try:
            wintypes = self._owner._wintypes
            user32 = self._owner._user32
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class MSLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [
                    ("pt", wintypes.POINT),
                    ("mouseData", wintypes.DWORD),
                    ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.c_size_t),
                ]

            class KBDLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [
                    ("vkCode", wintypes.DWORD),
                    ("scanCode", wintypes.DWORD),
                    ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.c_size_t),
                ]

            LRESULT = ctypes.c_ssize_t
            HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

            user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
            user32.SetWindowsHookExW.restype = wintypes.HHOOK
            user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
            user32.CallNextHookEx.restype = LRESULT
            user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
            user32.UnhookWindowsHookEx.restype = wintypes.BOOL
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = wintypes.BOOL
            user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostThreadMessageW.restype = wintypes.BOOL
            kernel32.GetCurrentThreadId.argtypes = []
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD

            owner = self._owner
            mouse_hook_ref: list[int] = [0]
            kbd_hook_ref: list[int] = [0]

            def _on_mouse(n_code, w_param, l_param):
                try:
                    if n_code >= 0 and owner._hook_armed and owner._hook_watch_mouse and not owner._takeover_ev.is_set():
                        info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                        injected = bool(info.flags & (self._LLMHF_INJECTED | self._LLMHF_LOWER_IL_INJECTED)) or (
                            info.dwExtraInfo == OUR_TAG
                        )
                        if not injected and not owner._injecting_pointer:
                            if w_param in (self._WM_LBUTTONDOWN, self._WM_RBUTTONDOWN):
                                owner._trigger_hardware_takeover("抢鼠标自动让权")
                            elif w_param == self._WM_MOUSEMOVE:
                                x, y = int(info.pt.x), int(info.pt.y)
                                now = time.monotonic()
                                if self._last_phys_pt is None or owner._phys_acc_ts <= 0.0 or (now - owner._phys_acc_ts) > 0.35:
                                    owner._phys_acc_x = 0.0
                                    owner._phys_acc_y = 0.0
                                    self._last_phys_pt = (x, y)
                                    owner._phys_acc_ts = now
                                else:
                                    owner._phys_acc_x += x - self._last_phys_pt[0]
                                    owner._phys_acc_y += y - self._last_phys_pt[1]
                                    self._last_phys_pt = (x, y)
                                    owner._phys_acc_ts = now
                                    if math.hypot(owner._phys_acc_x, owner._phys_acc_y) >= owner._hook_move_px:
                                        owner._trigger_hardware_takeover("抢鼠标自动让权")
                    elif not owner._hook_armed:
                        self._last_phys_pt = None
                except Exception:
                    pass
                return user32.CallNextHookEx(mouse_hook_ref[0], n_code, w_param, l_param)

            def _on_kbd(n_code, w_param, l_param):
                try:
                    if n_code >= 0 and owner._hook_armed and not owner._takeover_ev.is_set() and w_param == self._WM_KEYDOWN:
                        info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                        injected = bool(info.flags & (self._LLKHF_INJECTED | self._LLKHF_LOWER_IL_INJECTED)) or (
                            info.dwExtraInfo == OUR_TAG
                        )
                        if not injected and int(info.vkCode) == self._VK_ESCAPE:
                            now = time.monotonic()
                            if owner._last_esc_ts > 0.0 and (now - owner._last_esc_ts) <= 0.40:
                                owner._last_esc_ts = 0.0
                                owner._trigger_hardware_takeover("双击 Esc 急停")
                            else:
                                owner._last_esc_ts = now
                except Exception:
                    pass
                return user32.CallNextHookEx(kbd_hook_ref[0], n_code, w_param, l_param)

            self._mouse_cb = HOOKPROC(_on_mouse)
            self._kbd_cb = HOOKPROC(_on_kbd)

            def _worker() -> None:
                self._tid = int(kernel32.GetCurrentThreadId())
                mh = user32.SetWindowsHookExW(self._WH_MOUSE_LL, self._mouse_cb, None, 0)
                kh = user32.SetWindowsHookExW(self._WH_KEYBOARD_LL, self._kbd_cb, None, 0)
                mouse_hook_ref[0] = mh or 0
                kbd_hook_ref[0] = kh or 0
                if not mh and not kh:
                    self._ok = False
                    self._ready_ev.set()
                    return
                self._ok = True
                self._ready_ev.set()
                msg = wintypes.MSG()
                try:
                    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                        pass
                finally:
                    if mh:
                        user32.UnhookWindowsHookEx(mh)
                    if kh:
                        user32.UnhookWindowsHookEx(kh)

            self._thread = threading.Thread(target=_worker, name="litedive-win-takeover", daemon=True)
            self._thread.start()
            self._ready_ev.wait(timeout=0.5)
            return self._ok
        except Exception:
            return False

    def stop(self) -> None:
        if self._tid:
            try:
                self._owner._user32.PostThreadMessageW(self._tid, self._WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.3)


def resolve_norm(x_norm: int, y_norm: int, frame: CapturedFrame | None) -> tuple[int, int]:
    """Project image-local 0..1000 coordinates into full-monitor global 0..1000 coordinates.

    When `frame.roi` is set (Auto-Zoom / z / WindowZoom), the VLM outputs standard 0..1000
    coordinates relative to the cropped image; this projects them back to global 0..1000.
    """
    if frame is None or frame.roi is None:
        return int(x_norm), int(y_norm)
    rx0, ry0, rx1, ry1 = frame.roi
    gx = rx0 + round((x_norm / 1000.0) * (rx1 - rx0))
    gy = ry0 + round((y_norm / 1000.0) * (ry1 - ry0))
    return max(0, min(1000, int(gx))), max(0, min(1000, int(gy)))


def norm_to_screen(x_norm: int, y_norm: int, frame: CapturedFrame | None) -> tuple[int, int]:
    if frame is None:
        return x_norm, y_norm
    if frame.roi is not None:
        rx0, ry0, rx1, ry1 = frame.roi
        gx_f = rx0 + (x_norm / 1000.0) * (rx1 - rx0)
        gy_f = ry0 + (y_norm / 1000.0) * (ry1 - ry0)
    else:
        gx_f = float(x_norm)
        gy_f = float(y_norm)
    px = frame.monitor_left + round(gx_f * max(1, frame.monitor_width - 1) / 1000.0)
    py = frame.monitor_top + round(gy_f * max(1, frame.monitor_height - 1) / 1000.0)
    return int(px), int(py)


class DryRunActuator:
    """Safe no-op actuator that records all actions for dry-run and testing."""

    def __init__(self) -> None:
        self.history: list[tuple[Action, tuple[int, int] | None]] = []
        self._takeover = False

    async def execute(self, action: Action, frame: CapturedFrame | None) -> ExecOutcome:
        if action.op == "w":
            await asyncio.sleep(min(0.05, action.args.get("ms", 100) / 1000.0))
        pt = None
        if "x" in action.args and "y" in action.args:
            pt = norm_to_screen(action.args["x"], action.args["y"], frame)
        self.history.append((action, pt))
        return ExecOutcome(ok=True, note=f"dry-run: {action.summary()}")

    def user_took_over(self) -> bool:
        return self._takeover

    def reset_takeover(self) -> None:
        self._takeover = False

    def arm_takeover_baseline(self) -> None:
        pass

    def set_takeover_armed(self, armed: bool, *, watch_mouse: bool = True) -> None:
        pass

    def register_takeover_callback(self, cb: Callable[[str], None] | None) -> None:
        pass

    def has_hardware_takeover_hook(self) -> bool:
        return False

    def takeover_reason(self) -> str:
        return "抢鼠标自动让权"

    def close(self) -> None:
        pass

    def capture_focus(self) -> int | None:
        return None

    def restore_focus(self, token: int | None) -> bool:
        return False


class WindowsActuator(_BaseTakeoverMixin):
    """Direct ctypes SendInput actuator with Per-Monitor DPI awareness and ~10ms hook takeover."""

    _VK: dict[str, int] = {
        **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"},
        **{c: ord(c) for c in "0123456789"},
        "-": 0xBD,
        "minus": 0xBD,
        "dash": 0xBD,
        "hyphen": 0xBD,
        "=": 0xBB,
        "equal": 0xBB,
        "equals": 0xBB,
        "plus": 0xBB,
        "[": 0xDB,
        "bracketleft": 0xDB,
        "lbracket": 0xDB,
        "]": 0xDD,
        "bracketright": 0xDD,
        "rbracket": 0xDD,
        "\\": 0xDC,
        "backslash": 0xDC,
        ";": 0xBA,
        "semicolon": 0xBA,
        "'": 0xDE,
        "quote": 0xDE,
        "apostrophe": 0xDE,
        ",": 0xBC,
        "comma": 0xBC,
        ".": 0xBE,
        "period": 0xBE,
        "dot": 0xBE,
        "/": 0xBF,
        "slash": 0xBF,
        "`": 0xC0,
        "backtick": 0xC0,
        "grave": 0xC0,
        "enter": 0x0D,
        "return": 0x0D,
        "tab": 0x09,
        "space": 0x20,
        "spacebar": 0x20,
        "backspace": 0x08,
        "bksp": 0x08,
        "delete": 0x2E,
        "del": 0x2E,
        "forwarddelete": 0x2E,
        "insert": 0x2D,
        "ins": 0x2D,
        "esc": 0x1B,
        "escape": 0x1B,
        "home": 0x24,
        "end": 0x23,
        "pageup": 0x21,
        "pgup": 0x21,
        "pagedown": 0x22,
        "pgdn": 0x22,
        "pgdown": 0x22,
        "left": 0x25,
        "arrowleft": 0x25,
        "up": 0x26,
        "arrowup": 0x26,
        "right": 0x27,
        "arrowright": 0x27,
        "down": 0x28,
        "arrowdown": 0x28,
        "ctrl": 0xA2,
        "control": 0xA2,
        "alt": 0xA4,
        "option": 0xA4,
        "shift": 0xA0,
        "win": 0x5B,
        "cmd": 0x5B,
        "command": 0x5B,
        "meta": 0x5B,
        **{f"f{i}": 0x6F + i for i in range(1, 13)},
    }
    _EXTENDED_VKS: frozenset[int] = frozenset(
        {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C}
    )
    _WIN_APP_ALIASES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
        # alias -> (launch/index candidate names, existing window title keywords to bring to front)
        "计算器": (("calc.exe", "计算器", "calculator"), ("计算器", "calculator")),
        "calculator": (("calc.exe", "calculator", "计算器"), ("计算器", "calculator")),
        "记事本": (("notepad.exe", "记事本", "notepad"), ("记事本", "notepad")),
        "notepad": (("notepad.exe", "notepad", "记事本"), ("记事本", "notepad")),
        "画图": (("mspaint.exe", "画图", "paint"), ("画图", "paint")),
        "资源管理器": (("explorer.exe",), ("文件资源管理器", "file explorer")),
        "explorer": (("explorer.exe",), ("文件资源管理器", "file explorer")),
        "excel": (("excel", "microsoft excel"), ("excel",)),
        "microsoft excel": (("excel", "microsoft excel"), ("excel",)),
        "word": (("winword", "word", "microsoft word"), ("word",)),
        "microsoft word": (("winword", "word", "microsoft word"), ("word",)),
        "ppt": (("powerpnt", "powerpoint", "microsoft powerpoint"), ("powerpoint",)),
        "powerpoint": (("powerpnt", "powerpoint", "microsoft powerpoint"), ("powerpoint",)),
        "microsoft powerpoint": (("powerpnt", "powerpoint", "microsoft powerpoint"), ("powerpoint",)),
        "chrome": (("chrome", "google chrome"), ("google chrome", "chrome")),
        "google chrome": (("chrome", "google chrome"), ("google chrome", "chrome")),
        "浏览器": (("msedge", "chrome", "microsoft edge", "google chrome"), ("edge", "chrome")),
        "edge": (("msedge", "microsoft edge"), ("edge",)),
        "microsoft edge": (("msedge", "microsoft edge"), ("edge",)),
        "firefox": (("firefox", "mozilla firefox"), ("firefox",)),
        "火狐": (("firefox", "mozilla firefox"), ("firefox",)),
        "微信": (("WeChat", "微信"), ("微信", "wechat")),
        "wechat": (("WeChat", "微信"), ("微信", "wechat")),
        "企业微信": (("WXWork", "企业微信", "WeCom"), ("企业微信", "wecom")),
        "飞书": (("Feishu", "飞书", "Lark"), ("飞书", "feishu", "lark")),
        "钉钉": (("DingTalk", "钉钉"), ("钉钉", "dingtalk")),
        "腾讯会议": (("wemeetapp", "腾讯会议", "Tencent Meeting"), ("腾讯会议", "voov")),
        "qq": (("QQ", "QQNT"), ("qq",)),
        "网易云音乐": (("cloudmusic", "网易云音乐"), ("网易云音乐",)),
        "qq音乐": (("QQMusic", "QQ音乐"), ("qq音乐",)),
        "哔哩哔哩": (("哔哩哔哩", "bilibili"), ("哔哩哔哩", "bilibili")),
        "b站": (("哔哩哔哩", "bilibili"), ("哔哩哔哩", "bilibili")),
        "抖音": (("抖音", "Douyin"), ("抖音", "douyin")),
        "小红书": (("小红书", "Xiaohongshu"), ("小红书",)),
        "豆包": (("豆包", "Doubao"), ("豆包", "doubao")),
        "wps": (("wps", "WPS Office"), ("wps",)),
        "剪映": (("JianyingPro", "剪映专业版", "剪映"), ("剪映",)),
        "vscode": (("code", "visual studio code"), ("visual studio code",)),
        "visual studio code": (("code", "visual studio code"), ("visual studio code",)),
        "cursor": (("cursor",), ("cursor",)),
        "终端": (("wt", "Windows Terminal", "cmd.exe"), ("windows powershell", "终端", "terminal", "cmd")),
        "terminal": (("wt", "Windows Terminal", "cmd.exe"), ("windows powershell", "终端", "terminal", "cmd")),
        "设置": (("ms-settings:",), ("设置", "settings")),
        "settings": (("ms-settings:",), ("设置", "settings")),
    }

    def __init__(self, takeover_px: int = 90) -> None:
        from ctypes import wintypes

        self._wintypes = wintypes
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            self._user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                self._user32.SetProcessDPIAware()
            except Exception:
                pass

        self._init_takeover_state(takeover_px)
        self._hook: _WinTakeoverHook | None = None

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", wintypes.DWORD),
                ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD),
            ]

        class _UNION(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", _UNION)]

        self._MOUSEINPUT = MOUSEINPUT
        self._KEYBDINPUT = KEYBDINPUT
        self._INPUT = INPUT
        self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = wintypes.UINT
        self._hook = _WinTakeoverHook(self)
        self._hook_active = self._hook.start()
        self._app_index = _LocalAppIndex(_scan_win_apps)
        atexit.register(self.close)

    def close(self) -> None:
        super().close()
        if self._hook is not None:
            self._hook.stop()
            self._hook = None

    def _cursor_pos(self) -> tuple[int, int]:
        pt = self._wintypes.POINT()
        self._user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def user_took_over(self) -> bool:
        if self._takeover or self._takeover_ev.is_set():
            self._takeover = True
            return True
        if self._hook_active:
            return False
        if self._injecting_pointer:
            return False
        if self._last_agent_pos is not None and (time.monotonic() - self._last_move_at) > 0.22:
            cx, cy = self._cursor_pos()
            ax, ay = self._last_agent_pos
            if math.hypot(cx - ax, cy - ay) > self._takeover_px:
                # Ignore stale OS position if cursor never left pre-move coordinates
                if self._pre_move_pos is not None and math.hypot(cx - self._pre_move_pos[0], cy - self._pre_move_pos[1]) <= 15:
                    return False
                self._takeover = True
                self._takeover_ev.set()
                return True
        return False

    def arm_takeover_baseline(self) -> None:
        if self._last_agent_pos is None and not self._injecting_pointer:
            self._last_agent_pos = self._cursor_pos()
            self._pre_move_pos = None
            self._last_move_at = time.monotonic()

    def reset_takeover(self) -> None:
        self._takeover = False
        self._takeover_ev.clear()
        self._takeover_reason_text = ""
        self._last_agent_pos = None
        self._pre_move_pos = None
        self._last_move_at = 0.0
        self._phys_acc_x = 0.0
        self._phys_acc_y = 0.0
        self._phys_acc_ts = 0.0
        self._last_esc_ts = 0.0

    def _send(self, items: list) -> None:
        arr = (self._INPUT * len(items))(*items)
        sent = self._user32.SendInput(len(items), arr, ctypes.sizeof(self._INPUT))
        if sent != len(items):
            raise OSError(f"SendInput 仅送达 {sent}/{len(items)}（目标窗口可能是管理员权限 UIPI 隔离）")

    def _mouse(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0):
        inp = self._INPUT()
        inp.type = 0
        inp.mi = self._MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, OUR_TAG)
        return inp

    def _key(self, vk: int = 0, scan: int = 0, flags: int = 0):
        inp = self._INPUT()
        inp.type = 1
        inp.ki = self._KEYBDINPUT(vk, scan, flags, 0, OUR_TAG)
        return inp

    def _abs_coords(self, x: int, y: int) -> tuple[int, int]:
        left = self._user32.GetSystemMetrics(76)
        top = self._user32.GetSystemMetrics(77)
        width = max(2, self._user32.GetSystemMetrics(78))
        height = max(2, self._user32.GetSystemMetrics(79))
        ax = max(0, min(65535, round((x - left) * 65535 / (width - 1))))
        ay = max(0, min(65535, round((y - top) * 65535 / (height - 1))))
        return ax, ay

    def _move_to(self, x: int, y: int) -> None:
        self._injecting_pointer = True
        try:
            self._pre_move_pos = self._cursor_pos()
            ax, ay = self._abs_coords(x, y)
            # MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
            self._send([self._mouse(0x0001 | 0x8000 | 0x4000, ax, ay)])
            time.sleep(0.012)
            # Record commanded target coordinates directly (never stale pre-vsync _cursor_pos!)
            self._last_agent_pos = (int(x), int(y))
            self._last_move_at = time.monotonic()
        finally:
            self._injecting_pointer = False

    def _focus_existing_window(self, keywords: tuple[str, ...]) -> bool:
        """Bring an existing visible top-level window matching keywords to foreground."""
        matched: list[int] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, self._wintypes.HWND, self._wintypes.LPARAM)

        def _cb(hwnd: int, _lparam: int) -> bool:
            if not self._user32.IsWindowVisible(hwnd):
                return True
            length = self._user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            self._user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.lower()
            if any(kw in title for kw in keywords):
                matched.append(hwnd)
                return False
            return True

        try:
            self._user32.EnumWindows(enum_proc(_cb), 0)
            if not matched:
                return False
            hwnd = matched[0]
            if self._user32.IsIconic(hwnd):
                self._user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            self._user32.SetForegroundWindow(hwnd)
            return True
        except Exception:
            return False

    def _set_clipboard_win(self, text: str) -> None:
        """Write UTF-16LE text directly to Windows clipboard via Win32 ctypes (zero deps)."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GlobalAlloc.argtypes = [self._wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = self._wintypes.BOOL
        self._user32.OpenClipboard.argtypes = [self._wintypes.HWND]
        self._user32.OpenClipboard.restype = self._wintypes.BOOL
        self._user32.SetClipboardData.argtypes = [self._wintypes.UINT, ctypes.c_void_p]
        self._user32.SetClipboardData.restype = ctypes.c_void_p

        data = (text + "\x00").encode("utf-16-le")
        for _ in range(5):
            if self._user32.OpenClipboard(None):
                break
            time.sleep(0.01)
        else:
            raise OSError("无法打开 Windows 剪贴板")
        try:
            self._user32.EmptyClipboard()
            hmem = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
            if not hmem:
                raise OSError("GlobalAlloc 失败")
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                raise OSError("GlobalLock 失败")
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hmem)
            if not self._user32.SetClipboardData(13, hmem):  # CF_UNICODETEXT
                raise OSError("SetClipboardData 失败")
        finally:
            self._user32.CloseClipboard()

    def capture_focus(self) -> int | None:
        try:
            hwnd = int(self._user32.GetForegroundWindow() or 0)
            return hwnd or None
        except Exception:
            return None

    def restore_focus(self, token: int | None) -> bool:
        if not token:
            return False
        try:
            cur = int(self._user32.GetForegroundWindow() or 0)
            if cur == token:
                return True
            if self._user32.IsWindow(token):
                self._user32.SetForegroundWindow(token)
                time.sleep(0.035)
                return True
        except Exception:
            pass
        return False

    def _run_sync(self, action: Action, frame: CapturedFrame | None) -> ExecOutcome:
        if self.user_took_over():
            return ExecOutcome(ok=False, note="检测到用户接管鼠标，已停止", takeover=True)
        op, args = action.op, action.args
        try:
            if op == "m":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._move_to(px, py)
            elif op == "c":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._move_to(px, py)
                self._send([self._mouse(0x0002), self._mouse(0x0004)])
            elif op == "dc":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._move_to(px, py)
                self._send([self._mouse(0x0002), self._mouse(0x0004)])
                time.sleep(0.04)
                self._send([self._mouse(0x0002), self._mouse(0x0004)])
            elif op == "rc":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._move_to(px, py)
                self._send([self._mouse(0x0008), self._mouse(0x0010)])
            elif op == "d":
                x1, y1 = norm_to_screen(args["x1"], args["y1"], frame)
                x2, y2 = norm_to_screen(args["x2"], args["y2"], frame)
                self._move_to(x1, y1)
                if self._interruptible_sleep(0.02):
                    return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                self._send([self._mouse(0x0002)])  # LEFTDOWN
                try:
                    if self._interruptible_sleep(0.045):
                        return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                    steps = 10
                    for i in range(1, steps + 1):
                        if self.user_took_over():
                            return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                        frac = i / steps
                        ix = round(x1 + (x2 - x1) * frac)
                        iy = round(y1 + (y2 - y1) * frac)
                        self._move_to(ix, iy)
                    self._interruptible_sleep(0.035)
                finally:
                    self._send([self._mouse(0x0004)])  # Always release LEFTUP on abort
            elif op == "s":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._move_to(px, py)
                # Positive dy in DSL = scroll down = negative wheel delta in Windows
                delta = -int(args["dy"]) * 120
                self._send([self._mouse(0x0800, data=delta)])
            elif op == "t":
                # Auto-upgrade >=4 chars to O(1) clipboard paste (plan.md §3.7.3: 75-150ms -> ~15ms)
                text_val = args["text"]
                if len(text_val) >= 4:
                    self._set_clipboard_win(text_val)
                    if self.user_took_over():
                        return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                    vks = [self._VK["ctrl"], self._VK["v"]]
                    self._send([self._key(vk, 0, 0) for vk in vks] + [self._key(vk, 0, 0x0002) for vk in reversed(vks)])
                    self._interruptible_sleep(0.015)
                else:
                    utf16 = text_val.encode("utf-16-le")
                    for i in range(0, len(utf16), 2):
                        if self.user_took_over():
                            return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                        unit = int.from_bytes(utf16[i : i + 2], "little")
                        self._send([self._key(0, unit, 0x0004), self._key(0, unit, 0x0004 | 0x0002)])
                        if self._interruptible_sleep(0.004):
                            return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
            elif op == "p":
                self._set_clipboard_win(args["text"])
                if self.user_took_over():
                    return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                vks = [self._VK["ctrl"], self._VK["v"]]
                self._send([self._key(vk, 0, 0) for vk in vks] + [self._key(vk, 0, 0x0002) for vk in reversed(vks)])
                self._interruptible_sleep(0.02)
            elif op == "k":
                keys = [k.strip() for k in args["keys"].split("+") if k.strip()]
                vks = [self._VK[k] for k in keys]
                downs = [self._key(vk, 0, 0x0001 if vk in self._EXTENDED_VKS else 0) for vk in vks]
                ups = [
                    self._key(vk, 0, 0x0002 | (0x0001 if vk in self._EXTENDED_VKS else 0))
                    for vk in reversed(vks)
                ]
                self._send(downs + ups)
            elif op == "o":
                raw_target = args["app"].strip()
                parsed = urlsplit(raw_target)
                if parsed.scheme in ("http", "https") and parsed.netloc:
                    import webbrowser

                    webbrowser.open(raw_target)
                else:
                    web_url, explicit_web = _lookup_web_fallback(raw_target)
                    if explicit_web and web_url:
                        import webbrowser

                        webbrowser.open(web_url)
                        self._interruptible_sleep(0.02)
                        return ExecOutcome(ok=True, note=f'o "{web_url}" (直开网页)')

                    entry = self._WIN_APP_ALIASES.get(raw_target.lower())
                    if entry:
                        cands, keywords = entry
                    else:
                        cands, keywords = (raw_target,), (raw_target.lower(),)

                    if not self._focus_existing_window(keywords):
                        indexed = self._app_index.lookup(cands)
                        if indexed is not None:
                            os.startfile(indexed)  # type: ignore[attr-defined]
                        else:
                            # Built-in URI schemes (ms-settings:) or PATH executables (calc.exe / wt / code)
                            builtin_hit: str | None = None
                            for c in cands:
                                if c.endswith(":") or shutil.which(c):
                                    builtin_hit = c
                                    break
                            if builtin_hit is not None:
                                os.startfile(builtin_hit)  # type: ignore[attr-defined]
                            elif web_url:
                                import webbrowser

                                webbrowser.open(web_url)
                                self._interruptible_sleep(0.02)
                                return ExecOutcome(ok=True, note=f'o "{web_url}" (未装桌面端，已直开网页)')
                            else:
                                os.startfile(cands[0])  # type: ignore[attr-defined]
                # ChangeGate handles visual settle detection; avoid hardcoded 150ms sleep (plan.md §3.7.3)
                self._interruptible_sleep(0.02)
            elif op == "w":
                if self._interruptible_sleep(args["ms"] / 1000.0):
                    return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
            return ExecOutcome(ok=True, note=action.summary())
        except KeyError as exc:
            return ExecOutcome(ok=False, note=f"未知按键: {exc}")
        except OSError as exc:
            return ExecOutcome(ok=False, note=str(exc))

    async def execute(self, action: Action, frame: CapturedFrame | None) -> ExecOutcome:
        return await asyncio.to_thread(self._run_sync, action, frame)


class MacOSActuator(_BaseTakeoverMixin):
    """Full-featured macOS actuator using pure ctypes ApplicationServices (zero pyobjc needed).

    Supports move, click, double-click, right-click, drag, scroll, Unicode typing (incl. Chinese),
    keyboard chords, and physical mouse takeover detection.
    Requires macOS Accessibility permission for the terminal/Python app.
    """

    # macOS virtual keycodes (ANSI US layout)
    _KC: dict[str, int] = {
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
        "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
        "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
        "=": 24, "equal": 24, "equals": 24, "plus": 24,
        "9": 25, "7": 26,
        "-": 27, "minus": 27, "dash": 27, "hyphen": 27,
        "8": 28, "0": 29,
        "]": 30, "bracketright": 30, "rbracket": 30,
        "o": 31, "u": 32,
        "[": 33, "bracketleft": 33, "lbracket": 33,
        "i": 34, "p": 35,
        "enter": 36, "return": 36, "l": 37, "j": 38,
        "'": 39, "quote": 39, "apostrophe": 39,
        "k": 40,
        ";": 41, "semicolon": 41,
        "\\": 42, "backslash": 42,
        ",": 43, "comma": 43,
        "/": 44, "slash": 44,
        "n": 45, "m": 46,
        ".": 47, "period": 47, "dot": 47,
        "tab": 48, "space": 49, "spacebar": 49,
        "`": 50, "backtick": 50, "grave": 50,
        "backspace": 51, "bksp": 51, "delete": 51, "del": 51, "esc": 53, "escape": 53,
        "forwarddelete": 117, "insert": 114, "ins": 114,
        "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
        "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
        "home": 115, "end": 119, "pageup": 116, "pgup": 116, "pagedown": 121, "pgdn": 121, "pgdown": 121,
        "left": 123, "arrowleft": 123, "right": 124, "arrowright": 124,
        "down": 125, "arrowdown": 125, "up": 126, "arrowup": 126,
    }
    _MOD_FLAGS: dict[str, int] = {
        "shift": 0x00020000,
        "ctrl": 0x00040000,
        "control": 0x00040000,
        "alt": 0x00080000,
        "option": 0x00080000,
        "cmd": 0x00100000,
        "command": 0x00100000,
        "meta": 0x00100000,
        "win": 0x00100000,
    }
    _MOD_KCS: dict[str, int] = {
        "cmd": 55,
        "command": 55,
        "meta": 55,
        "win": 55,
        "shift": 56,
        "alt": 58,
        "option": 58,
        "ctrl": 59,
        "control": 59,
    }
    _MAC_APP_ALIASES: dict[str, str | tuple[str, ...]] = {
        "计算器": "Calculator",
        "备忘录": "Notes",
        "日历": "Calendar",
        "访达": "Finder",
        "终端": "Terminal",
        "系统设置": "System Settings",
        "设置": "System Settings",
        "音乐": "Music",
        "微信": "WeChat",
        "企业微信": ("WeCom", "企业微信"),
        "飞书": ("Feishu", "Lark", "飞书"),
        "钉钉": ("DingTalk", "钉钉"),
        "腾讯会议": ("TencentMeeting", "腾讯会议", "VooV Meeting"),
        "qq": "QQ",
        "网易云音乐": ("NeteaseMusic", "网易云音乐"),
        "qq音乐": ("QQMusic", "QQ音乐"),
        "哔哩哔哩": ("bilibili", "哔哩哔哩"),
        "b站": ("bilibili", "哔哩哔哩"),
        "抖音": ("Douyin", "抖音"),
        "小红书": ("Xiaohongshu", "小红书"),
        "豆包": ("Doubao", "豆包"),
        "wps": ("wpsoffice", "WPS Office"),
        "剪映": ("VideoFusion-macOS", "剪映专业版", "剪映"),
        "浏览器": "Safari",
        "safari浏览器": "Safari",
        "excel": "Microsoft Excel",
        "word": "Microsoft Word",
        "powerpoint": "Microsoft PowerPoint",
        "ppt": "Microsoft PowerPoint",
        "chrome": "Google Chrome",
        "chrome浏览器": "Google Chrome",
        "edge": "Microsoft Edge",
        "firefox": "Firefox",
        "火狐": "Firefox",
        "vscode": "Visual Studio Code",
        "cursor": "Cursor",
        "iterm": ("iTerm", "iTerm2"),
    }

    def __init__(self, takeover_px: int = 90) -> None:
        class CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

        self._CGPoint = CGPoint
        asvc = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        asvc.CGEventCreate.argtypes = [ctypes.c_void_p]
        asvc.CGEventCreate.restype = ctypes.c_void_p
        asvc.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        asvc.CGEventGetLocation.restype = CGPoint
        asvc.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
        asvc.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        asvc.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        asvc.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        asvc.CGEventKeyboardSetUnicodeString.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_uint16)]
        asvc.CGEventKeyboardSetUnicodeString.restype = None
        asvc.CGEventCreateScrollWheelEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32]
        asvc.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
        asvc.CGEventCreateScrollWheelEvent2.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32
        ]
        asvc.CGEventCreateScrollWheelEvent2.restype = ctypes.c_void_p
        asvc.CGEventSetLocation.argtypes = [ctypes.c_void_p, CGPoint]
        asvc.CGEventSetLocation.restype = None
        asvc.CGWarpMouseCursorPosition.argtypes = [CGPoint]
        asvc.CGWarpMouseCursorPosition.restype = ctypes.c_int32
        asvc.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        asvc.CGEventSetFlags.restype = None
        asvc.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        asvc.CGEventSetIntegerValueField.restype = None
        asvc.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        asvc.CGEventPost.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None

        self._asvc = asvc
        self._cf = cf
        self._natural_scroll = self._detect_natural_scroll()
        self._init_takeover_state(takeover_px)
        self._hook: _MacTakeoverHook | None = _MacTakeoverHook(self)
        self._hook_active = self._hook.start()
        self._app_index = _LocalAppIndex(_scan_mac_apps)
        atexit.register(self.close)

    def close(self) -> None:
        super().close()
        if self._hook is not None:
            self._hook.stop()
            self._hook = None

    @staticmethod
    def _detect_natural_scroll() -> bool:
        """macOS enables Natural Scrolling by default unless explicitly set to 0/false."""
        try:
            out = subprocess.run(
                ["defaults", "read", "-g", "com.apple.swipescrolldirection"],
                capture_output=True,
                text=True,
                timeout=1.0,
            ).stdout.strip().lower()
            if out in ("0", "false", "no"):
                return False
        except Exception:
            pass
        return True

    def _cursor_pos(self) -> tuple[float, float]:
        ev = self._asvc.CGEventCreate(None)
        if not ev:
            return (0.0, 0.0)
        try:
            pt = self._asvc.CGEventGetLocation(ev)
            return float(pt.x), float(pt.y)
        finally:
            self._cf.CFRelease(ev)

    def user_took_over(self) -> bool:
        if self._takeover or self._takeover_ev.is_set():
            self._takeover = True
            return True
        if self._hook_active:
            return False
        if self._injecting_pointer:
            return False
        if self._last_agent_pos is not None and (time.monotonic() - self._last_move_at) > 0.22:
            cx, cy = self._cursor_pos()
            ax, ay = self._last_agent_pos
            if math.hypot(cx - ax, cy - ay) > self._takeover_px:
                # Ignore stale OS position if cursor never left pre-move coordinates
                if self._pre_move_pos is not None and math.hypot(cx - self._pre_move_pos[0], cy - self._pre_move_pos[1]) <= 15:
                    return False
                self._takeover = True
                self._takeover_ev.set()
                return True
        return False

    def arm_takeover_baseline(self) -> None:
        if self._last_agent_pos is None and not self._injecting_pointer:
            self._last_agent_pos = self._cursor_pos()
            self._pre_move_pos = None
            self._last_move_at = time.monotonic()

    def reset_takeover(self) -> None:
        self._takeover = False
        self._takeover_ev.clear()
        self._takeover_reason_text = ""
        self._last_agent_pos = None
        self._pre_move_pos = None
        self._last_move_at = 0.0
        self._phys_acc_x = 0.0
        self._phys_acc_y = 0.0
        self._phys_acc_ts = 0.0
        self._last_esc_ts = 0.0

    def _post(self, ev: int, tap: int = 0) -> None:
        if not ev:
            raise OSError("CGEvent 创建失败（请确认已授予终端辅助功能权限）")
        try:
            # Do NOT set kCGEventSourceUserData (42) on macOS: non-zero userData on NULL-source
            # synthetic CGEvents causes Safari/WebKit to drop subsequent scroll wheel events!
            self._asvc.CGEventPost(tap, ev)
        finally:
            self._cf.CFRelease(ev)

    def _mouse_event(self, ev_type: int, x: float, y: float, button: int = 0, click_state: int = 0) -> None:
        is_move = ev_type in (5, 6)  # MouseMoved / LeftMouseDragged
        self._injecting_pointer = True
        try:
            if is_move:
                self._pre_move_pos = self._cursor_pos()
            ev = self._asvc.CGEventCreateMouseEvent(None, ev_type, self._CGPoint(x, y), button)
            if click_state:
                # kCGMouseEventClickState = 1
                self._asvc.CGEventSetIntegerValueField(ev, 1, click_state)
            self._post(ev)
            if is_move:
                time.sleep(0.008)
            # Record exact commanded target coordinates so async WindowServer cursor latency
            # never causes a false "mouse takeover" trigger 140ms later.
            self._last_agent_pos = (round(x), round(y))
            self._last_move_at = time.monotonic()
        finally:
            self._injecting_pointer = False

    def _run_sync(self, action: Action, frame: CapturedFrame | None) -> ExecOutcome:
        if self.user_took_over():
            return ExecOutcome(ok=False, note="检测到用户接管鼠标，已停止", takeover=True)
        op, args = action.op, action.args
        try:
            if op == "m":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._mouse_event(5, float(px), float(py))  # kCGEventMouseMoved = 5
            elif op == "c":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._mouse_event(5, float(px), float(py))
                time.sleep(0.005)
                self._mouse_event(1, float(px), float(py), 0, 1)  # LeftMouseDown
                time.sleep(0.008)
                self._mouse_event(2, float(px), float(py), 0, 1)  # LeftMouseUp
            elif op == "dc":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._mouse_event(5, float(px), float(py))
                time.sleep(0.01)
                for cs in (1, 2):
                    self._mouse_event(1, float(px), float(py), 0, cs)
                    time.sleep(0.01)
                    self._mouse_event(2, float(px), float(py), 0, cs)
                    if cs == 1:
                        time.sleep(0.035)
            elif op == "rc":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._mouse_event(5, float(px), float(py))
                self._mouse_event(3, float(px), float(py), 1, 1)  # RightMouseDown
                self._mouse_event(4, float(px), float(py), 1, 1)  # RightMouseUp
            elif op == "d":
                x1, y1 = norm_to_screen(args["x1"], args["y1"], frame)
                x2, y2 = norm_to_screen(args["x2"], args["y2"], frame)
                self._mouse_event(5, float(x1), float(y1))  # MouseMoved
                if self._interruptible_sleep(0.02):
                    return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                self._mouse_event(1, float(x1), float(y1), 0, 1)  # LeftMouseDown
                cur_x, cur_y = float(x1), float(y1)
                try:
                    if self._interruptible_sleep(0.045):
                        return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                    steps = 10
                    for i in range(1, steps + 1):
                        if self.user_took_over():
                            return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                        frac = i / steps
                        cur_x = x1 + (x2 - x1) * frac
                        cur_y = y1 + (y2 - y1) * frac
                        self._mouse_event(6, float(cur_x), float(cur_y), 0)  # LeftMouseDragged (~15ms/step)
                    self._interruptible_sleep(0.035)
                finally:
                    self._mouse_event(2, float(cur_x), float(cur_y), 0, 1)  # Always release LeftMouseUp
            elif op == "s":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                pt = self._CGPoint(float(px), float(py))
                # Never call CGWarpMouseCursorPosition here: macOS suppresses local HID events for 250ms after warp!
                self._mouse_event(5, float(px), float(py))
                if self._interruptible_sleep(0.006):
                    return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                dy = int(args["dy"])
                if dy != 0:
                    # Discrete line-unit mouse wheel (kCGScrollEventUnitLine=1, wheelCount=1, IsContinuous=0):
                    # On macOS with Natural Scrolling ON (default), positive wheel1 scrolls DOWN (dy > 0),
                    # negative wheel1 scrolls UP (dy < 0); invert automatically if Natural Scrolling is OFF.
                    sign = 1 if self._natural_scroll else -1
                    steps = max(2, min(8, abs(dy)))
                    lines_per_unit = 4 if abs(dy) >= 4 else 3
                    total_lines = dy * lines_per_unit * sign
                    per_step = round(total_lines / steps)
                    if per_step == 0:
                        per_step = sign if dy > 0 else -sign
                    for _ in range(steps):
                        if self.user_took_over():
                            return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
                        ev = self._asvc.CGEventCreateScrollWheelEvent2(None, 1, 1, per_step, 0, 0)
                        self._asvc.CGEventSetLocation(ev, pt)
                        self._post(ev, tap=0)
                        if self._interruptible_sleep(0.016):
                            return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
            elif op == "t":
                # Always use reliable clipboard paste on macOS (immune to Chinese IME interception
                # and Excel modal dialog keycode=0 Unicode drop; O(1) ~35ms regardless of length).
                text_val = args["text"]
                if text_val:
                    self._set_clipboard_mac(text_val)
                    if self.user_took_over():
                        return ExecOutcome(ok=False, note="检测到用户接管鼠标，已停止", takeover=True)
                    self._paste_cmd_v()
            elif op == "p":
                self._set_clipboard_mac(args["text"])
                if self.user_took_over():
                    return ExecOutcome(ok=False, note="检测到用户接管鼠标，已停止", takeover=True)
                self._paste_cmd_v()
            elif op == "k":
                parts = [k.strip() for k in args["keys"].split("+") if k.strip()]
                flags = 0
                mod_kcs: list[int] = []
                key_name = ""
                for p in parts:
                    if p in self._MOD_FLAGS:
                        flags |= self._MOD_FLAGS[p]
                        mod_kcs.append(self._MOD_KCS[p])
                    else:
                        key_name = p
                if not key_name or key_name not in self._KC:
                    return ExecOutcome(ok=False, note=f"未知按键: {args['keys']}")
                # Bare `k delete` / `k del` maps to macOS Forward Delete (Fn+Delete, kc=117) so Excel
                # clears an entire multi-cell selection instead of only cell A1; keep kc=51 for
                # `backspace` and modified chords like `cmd+delete` (Finder Move to Trash).
                if key_name in ("delete", "del") and not mod_kcs:
                    kc = self._KC["forwarddelete"]
                else:
                    kc = self._KC[key_name]
                # Press modifier keys explicitly so macOS system hotkeys reliably register
                self._injecting_key = True
                try:
                    for mk in mod_kcs:
                        ev = self._asvc.CGEventCreateKeyboardEvent(None, mk, True)
                        self._asvc.CGEventSetFlags(ev, flags)
                        self._post(ev)
                    for down in (True, False):
                        ev = self._asvc.CGEventCreateKeyboardEvent(None, kc, down)
                        if flags:
                            self._asvc.CGEventSetFlags(ev, flags)
                        self._post(ev)
                        time.sleep(0.008)
                    for mk in reversed(mod_kcs):
                        ev = self._asvc.CGEventCreateKeyboardEvent(None, mk, False)
                        self._post(ev)
                finally:
                    self._last_key_at = time.monotonic()
                    self._injecting_key = False
                if mod_kcs:
                    self._interruptible_sleep(0.015)
            elif op == "o":
                raw_target = args["app"].strip()
                parsed = urlsplit(raw_target)
                if parsed.scheme in ("http", "https") and parsed.netloc:
                    proc = subprocess.run(["open", raw_target], capture_output=True, text=True, timeout=5)
                    if proc.returncode != 0:
                        return ExecOutcome(ok=False, note=f"无法打开 {raw_target}: {proc.stderr.strip()}")
                else:
                    web_url, explicit_web = _lookup_web_fallback(raw_target)
                    if explicit_web and web_url:
                        proc = subprocess.run(["open", web_url], capture_output=True, text=True, timeout=5)
                        if proc.returncode != 0:
                            return ExecOutcome(ok=False, note=f"无法打开 {web_url}: {proc.stderr.strip()}")
                        self._interruptible_sleep(0.02)
                        return ExecOutcome(ok=True, note=f'o "{web_url}" (直开网页)')

                    alias_val = self._MAC_APP_ALIASES.get(
                        raw_target, self._MAC_APP_ALIASES.get(raw_target.lower())
                    )
                    if isinstance(alias_val, tuple):
                        cands = [*alias_val, raw_target]
                    elif isinstance(alias_val, str):
                        cands = [alias_val, raw_target]
                    else:
                        cands = [raw_target]

                    app_path = self._app_index.lookup(cands)
                    if app_path is not None:
                        proc = subprocess.run(["open", app_path], capture_output=True, text=True, timeout=5)
                        if proc.returncode != 0:
                            return ExecOutcome(ok=False, note=f"无法打开 {raw_target}: {proc.stderr.strip()}")
                    elif web_url:
                        proc = subprocess.run(["open", web_url], capture_output=True, text=True, timeout=5)
                        if proc.returncode != 0:
                            return ExecOutcome(ok=False, note=f"无法打开 {web_url}: {proc.stderr.strip()}")
                        self._interruptible_sleep(0.02)
                        return ExecOutcome(ok=True, note=f'o "{web_url}" (未装桌面端，已直开网页)')
                    else:
                        proc = subprocess.run(["open", "-a", cands[0]], capture_output=True, text=True, timeout=5)
                        if proc.returncode != 0:
                            return ExecOutcome(ok=False, note=f"无法打开 {raw_target}: {proc.stderr.strip()}")
                # ChangeGate handles visual settle detection; avoid hardcoded 150ms sleep (plan.md §3.7.3)
                self._interruptible_sleep(0.02)
            elif op == "w":
                if self._interruptible_sleep(args["ms"] / 1000.0):
                    return ExecOutcome(ok=False, note="检测到用户接管，已紧急停止", takeover=True)
            return ExecOutcome(ok=True, note=action.summary())
        except OSError as exc:
            return ExecOutcome(ok=False, note=str(exc))

    def _set_clipboard_mac(self, text: str) -> None:
        """Reliably write UTF-8 text to macOS system pasteboard (immune to LC_ALL/Excel sync races)."""
        # 1. Preferred: in-process native NSPasteboard (clears old RTF/HTML formats synchronously in <0.5ms)
        try:
            from AppKit import NSPasteboard, NSPasteboardTypeString  # type: ignore[import-not-found]

            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            ok = bool(pb.setString_forType_(text, NSPasteboardTypeString))
            if ok:
                time.sleep(0.035)
                return
        except Exception:
            pass

        # 2. Fallback: pbcopy with clean UTF-8 locale (strip conflicting LC_ALL / LC_CTYPE) + pbpaste verify
        import os as _os

        env = {k: v for k, v in _os.environ.items() if k not in ("LC_ALL", "LC_CTYPE", "LANG")}
        env["LANG"] = "en_US.UTF-8"
        env["LC_CTYPE"] = "UTF-8"
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, env=env, timeout=3)
        try:
            chk = subprocess.run(["pbpaste"], capture_output=True, env=env, timeout=2)
            if chk.returncode == 0 and chk.stdout.decode("utf-8", errors="ignore") != text:
                # 3. Last-resort AppleScript fallback if pbcopy did not take effect
                escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\t", "\\t").replace("\n", "\\n")
                subprocess.run(
                    ["osascript", "-e", f'set the clipboard to "{escaped}"'],
                    check=False,
                    timeout=3,
                )
        except Exception:
            pass
        # Allow macOS pboard daemon to propagate changeCount to foreground apps like Microsoft Excel
        time.sleep(0.035)

    def _paste_cmd_v(self) -> None:
        """Send Cmd+V with stable modifier timing so Excel/Office apps reliably register paste."""
        cmd_flag = self._MOD_FLAGS["cmd"]
        cmd_kc = self._MOD_KCS["cmd"]
        v_kc = self._KC["v"]
        self._injecting_key = True
        try:
            ev = self._asvc.CGEventCreateKeyboardEvent(None, cmd_kc, True)
            self._asvc.CGEventSetFlags(ev, cmd_flag)
            self._post(ev)
            time.sleep(0.01)
            for down in (True, False):
                ev = self._asvc.CGEventCreateKeyboardEvent(None, v_kc, down)
                self._asvc.CGEventSetFlags(ev, cmd_flag)
                self._post(ev)
                time.sleep(0.01)
            ev = self._asvc.CGEventCreateKeyboardEvent(None, cmd_kc, False)
            self._post(ev)
        finally:
            self._last_key_at = time.monotonic()
            self._injecting_key = False
        self._interruptible_sleep(0.025)

    def capture_focus(self) -> int | None:
        """Capture real-time frontmost macOS application PID via lsappinfo (~7ms, never stale)."""
        try:
            asn = subprocess.run(
                ["lsappinfo", "front"], capture_output=True, text=True, timeout=1.5
            ).stdout.strip()
            if not asn:
                return None
            out = subprocess.run(
                ["lsappinfo", "info", "-only", "pid", asn], capture_output=True, text=True, timeout=1.5
            ).stdout
            for line in out.splitlines():
                if "pid" in line and "=" in line:
                    rhs = line.split("=", 1)[1].strip().split()[0]
                    if rhs.isdigit():
                        return int(rhs)
        except Exception:
            pass
        return None

    def restore_focus(self, token: int | None) -> bool:
        """Re-activate the captured macOS application PID and wait until it is actually frontmost."""
        if not token:
            return False
        try:
            if self.capture_focus() == token:
                return True
            objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
            ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
            objc.objc_getClass.argtypes = [ctypes.c_char_p]
            objc.objc_getClass.restype = ctypes.c_void_p
            objc.sel_registerName.argtypes = [ctypes.c_char_p]
            objc.sel_registerName.restype = ctypes.c_void_p
            msg_pid = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)(("objc_msgSend", objc))
            msg_act = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
            cls = objc.objc_getClass(b"NSRunningApplication")
            app = msg_pid(cls, objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"), int(token))
            if not app:
                return False
            # NSApplicationActivateIgnoringOtherApps = 1 << 1
            if not bool(msg_act(app, objc.sel_registerName(b"activateWithOptions:"), 1 << 1)):
                return False
            deadline = time.perf_counter() + 0.15
            while time.perf_counter() < deadline:
                if self.capture_focus() == token:
                    time.sleep(0.015)
                    return True
                time.sleep(0.015)
            return True
        except Exception:
            return False

    async def execute(self, action: Action, frame: CapturedFrame | None) -> ExecOutcome:
        return await asyncio.to_thread(self._run_sync, action, frame)


def make_actuator(dry_run: bool = False, *, takeover_px: int = 90) -> Actuator:
    if dry_run:
        return DryRunActuator()
    if sys.platform == "win32":
        return WindowsActuator(takeover_px=takeover_px)
    if sys.platform == "darwin":
        return MacOSActuator(takeover_px=takeover_px)
    return DryRunActuator()
