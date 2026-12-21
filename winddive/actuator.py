"""Lean cross-platform desktop actuator (Windows SendInput / macOS Quartz / DryRun).

- Windows: pure ctypes SendInput with OUR_TAG in dwExtraInfo, Per-Monitor DPI awareness,
  virtual-screen 0..65535 absolute mapping, UIPI detection, and cursor takeover check.
- macOS: Quartz CGEvent fallback for local dev/testing.
- DryRun: logs actions with zero OS side effects.
"""

from __future__ import annotations

import asyncio
import ctypes
import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from .dsl import Action
from .screen import CapturedFrame

OUR_TAG = 0xFA57D17E  # Tag injected events so hooks/detectors distinguish them from user input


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

    def capture_focus(self) -> int | None:
        return None

    def restore_focus(self, token: int | None) -> bool:
        return False


class WindowsActuator:
    """Direct ctypes SendInput actuator with Per-Monitor DPI awareness and takeover detection."""

    _VK: dict[str, int] = {
        **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"},
        **{c: ord(c) for c in "0123456789"},
        "-": 0xBD,
        "=": 0xBB,
        "[": 0xDB,
        "]": 0xDD,
        "\\": 0xDC,
        ";": 0xBA,
        "'": 0xDE,
        ",": 0xBC,
        ".": 0xBE,
        "/": 0xBF,
        "`": 0xC0,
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
    _WIN_APP_ALIASES: dict[str, tuple[str, tuple[str, ...]]] = {
        # alias -> (launch command/target, existing window title keywords to bring to front)
        "计算器": ("calc.exe", ("计算器", "calculator")),
        "calculator": ("calc.exe", ("计算器", "calculator")),
        "记事本": ("notepad.exe", ("记事本", "notepad")),
        "notepad": ("notepad.exe", ("记事本", "notepad")),
        "画图": ("mspaint.exe", ("画图", "paint")),
        "资源管理器": ("explorer.exe", ("文件资源管理器", "file explorer")),
        "explorer": ("explorer.exe", ("文件资源管理器", "file explorer")),
        "excel": ("excel", ("excel",)),
        "microsoft excel": ("excel", ("excel",)),
        "word": ("winword", ("word",)),
        "microsoft word": ("winword", ("word",)),
        "ppt": ("powerpnt", ("powerpoint",)),
        "powerpoint": ("powerpnt", ("powerpoint",)),
        "microsoft powerpoint": ("powerpnt", ("powerpoint",)),
        "chrome": ("chrome", ("google chrome", "chrome")),
        "google chrome": ("chrome", ("google chrome", "chrome")),
        "浏览器": ("msedge", ("edge", "chrome")),
        "edge": ("msedge", ("edge",)),
        "microsoft edge": ("msedge", ("edge",)),
        "微信": ("WeChat", ("微信", "wechat")),
        "wechat": ("WeChat", ("微信", "wechat")),
        "vscode": ("code", ("visual studio code",)),
        "visual studio code": ("code", ("visual studio code",)),
        "终端": ("wt", ("windows powershell", "终端", "terminal", "cmd")),
        "terminal": ("wt", ("windows powershell", "终端", "terminal", "cmd")),
        "设置": ("ms-settings:", ("设置", "settings")),
        "settings": ("ms-settings:", ("设置", "settings")),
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

        self._takeover_px = max(20, int(takeover_px))
        self._last_agent_pos: tuple[int, int] | None = None
        self._pre_move_pos: tuple[int, int] | None = None
        self._last_move_at: float = 0.0
        self._injecting_pointer: bool = False
        self._takeover = False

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

    def _cursor_pos(self) -> tuple[int, int]:
        pt = self._wintypes.POINT()
        self._user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def user_took_over(self) -> bool:
        if self._takeover:
            return True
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
                return True
        return False

    def arm_takeover_baseline(self) -> None:
        if self._last_agent_pos is None and not self._injecting_pointer:
            self._last_agent_pos = self._cursor_pos()
            self._pre_move_pos = None
            self._last_move_at = time.monotonic()

    def reset_takeover(self) -> None:
        self._takeover = False
        self._last_agent_pos = None
        self._pre_move_pos = None
        self._last_move_at = 0.0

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
                time.sleep(0.02)
                self._send([self._mouse(0x0002)])  # LEFTDOWN
                time.sleep(0.045)
                steps = 10
                for i in range(1, steps + 1):
                    frac = i / steps
                    ix = round(x1 + (x2 - x1) * frac)
                    iy = round(y1 + (y2 - y1) * frac)
                    self._move_to(ix, iy)
                time.sleep(0.035)
                self._send([self._mouse(0x0004)])  # LEFTUP
            elif op == "s":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                self._move_to(px, py)
                # Positive dy in DSL = scroll down = negative wheel delta in Windows
                delta = -int(args["dy"]) * 120
                self._send([self._mouse(0x0800, data=delta)])
            elif op == "t":
                # UTF-16LE SendInput handles Chinese, symbols, and non-BMP emoji without WORD overflow
                utf16 = args["text"].encode("utf-16-le")
                for i in range(0, len(utf16), 2):
                    unit = int.from_bytes(utf16[i : i + 2], "little")
                    self._send([self._key(0, unit, 0x0004), self._key(0, unit, 0x0004 | 0x0002)])
                    time.sleep(0.005)
            elif op == "p":
                self._set_clipboard_win(args["text"])
                vks = [self._VK["ctrl"], self._VK["v"]]
                self._send([self._key(vk, 0, 0) for vk in vks] + [self._key(vk, 0, 0x0002) for vk in reversed(vks)])
                time.sleep(0.02)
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
                    entry = self._WIN_APP_ALIASES.get(raw_target.lower())
                    target, keywords = entry if entry else (raw_target, (raw_target.lower(),))
                    if not self._focus_existing_window(keywords):
                        os.startfile(target)  # type: ignore[attr-defined]
                time.sleep(0.15)
            elif op == "w":
                time.sleep(args["ms"] / 1000.0)
            return ExecOutcome(ok=True, note=action.summary())
        except KeyError as exc:
            return ExecOutcome(ok=False, note=f"未知按键: {exc}")
        except OSError as exc:
            return ExecOutcome(ok=False, note=str(exc))

    async def execute(self, action: Action, frame: CapturedFrame | None) -> ExecOutcome:
        return await asyncio.to_thread(self._run_sync, action, frame)


class MacOSActuator:
    """Full-featured macOS actuator using pure ctypes ApplicationServices (zero pyobjc needed).

    Supports move, click, double-click, right-click, drag, scroll, Unicode typing (incl. Chinese),
    keyboard chords, and physical mouse takeover detection.
    Requires macOS Accessibility permission for the terminal/Python app.
    """

    # macOS virtual keycodes (ANSI US layout)
    _KC: dict[str, int] = {
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
        "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
        "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26,
        "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35,
        "enter": 36, "return": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
        ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49, "spacebar": 49, "`": 50,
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
    _MAC_APP_ALIASES: dict[str, str] = {
        "计算器": "Calculator",
        "备忘录": "Notes",
        "日历": "Calendar",
        "访达": "Finder",
        "终端": "Terminal",
        "系统设置": "System Settings",
        "设置": "System Settings",
        "音乐": "Music",
        "微信": "WeChat",
        "浏览器": "Safari",
        "excel": "Microsoft Excel",
        "word": "Microsoft Word",
        "powerpoint": "Microsoft PowerPoint",
        "ppt": "Microsoft PowerPoint",
        "chrome": "Google Chrome",
        "vscode": "Visual Studio Code",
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
        self._takeover_px = max(20, int(takeover_px))
        self._last_agent_pos: tuple[float, float] | None = None
        self._pre_move_pos: tuple[float, float] | None = None
        self._last_move_at: float = 0.0
        self._injecting_pointer: bool = False
        self._takeover = False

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
        if self._takeover:
            return True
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
                return True
        return False

    def arm_takeover_baseline(self) -> None:
        if self._last_agent_pos is None and not self._injecting_pointer:
            self._last_agent_pos = self._cursor_pos()
            self._pre_move_pos = None
            self._last_move_at = time.monotonic()

    def reset_takeover(self) -> None:
        self._takeover = False
        self._last_agent_pos = None
        self._pre_move_pos = None
        self._last_move_at = 0.0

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
                time.sleep(0.02)
                self._mouse_event(1, float(x1), float(y1), 0, 1)  # LeftMouseDown
                time.sleep(0.045)
                steps = 10
                for i in range(1, steps + 1):
                    frac = i / steps
                    ix = x1 + (x2 - x1) * frac
                    iy = y1 + (y2 - y1) * frac
                    self._mouse_event(6, float(ix), float(iy), 0)  # LeftMouseDragged (~15ms/step)
                time.sleep(0.035)
                self._mouse_event(2, float(x2), float(y2), 0, 1)  # LeftMouseUp
            elif op == "s":
                px, py = norm_to_screen(args["x"], args["y"], frame)
                pt = self._CGPoint(float(px), float(py))
                # Never call CGWarpMouseCursorPosition here: macOS suppresses local HID events for 250ms after warp!
                self._mouse_event(5, float(px), float(py))
                time.sleep(0.006)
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
                        ev = self._asvc.CGEventCreateScrollWheelEvent2(None, 1, 1, per_step, 0, 0)
                        self._asvc.CGEventSetLocation(ev, pt)
                        self._post(ev, tap=0)
                        time.sleep(0.016)
            elif op == "t":
                # Unicode UTF-16 injection (supports Chinese & symbols natively)
                utf16 = args["text"].encode("utf-16-le")
                units = [int.from_bytes(utf16[i : i + 2], "little") for i in range(0, len(utf16), 2)]
                for unit in units:
                    buf = (ctypes.c_uint16 * 1)(unit)
                    for down in (True, False):
                        ev = self._asvc.CGEventCreateKeyboardEvent(None, 0, down)
                        # Explicitly clear flags so residual Cmd/Ctrl from a prior shortcut never leaks in
                        self._asvc.CGEventSetFlags(ev, 0)
                        self._asvc.CGEventKeyboardSetUnicodeString(ev, 1, buf)
                        self._post(ev)
                    time.sleep(0.004)
            elif op == "p":
                import os as _os

                env = dict(_os.environ, LANG="zh_CN.UTF-8")
                subprocess.run(["pbcopy"], input=args["text"].encode("utf-8"), check=True, env=env, timeout=3)
                if self.user_took_over():
                    return ExecOutcome(ok=False, note="检测到用户接管鼠标，已停止", takeover=True)
                cmd_flag = self._MOD_FLAGS["cmd"]
                cmd_kc = self._MOD_KCS["cmd"]
                v_kc = self._KC["v"]
                ev = self._asvc.CGEventCreateKeyboardEvent(None, cmd_kc, True)
                self._asvc.CGEventSetFlags(ev, cmd_flag)
                self._post(ev)
                for down in (True, False):
                    ev = self._asvc.CGEventCreateKeyboardEvent(None, v_kc, down)
                    self._asvc.CGEventSetFlags(ev, cmd_flag)
                    self._post(ev)
                    time.sleep(0.006)
                ev = self._asvc.CGEventCreateKeyboardEvent(None, cmd_kc, False)
                self._post(ev)
                time.sleep(0.02)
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
                kc = self._KC[key_name]
                # Press modifier keys explicitly so macOS system hotkeys reliably register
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
                if mod_kcs:
                    time.sleep(0.015)
            elif op == "o":
                raw_target = args["app"].strip()
                parsed = urlsplit(raw_target)
                if parsed.scheme in ("http", "https") and parsed.netloc:
                    proc = subprocess.run(["open", raw_target], capture_output=True, text=True, timeout=5)
                else:
                    app = self._MAC_APP_ALIASES.get(raw_target, self._MAC_APP_ALIASES.get(raw_target.lower(), raw_target))
                    proc = subprocess.run(["open", "-a", app], capture_output=True, text=True, timeout=5)
                if proc.returncode != 0:
                    return ExecOutcome(ok=False, note=f"无法打开 {raw_target}: {proc.stderr.strip()}")
                time.sleep(0.15)
            elif op == "w":
                time.sleep(args["ms"] / 1000.0)
            return ExecOutcome(ok=True, note=action.summary())
        except OSError as exc:
            return ExecOutcome(ok=False, note=str(exc))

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
