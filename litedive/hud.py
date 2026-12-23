"""Dynamic-Island style floating HUD pill (unified PySide6 isolated subprocess) + zero-dep global hotkeys.

- Unified cross-platform PySide6 (Qt 6) opaque rounded pill for macOS and Windows.
- macOS: native QNSPanel with NSWindowStyleMaskNonactivatingPanel + FullScreenAuxiliary + NSScreenSaverWindowLevel
  so it floats over Full-Screen App Spaces, accepts first-click & smooth drag without stealing focus, and hides from screen capture.
- Windows: WS_EX_NOACTIVATE + WS_EX_TOPMOST + WDA_EXCLUDEFROMCAPTURE (0x11) so screen capture never sees the pill.
- Global hotkeys: Ctrl+Shift+M (toggle mute), Ctrl+Shift+X (stop/resume), Ctrl+Shift+Y (confirm), and optional PTT hold.
"""

from __future__ import annotations

import ctypes
import json
import math
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from .prefs import load_prefs, save_prefs
from .usage import format_tok_short, load_quota_state, today_usage_brief

_THEME = {
    "listening": {
        "bg": "#0B1018",
        "border": "#1F4236",
        "accent": "#34D399",
        "glow": "#134E3A",
        "label": "聆听中",
    },
    "thinking": {
        "bg": "#0B101A",
        "border": "#1E3A63",
        "accent": "#60A5FA",
        "glow": "#172E54",
        "label": "思考中",
    },
    "acting": {
        "bg": "#120F0A",
        "border": "#523A14",
        "accent": "#FBBF24",
        "glow": "#452F0C",
        "label": "执行中",
    },
    "writing": {
        "bg": "#0A1219",
        "border": "#155E75",
        "accent": "#22D3EE",
        "glow": "#0E4254",
        "label": "写作中",
    },
    "muted": {
        "bg": "#0E1117",
        "border": "#2A3140",
        "accent": "#94A3B8",
        "glow": "#1E2532",
        "label": "已静音",
    },
    "paused": {
        "bg": "#150D0B",
        "border": "#5C2F1E",
        "accent": "#FB923C",
        "glow": "#432114",
        "label": "人工接手",
    },
    "confirm": {
        "bg": "#171108",
        "border": "#854D0E",
        "accent": "#F59E0B",
        "glow": "#5C3609",
        "label": "待确认",
    },
    "standby": {
        "bg": "#0D101B",
        "border": "#312E81",
        "accent": "#818CF8",
        "glow": "#23215E",
        "label": "按键说话",
    },
    "privacy": {
        "bg": "#110D1B",
        "border": "#4C1D95",
        "accent": "#A78BFA",
        "glow": "#2E1065",
        "label": "隐私保护",
    },
    "sleeping": {
        "bg": "#0C1018",
        "border": "#334155",
        "accent": "#94A3B8",
        "glow": "#1E293B",
        "label": "已休眠",
    },
    "stopped": {
        "bg": "#150B0E",
        "border": "#57212B",
        "accent": "#F87171",
        "glow": "#471720",
        "label": "已急停",
    },
}


class GlobalHotkeys:
    """Zero-dependency global hotkeys: Ctrl+Shift+M (mute), Ctrl+Shift+X (stop/resume), Ctrl+Shift+Y (confirm), and optional PTT hold."""

    def __init__(
        self,
        on_toggle_mute: Callable[[], None],
        on_stop: Callable[[], None],
        on_confirm_approve: Callable[[], None] = lambda: None,
        on_ptt_change: Callable[[bool], None] | None = None,
    ) -> None:
        self._on_toggle_mute = on_toggle_mute
        self._on_stop = on_stop
        self._on_confirm_approve = on_confirm_approve
        self._on_ptt_change = on_ptt_change
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._ptt_thread: threading.Thread | None = None
        self._win_tid: int = 0

    def start(self) -> None:
        if self._thread is not None:
            return
        target = self._run_win if sys.platform == "win32" else self._run_mac if sys.platform == "darwin" else None
        if target is None:
            return
        self._thread = threading.Thread(target=target, name="litedive-hotkeys", daemon=True)
        self._thread.start()
        if sys.platform == "win32" and self._on_ptt_change is not None:
            self._ptt_thread = threading.Thread(target=self._run_win_ptt, name="litedive-ptt", daemon=True)
            self._ptt_thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        if sys.platform == "win32" and self._win_tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._win_tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._ptt_thread is not None:
            self._ptt_thread.join(timeout=1.0)
            self._ptt_thread = None

    def _run_win_ptt(self) -> None:
        """Poll Right Alt (VK_RMENU=0xA5) or Ctrl+Shift+Space hold/release for Push-to-Talk."""
        user32 = ctypes.windll.user32
        prev = False
        while not self._stop_ev.is_set():
            ralt = bool(user32.GetAsyncKeyState(0xA5) & 0x8000)
            ctrl = bool(user32.GetAsyncKeyState(0x11) & 0x8000)
            shift = bool(user32.GetAsyncKeyState(0x10) & 0x8000)
            space = bool(user32.GetAsyncKeyState(0x20) & 0x8000)
            cur = ralt or (ctrl and shift and space)
            if cur != prev and self._on_ptt_change is not None:
                self._on_ptt_change(cur)
                prev = cur
            time.sleep(0.025)

    def _run_win(self) -> None:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._win_tid = int(kernel32.GetCurrentThreadId())
        # MOD_CONTROL (0x2) | MOD_SHIFT (0x4) | MOD_NOREPEAT (0x4000)
        mods = 0x0002 | 0x0004 | 0x4000
        ok_m = bool(user32.RegisterHotKey(None, 1, mods, ord("M")))
        ok_x = bool(user32.RegisterHotKey(None, 2, mods, ord("X")))
        ok_y = bool(user32.RegisterHotKey(None, 3, mods, ord("Y")))
        msg = wintypes.MSG()
        try:
            while not self._stop_ev.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312:  # WM_HOTKEY
                    if msg.wParam == 1:
                        self._on_toggle_mute()
                    elif msg.wParam == 2:
                        self._on_stop()
                    elif msg.wParam == 3:
                        self._on_confirm_approve()
        finally:
            if ok_m:
                user32.UnregisterHotKey(None, 1)
            if ok_x:
                user32.UnregisterHotKey(None, 2)
            if ok_y:
                user32.UnregisterHotKey(None, 3)

    def _run_mac(self) -> None:
        try:
            asvc = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
            asvc.CGEventSourceKeyState.argtypes = [ctypes.c_int32, ctypes.c_uint16]
            asvc.CGEventSourceKeyState.restype = ctypes.c_bool
            asvc.CGEventSourceFlagsState.argtypes = [ctypes.c_int32]
            asvc.CGEventSourceFlagsState.restype = ctypes.c_uint64
        except Exception:
            return

        def down(kc: int) -> bool:
            # Query HIDSystemState (1) first for reliable physical key/modifier detection on macOS,
            # with CombinedSessionState (0) OR'd in for synthetic/remapped events.
            return bool(asvc.CGEventSourceKeyState(1, kc) or asvc.CGEventSourceKeyState(0, kc))

        prev_m = False
        prev_x = False
        prev_y = False
        prev_ptt = False
        while not self._stop_ev.is_set():
            flags = int(asvc.CGEventSourceFlagsState(1)) | int(asvc.CGEventSourceFlagsState(0))
            ctrl = down(59) or down(62) or bool(flags & 0x40000)
            shift = down(56) or down(60) or bool(flags & 0x20000)
            right_opt = down(61) or bool(flags & 0x00000040)  # kVK_RightOption / NX_DEVICERALTKEYMASK
            cur_m = ctrl and shift and down(46)  # M
            cur_x = ctrl and shift and down(7)   # X
            cur_y = ctrl and shift and down(16)  # Y
            if cur_m and not prev_m:
                self._on_toggle_mute()
            if cur_x and not prev_x:
                self._on_stop()
            if cur_y and not prev_y:
                self._on_confirm_approve()
            if self._on_ptt_change is not None:
                # Hold Right Option (keycode 61 / NX_DEVICERALTKEYMASK) or Ctrl+Shift+Space (keycode 49)
                cur_ptt = right_opt or (ctrl and shift and down(49))
                if cur_ptt != prev_ptt:
                    self._on_ptt_change(cur_ptt)
                    prev_ptt = cur_ptt
            prev_m, prev_x, prev_y = cur_m, cur_x, cur_y
            time.sleep(0.025)


class HudController:
    """Spawns the isolated Dynamic-Island HUD subprocess and forwards status/commands."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        on_toggle_mute: Callable[[], None] = lambda: None,
        on_stop: Callable[[], None] = lambda: None,
        on_confirm_approve: Callable[[], None] = lambda: None,
        on_confirm_reject: Callable[[], None] = lambda: None,
        on_toggle_sleep: Callable[[], None] = lambda: None,
        on_setting: Callable[[str, Any], None] = lambda _k, _v: None,
        on_quit: Callable[[], None] = lambda: None,
        on_ptt_change: Callable[[bool], None] | None = None,
    ) -> None:
        self.enabled = enabled
        self._on_toggle_mute = on_toggle_mute
        self._on_stop = on_stop
        self._on_confirm_approve = on_confirm_approve
        self._on_confirm_reject = on_confirm_reject
        self._on_toggle_sleep = on_toggle_sleep
        self._on_setting = on_setting
        self._on_quit = on_quit
        self._proc: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._bounds: tuple[int, int, int, int] | None = None  # (x, y, w, h) in screen coords
        self._level_lock = threading.Lock()
        self._last_level_sent: float = -1.0
        self._last_level_at: float = 0.0
        self._hotkeys = (
            GlobalHotkeys(on_toggle_mute, on_stop, on_confirm_approve, on_ptt_change=on_ptt_change)
            if (enabled or on_ptt_change is not None)
            else None
        )

    def start(self) -> None:
        if self._hotkeys is not None:
            self._hotkeys.start()
        if not self.enabled:
            return
        try:
            cmd = (
                [sys.executable, "--internal-hud"]
                if getattr(sys, "frozen", False)
                else [sys.executable, "-m", "litedive.hud"]
            )
            popen_kw: dict[str, Any] = {}
            if sys.platform == "win32":
                popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                **popen_kw,
            )
            self._reader = threading.Thread(target=self._read_events, name="litedive-hud-io", daemon=True)
            self._reader.start()
        except Exception:
            self._proc = None

    def _read_events(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for raw in proc.stdout:
            try:
                ev = json.loads(raw)
                bounds = ev.get("bounds")
                if isinstance(bounds, list) and len(bounds) == 4:
                    self._bounds = (int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3]))
                    continue
                cmd = ev.get("cmd")
                if cmd == "toggle_mute":
                    self._on_toggle_mute()
                elif cmd == "stop":
                    self._on_stop()
                elif cmd == "confirm_approve":
                    self._on_confirm_approve()
                elif cmd == "confirm_reject":
                    self._on_confirm_reject()
                elif cmd == "toggle_sleep":
                    self._on_toggle_sleep()
                elif cmd == "setting":
                    key = str(ev.get("key") or "")
                    if key:
                        self._on_setting(key, ev.get("value"))
                elif cmd == "quit":
                    self._on_quit()
            except Exception:
                continue

    def prepare_pointer(self, px: int, py: int, *, margin: int = 14, duration_ms: int = 280) -> bool:
        """If AI pointer target (px, py) lands inside the HUD pill, enable temporary click-through."""
        bounds = self._bounds
        if not bounds:
            return False
        bx, by, bw, bh = bounds
        if not (bx - margin <= px <= bx + bw + margin and by - margin <= py <= by + bh + margin):
            return False
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return False
        try:
            proc.stdin.write(json.dumps({"passthrough_ms": int(duration_ms)}) + "\n")
            proc.stdin.flush()
            return True
        except OSError:
            return False

    def update(
        self,
        state: str,
        detail: str = "",
        *,
        muted: bool | None = None,
        paused: bool | None = None,
        confirm_timeout_s: float | None = None,
        halo_xy: tuple[int, int] | None = None,
    ) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        payload: dict[str, object] = {"state": state, "detail": detail[:48]}
        if muted is not None:
            payload["muted"] = bool(muted)
        if paused is not None:
            payload["paused"] = bool(paused)
        if confirm_timeout_s is not None and confirm_timeout_s > 0:
            payload["confirm_timeout_s"] = round(float(confirm_timeout_s), 2)
        if halo_xy is not None:
            payload["halo_xy"] = [int(halo_xy[0]), int(halo_xy[1])]
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            pass

    def update_settings(self, settings: dict[str, Any]) -> None:
        """Sync live runtime settings to the HUD right-click Control Center."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        try:
            proc.stdin.write(json.dumps({"settings": settings}, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            pass

    def flash_ripple(self, px: int, py: int, op: str = "c", label: str = "") -> None:
        """Show a 540ms click-through, capture-invisible visual ripple at (px, py) with action styling."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        try:
            payload = {"ripple": [int(px), int(py), str(op or "c"), str(label or "")]}
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            pass

    def show_subtitle(self, text: str, *, partial: bool = False, duration_ms: int = 1800, meta: str = "") -> None:
        """Flash a 1-line live ASR subtitle pill right below the Dynamic Island (click-through & capture-invisible)."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        clean = " ".join((text or "").split()).strip()
        if not clean:
            return
        try:
            payload = {
                "subtitle": {
                    "text": clean[:72],
                    "partial": bool(partial),
                    "duration_ms": max(600, min(5000, int(duration_ms))),
                    "meta": str(meta or "")[:24],
                }
            }
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            pass

    def flash_key_toast(self, keys: str, label: str = "", kind: str = "key") -> None:
        """Flash a subtle bottom-center translucent keycap/open toast (click-through & capture-invisible)."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        clean_k = (keys or "").strip()
        if not clean_k:
            return
        try:
            payload = {
                "key_toast": {
                    "keys": clean_k[:48],
                    "label": str(label or "").strip()[:24],
                    "kind": str(kind or "key"),
                }
            }
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError:
            pass

    def update_level(self, level: float) -> None:
        """Push real microphone energy level (0.0..1.0) to drive HUD waveform bars (~20Hz throttled)."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        clamped = 0.0 if level < 0.015 else min(1.0, float(level))
        now = time.monotonic()
        with self._level_lock:
            if clamped == 0.0 and self._last_level_sent == 0.0:
                return
            if clamped > 0.0 and (now - self._last_level_at) < 0.045:
                return
            if clamped == 0.0 and (now - self._last_level_at) < 0.045 and self._last_level_sent > 0.0:
                return
            self._last_level_sent = clamped
            self._last_level_at = now
        try:
            proc.stdin.write(f'{{"level":{clamped:.3f}}}\n')
            proc.stdin.flush()
        except OSError:
            pass

    def close(self) -> None:
        if self._hotkeys is not None:
            self._hotkeys.stop()
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _load_objc():
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    return objc


def _set_mac_accessory_policy() -> None:
    """Switch macOS NSApplication to Accessory policy BEFORE showing the HUD so it joins Full-Screen Spaces cleanly."""
    if sys.platform != "darwin":
        return
    try:
        objc = _load_objc()
        msg0 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_set_i = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
        ns_app = msg0(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
        if ns_app:
            msg_set_i(ns_app, objc.sel_registerName(b"setActivationPolicy:"), 1)
    except Exception:
        pass


def _mac_ns_window(widget) -> int:
    """Resolve the native Cocoa NSWindow/QNSPanel pointer from a Qt QWidget."""
    objc = _load_objc()
    msg0 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    ns_view = int(widget.winId())
    if not ns_view:
        return 0
    return int(msg0(ns_view, objc.sel_registerName(b"window")) or 0)


def _apply_os_window_flags(widget, *, level: int = 1000, click_through: bool = False) -> None:
    if sys.platform == "win32":
        try:
            hwnd = int(widget.winId())
            if not hwnd:
                return
            # WDA_EXCLUDEFROMCAPTURE = 0x11: invisible to DXGI/screen capture!
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x00000011)
            # WS_EX_NOACTIVATE (0x08000000) | WS_EX_TOOLWINDOW (0x00000080) | WS_EX_TOPMOST (0x00000008)
            style = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
            style |= 0x08000000 | 0x00000080 | 0x00000008
            if click_through:
                style |= 0x00000020  # WS_EX_TRANSPARENT
            ctypes.windll.user32.SetWindowLongW(hwnd, -20, style)
            # HWND_TOPMOST (-1), SWP_NOMOVE (0x2) | SWP_NOSIZE (0x1) | SWP_NOACTIVATE (0x10)
            ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            objc = _load_objc()
            msg0 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            msg_ul = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            msg_set_i = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
            msg_set_u = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
            msg_set_b = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
            msg_set_p = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            msg_v = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

            ns_app = msg0(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
            if ns_app:
                msg_set_i(ns_app, objc.sel_registerName(b"setActivationPolicy:"), 1)
            win = _mac_ns_window(widget)
            if not win:
                return
            clear_color = msg0(objc.objc_getClass(b"NSColor"), objc.sel_registerName(b"clearColor"))
            # Add NSWindowStyleMaskNonactivatingPanel (1<<7 = 0x80) to Qt's QNSPanel so macOS allows
            # floating above native Full-Screen App Spaces AND first-click / drag without stealing focus!
            sm = msg_ul(win, objc.sel_registerName(b"styleMask"))
            msg_set_u(win, objc.sel_registerName(b"setStyleMask:"), sm | (1 << 7))
            msg_set_b(win, objc.sel_registerName(b"setFloatingPanel:"), True)
            msg_set_b(win, objc.sel_registerName(b"setOpaque:"), False)
            msg_set_p(win, objc.sel_registerName(b"setBackgroundColor:"), clear_color)
            msg_set_b(win, objc.sel_registerName(b"setHasShadow:"), not click_through)
            msg_set_b(win, objc.sel_registerName(b"setHidesOnDeactivate:"), False)
            msg_set_b(win, objc.sel_registerName(b"setCanHide:"), False)
            if click_through:
                msg_set_b(win, objc.sel_registerName(b"setIgnoresMouseEvents:"), True)
            # NSWindowSharingNone = 0: invisible to ScreenCaptureKit so AI never clicks its own HUD!
            msg_set_u(win, objc.sel_registerName(b"setSharingType:"), 0)
            # CanJoinAllSpaces (1<<0) | Stationary (1<<4) | IgnoresCycle (1<<6) | FullScreenAuxiliary (1<<8)
            behavior = (1 << 0) | (1 << 4) | (1 << 6) | (1 << 8)
            msg_set_u(win, objc.sel_registerName(b"setCollectionBehavior:"), behavior)
            # NSScreenSaverWindowLevel = 1000+: stays above normal, maximized, and Full-Screen Space apps
            msg_set_i(win, objc.sel_registerName(b"setLevel:"), int(level))
            msg_v(win, objc.sel_registerName(b"orderFrontRegardless"))
        except Exception:
            pass


def _keep_hud_on_top(widget, *, level: int = 1000) -> None:
    """Lightweight periodic Z-order keep-alive (never steals focus, never flickers)."""
    if sys.platform == "darwin":
        try:
            objc = _load_objc()
            win = _mac_ns_window(widget)
            if not win:
                return
            msg_set_i = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
            msg_set_u = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
            msg_v = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            behavior = (1 << 0) | (1 << 4) | (1 << 6) | (1 << 8)
            msg_set_u(win, objc.sel_registerName(b"setCollectionBehavior:"), behavior)
            msg_set_i(win, objc.sel_registerName(b"setLevel:"), int(level))
            msg_v(win, objc.sel_registerName(b"orderFrontRegardless"))
        except Exception:
            pass
    elif sys.platform == "win32":
        try:
            hwnd = int(widget.winId())
            if hwnd:
                ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass


def _set_os_click_through(widget, enabled: bool) -> None:
    """Temporarily make the HUD pill click-through so AI pointer actions pass straight through to underlying apps."""
    if sys.platform == "darwin":
        try:
            objc = _load_objc()
            win = _mac_ns_window(widget)
            if not win:
                return
            msg_set_b = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
            msg_set_b(win, objc.sel_registerName(b"setIgnoresMouseEvents:"), bool(enabled))
        except Exception:
            pass
    elif sys.platform == "win32":
        try:
            hwnd = int(widget.winId())
            if not hwnd:
                return
            style = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
            if enabled:
                style |= 0x00000020  # WS_EX_TRANSPARENT
            else:
                style &= ~0x00000020
            ctypes.windll.user32.SetWindowLongW(hwnd, -20, style)
        except Exception:
            pass


def _run_hud_process() -> int:
    import queue

    from PySide6.QtCore import QLineF, QPoint, QPointF, QRectF, Qt, QTimer
    from PySide6.QtGui import (
        QBrush,
        QColor,
        QFont,
        QFontMetrics,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPolygonF,
    )
    from PySide6.QtWidgets import (
        QApplication,
        QDialog,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    is_mac = sys.platform == "darwin"
    app = QApplication(sys.argv[:1])
    if is_mac:
        _set_mac_accessory_policy()

    w, h = 398, 46
    pad = 3.0
    cy = h / 2.0
    r_btn = 13.5
    mx, px, qx = 294.0, 330.0, 366.0
    btn_centers = (("mute", mx, cy), ("stop", px, cy), ("quit", qx, cy))
    hit_r2 = 16.5 * 16.5

    inbox: queue.Queue[dict | None] = queue.Queue()

    def stdin_reader() -> None:
        for raw in sys.stdin:
            try:
                inbox.put(json.loads(raw))
            except Exception:
                continue
        inbox.put(None)

    threading.Thread(target=stdin_reader, daemon=True).start()

    def emit(cmd: str, **extra: Any) -> None:
        try:
            payload: dict[str, Any] = {"cmd": cmd}
            payload.update(extra)
            print(json.dumps(payload, ensure_ascii=False), flush=True)
        except Exception:
            pass

    def default_position() -> tuple[int, int]:
        screen = app.primaryScreen()
        geo = screen.geometry() if screen is not None else QRectF(0, 0, 1440, 900).toRect()
        return geo.x() + max(0, (geo.width() - w) // 2), geo.y() + (32 if is_mac else 12)

    def resolve_initial_position() -> tuple[int, int]:
        dx, dy = default_position()
        prefs = load_prefs()
        sx, sy = prefs.get("hud_x"), prefs.get("hud_y")
        if isinstance(sx, (int, float)) and isinstance(sy, (int, float)):
            ix, iy = int(sx), int(sy)
            # Ensure saved position still sits inside at least one connected screen
            for scr in app.screens():
                g = scr.geometry()
                if g.x() - w // 2 <= ix <= g.x() + g.width() - w // 2 and g.y() <= iy <= g.y() + g.height() - h:
                    return ix, iy
        return dx, dy

    class _HaloOverlay(QWidget):
        """Click-through, capture-invisible breathing target ring shown during high-risk confirmation."""

        def __init__(self) -> None:
            super().__init__()
            self._size = 76
            self._phase = 0.0
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
                | Qt.WindowType.WindowTransparentForInput
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setFixedSize(self._size, self._size)

        def show_at(self, tx: int, ty: int) -> None:
            # On Windows DXGI uses physical pixels while Qt uses logical coords; scale by devicePixelRatio
            dpr = 1.0
            if sys.platform == "win32":
                scr = app.primaryScreen()
                if scr is not None:
                    dpr = max(1.0, float(scr.devicePixelRatio()))
            lx = round(tx / dpr) - self._size // 2
            ly = round(ty / dpr) - self._size // 2
            self.move(lx, ly)
            if not self.isVisible():
                self.show()
                _apply_os_window_flags(self, level=1001, click_through=True)
            else:
                _keep_hud_on_top(self, level=1001)
            self.update()

        def tick(self, phase: float) -> None:
            if self.isVisible():
                self._phase = phase
                self.update()

        def paintEvent(self, _ev) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            c = self._size / 2.0
            pulse = 0.5 + 0.5 * math.sin(self._phase * 1.8)
            r_outer = 21.0 + 7.5 * pulse
            r_inner = 13.0 + 2.5 * pulse

            # Soft outer glow ring
            outer_col = QColor("#F59E0B")
            outer_col.setAlpha(int(110 + 95 * (1.0 - pulse)))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(outer_col, 2.2))
            p.drawEllipse(QPointF(c, c), r_outer, r_outer)

            # Inner crisp confirmation ring
            inner_col = QColor("#FBBF24")
            inner_col.setAlpha(225)
            p.setPen(QPen(inner_col, 2.0))
            p.drawEllipse(QPointF(c, c), r_inner, r_inner)

            # Four precision reticle ticks
            tick_col = QColor("#FEF3C7")
            tick_col.setAlpha(230)
            p.setPen(QPen(tick_col, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QLineF(c - 9.0, c, c - 4.0, c))
            p.drawLine(QLineF(c + 4.0, c, c + 9.0, c))
            p.drawLine(QLineF(c, c - 9.0, c, c - 4.0))
            p.drawLine(QLineF(c, c + 4.0, c, c + 9.0))
            p.end()

    class _RippleOverlay(QWidget):
        """60fps click-through, capture-invisible multi-ring ripple + mini action pill shown on AI pointer steps."""

        _OP_STYLE: dict[str, tuple[str, str, str, float]] = {
            # op: (ring_hex, core_hex, default_label, duration_s)
            "c": ("#22D3EE", "#A5F3FC", "点击", 0.95),
            "dc": ("#34D399", "#A7F3D0", "双击", 1.05),
            "rc": ("#A78BFA", "#DDD6FE", "右键", 0.95),
            "d": ("#FBBF24", "#FDE68A", "拖拽", 1.00),
            "s": ("#3B82F6", "#60A5FA", "滚动", 0.92),
            "m": ("#38BDF8", "#BAE6FD", "移动", 0.62),
        }

        def __init__(self) -> None:
            super().__init__()
            self._w = 136
            self._h = 122
            self._cx = self._w / 2.0
            self._cy = 48.0
            self._started_at = 0.0
            self._duration_s = 0.54
            self._op = "c"
            self._label = "点击"
            self._ring_hex = "#22D3EE"
            self._core_hex = "#A5F3FC"
            self._os_inited = False
            font_family = "PingFang SC" if is_mac else "Microsoft YaHei UI"
            self._font = QFont(font_family, 10 if is_mac else 9, QFont.Weight.DemiBold)
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
                | Qt.WindowType.WindowTransparentForInput
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setFixedSize(self._w, self._h)

            self._fps_timer = QTimer(self)
            self._fps_timer.timeout.connect(self.tick)

        def flash(self, tx: int, ty: int, op: str = "c", label: str = "") -> None:
            dpr = 1.0
            if sys.platform == "win32":
                scr = app.primaryScreen()
                if scr is not None:
                    dpr = max(1.0, float(scr.devicePixelRatio()))
            ring_hex, core_hex, default_label, dur_s = self._OP_STYLE.get(
                op, ("#22D3EE", "#A5F3FC", "操作", 0.54)
            )
            self._op = op
            self._ring_hex = ring_hex
            self._core_hex = core_hex
            self._label = (label or default_label).strip()
            self._duration_s = dur_s
            self._started_at = time.monotonic()

            lx = round(tx / dpr - self._cx)
            ly = round(ty / dpr - self._cy)
            self.move(lx, ly)
            if not self.isVisible():
                self.show()
                _apply_os_window_flags(self, level=1001, click_through=True)
                self._os_inited = True
            elif not self._os_inited:
                _apply_os_window_flags(self, level=1001, click_through=True)
                self._os_inited = True
            else:
                _keep_hud_on_top(self, level=1001)
            if not self._fps_timer.isActive():
                self._fps_timer.start(16)
            self.update()

        def tick(self) -> None:
            if not self.isVisible():
                if self._fps_timer.isActive():
                    self._fps_timer.stop()
                return
            if (time.monotonic() - self._started_at) >= self._duration_s:
                self._fps_timer.stop()
                self.hide()
                return
            self.update()

        def paintEvent(self, _ev) -> None:
            elapsed = time.monotonic() - self._started_at
            t = max(0.0, min(1.0, elapsed / max(0.05, self._duration_s)))
            if t >= 1.0:
                return
            ease = 1.0 - (1.0 - t) ** 3
            cx, cy = self._cx, self._cy
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

            # Special motion graphic for Scroll (`s`): slender transparent gliding wave-chevrons
            # matching the exact translucent glow + crisp line aesthetic of click ripples (no heavy box!)
            if self._op == "s":
                scroll_up = "↑" in self._label
                direction = -1.0 if scroll_up else 1.0
                fade = max(0.0, (1.0 - t) ** 1.1)
                if fade > 0.02:
                    # 1. Slender vertical luminous ribbon wash at center (tall & narrow, not a chubby oval)
                    if t < 0.65:
                        gt = t / 0.65
                        glow_col = QColor(self._ring_hex)
                        glow_col.setAlpha(int(58 * (1.0 - gt)))
                        p.setPen(Qt.PenStyle.NoPen)
                        p.setBrush(QBrush(glow_col))
                        p.drawEllipse(QPointF(cx, cy), 8.5 + 2.5 * ease, 24.0 + 13.0 * ease)

                    # 2. 3 slender, sharp glowing chevrons gliding smoothly along scroll direction
                    glide = direction * (-11.0 + 24.0 * ease)
                    for idx in range(3):
                        wave_idx = (2 - idx) if scroll_up else idx
                        spread = (idx - 1) * (12.0 + 3.0 * ease)
                        by = cy + spread + glide * 0.78
                        half_w = 7.2 + 1.2 * ease
                        tip_dy = 7.8 * direction

                        dist = abs((t * 2.3) - (wave_idx * 0.50 + 0.30))
                        pulse = max(0.32, 1.0 - dist * 0.50)
                        alpha = fade * pulse

                        path = QPainterPath()
                        path.moveTo(cx - half_w, by - tip_dy * 0.5)
                        path.lineTo(cx, by + tip_dy * 0.5)
                        path.lineTo(cx + half_w, by - tip_dy * 0.5)

                        # Slim outer glow stroke
                        halo_col = QColor(self._ring_hex)
                        halo_col.setAlpha(int(85 * alpha))
                        p.setBrush(Qt.BrushStyle.NoBrush)
                        p.setPen(
                            QPen(
                                halo_col,
                                3.8,
                                Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap,
                                Qt.PenJoinStyle.RoundJoin,
                            )
                        )
                        p.drawPath(path)

                        # Crisp luminous core stroke
                        core_col = QColor(self._ring_hex)
                        core_col.setAlpha(int(245 * alpha))
                        p.setPen(
                            QPen(
                                core_col,
                                max(1.3, (2.3 if pulse > 0.72 else 1.8) * (1.0 - 0.30 * t)),
                                Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap,
                                Qt.PenJoinStyle.RoundJoin,
                            )
                        )
                        p.drawPath(path)

                    # 3. Same mini action pill below as click/double-click/right-click (steady hold so user reads clearly)
                    if self._label:
                        pill_alpha = 1.0 if t < 0.70 else max(0.0, (1.0 - t) / 0.30)
                        if pill_alpha > 0.02:
                            p.setFont(self._font)
                            fm = p.fontMetrics()
                            tw = fm.horizontalAdvance(self._label)
                            pw = max(48.0, tw + 18.0)
                            ph = 21.0
                            px = cx - pw / 2.0
                            py = cy + 42.0 - 3.0 * ease
                            bg = QColor("#0B1120")
                            bg.setAlpha(int(215 * pill_alpha))
                            bd = QColor(self._ring_hex)
                            bd.setAlpha(int(195 * pill_alpha))
                            p.setBrush(QBrush(bg))
                            p.setPen(QPen(bd, 1.1))
                            p.drawRoundedRect(QRectF(px, py, pw, ph), ph / 2.0, ph / 2.0)
                            txt = QColor("#F8FAFC")
                            txt.setAlpha(int(245 * pill_alpha))
                            p.setPen(QPen(txt))
                            p.drawText(QRectF(px, py, pw, ph), Qt.AlignmentFlag.AlignCenter, self._label)
                p.end()
                return

            # Lightweight soft dot pulse for Move (`m`) without a big expanding ripple
            if self._op == "m":
                fade = max(0.0, 1.0 - t)
                glow_r = 8.0 + 8.0 * ease
                gc = QColor(self._ring_hex)
                gc.setAlpha(int(95 * fade))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(gc))
                p.drawEllipse(QPointF(cx, cy), glow_r, glow_r)
                dc = QColor(self._core_hex)
                dc.setAlpha(int(235 * fade))
                p.setBrush(QBrush(dc))
                p.drawEllipse(QPointF(cx, cy), 4.0, 4.0)
                p.end()
                return

            # 1. Soft radial glow at impact point (fades quickly so underlying UI stays crisp)
            if t < 0.65:
                gt = t / 0.65
                glow_r = 12.0 + 18.0 * ease
                glow_col = QColor(self._ring_hex)
                glow_col.setAlpha(int(72 * (1.0 - gt)))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(glow_col))
                p.drawEllipse(QPointF(cx, cy), glow_r, glow_r)

            # 2. Primary expanding water-ripple ring
            r1 = 6.0 + 34.0 * ease
            c1 = QColor(self._ring_hex)
            c1.setAlpha(int(235 * (1.0 - t) ** 1.15))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(c1, max(1.2, 3.0 * (1.0 - 0.55 * t))))
            p.drawEllipse(QPointF(cx, cy), r1, r1)

            # 3. Secondary trailing ring — unified saturated primary hue across all click ops so inner ring
            # stays equally crisp on both white and dark UI (dc uses a slightly larger delayed second wave)
            delay = 0.22 if self._op == "dc" else 0.14
            if t > delay:
                t2 = min(1.0, (t - delay) / (1.0 - delay))
                e2 = 1.0 - (1.0 - t2) ** 3
                r2 = 5.0 + (32.0 if self._op == "dc" else 24.0) * e2
                c2 = QColor(self._ring_hex)
                c2.setAlpha(int((220 if self._op == "dc" else 195) * (1.0 - t2)))
                p.setPen(QPen(c2, max(1.2, (2.5 if self._op == "dc" else 2.2) * (1.0 - 0.5 * t2))))
                p.drawEllipse(QPointF(cx, cy), r2, r2)

            # 4. Crisp luminous center pulse dot (same primary hue for consistent contrast on light backgrounds)
            if t < 0.58:
                dt = t / 0.58
                dot_col = QColor(self._ring_hex)
                dot_col.setAlpha(int(235 * (1.0 - dt)))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(dot_col))
                dot_r = 4.2 * (1.0 - 0.45 * dt)
                p.drawEllipse(QPointF(cx, cy), dot_r, dot_r)

            # 5. Floating mini action pill below the ripple so user instantly sees what step ran
            if self._label:
                pill_alpha = 1.0 if t < 0.70 else max(0.0, (1.0 - t) / 0.30)
                if pill_alpha > 0.02:
                    p.setFont(self._font)
                    fm = p.fontMetrics()
                    tw = fm.horizontalAdvance(self._label)
                    pw = max(44.0, tw + 18.0)
                    ph = 21.0
                    px = cx - pw / 2.0
                    py = cy + 40.0 - 4.0 * ease
                    bg = QColor("#0B1120")
                    bg.setAlpha(int(215 * pill_alpha))
                    bd = QColor(self._ring_hex)
                    bd.setAlpha(int(195 * pill_alpha))
                    p.setBrush(QBrush(bg))
                    p.setPen(QPen(bd, 1.1))
                    p.drawRoundedRect(QRectF(px, py, pw, ph), ph / 2.0, ph / 2.0)

                    txt = QColor("#F8FAFC")
                    txt.setAlpha(int(245 * pill_alpha))
                    p.setPen(QPen(txt))
                    p.drawText(QRectF(px, py, pw, ph), Qt.AlignmentFlag.AlignCenter, self._label)

            p.end()

    class _LogoBadge(QWidget):
        """Pure-vector LiteDive B1 rounded app icon rendered natively via QPainter (Retina-sharp, zero file deps)."""

        def __init__(self, size: int = 20) -> None:
            super().__init__()
            self.setFixedSize(size, size)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        def paintEvent(self, _ev) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.scale(self.width() / 256.0, self.height() / 256.0)

            bg_grad = QLinearGradient(20.0, 12.0, 236.0, 244.0)
            bg_grad.setColorAt(0.0, QColor("#152038"))
            bg_grad.setColorAt(0.55, QColor("#0C1324"))
            bg_grad.setColorAt(1.0, QColor("#080D1A"))

            rim_grad = QLinearGradient(16.0, 12.0, 240.0, 244.0)
            c_r0 = QColor("#94A3B8")
            c_r0.setAlphaF(0.42)
            c_r1 = QColor("#38BDF8")
            c_r1.setAlphaF(0.24)
            c_r2 = QColor("#34D399")
            c_r2.setAlphaF(0.32)
            rim_grad.setColorAt(0.0, c_r0)
            rim_grad.setColorAt(0.5, c_r1)
            rim_grad.setColorAt(1.0, c_r2)

            p.setBrush(QBrush(bg_grad))
            p.setPen(QPen(QBrush(rim_grad), 6.0))
            p.drawRoundedRect(QRectF(8.0, 8.0, 240.0, 240.0), 56.0, 56.0)

            mark_grad = QLinearGradient(56.0, 62.0, 206.0, 194.0)
            mark_grad.setColorAt(0.0, QColor("#38BDF8"))
            mark_grad.setColorAt(0.52, QColor("#2DD4BF"))
            mark_grad.setColorAt(1.0, QColor("#34D399"))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(mark_grad))

            l_path = QPainterPath()
            l_path.moveTo(80.0, 62.0)
            l_path.lineTo(106.0, 62.0)
            l_path.lineTo(84.0, 168.0)
            l_path.lineTo(122.0, 168.0)
            l_path.lineTo(116.6, 194.0)
            l_path.lineTo(52.6, 194.0)
            l_path.closeSubpath()
            p.drawPath(l_path)

            d_path = QPainterPath()
            d_path.moveTo(120.0, 62.0)
            d_path.lineTo(140.0, 62.0)
            d_path.arcTo(QRectF(74.0, 62.0, 132.0, 132.0), 90.0, -180.0)
            d_path.lineTo(130.6, 194.0)
            d_path.lineTo(136.0, 168.0)
            d_path.lineTo(140.0, 168.0)
            d_path.arcTo(QRectF(100.0, 88.0, 80.0, 80.0), -90.0, 180.0)
            d_path.lineTo(114.6, 88.0)
            d_path.closeSubpath()
            p.drawPath(d_path)

            p.drawEllipse(QPointF(134.0, 128.0), 15.5, 15.5)
            p.end()

    class _ControlPanel(QWidget):
        """Sleek dark right-click Control Center floating above Full-Screen Spaces without stealing focus."""

        def __init__(self, on_reset_pos: Callable[[], None]) -> None:
            super().__init__()
            self._on_reset_pos = on_reset_pos
            self._settings: dict[str, Any] = {
                "ptt": False,
                "tts": "local",
                "noise_profile": "standard",
                "privacy_shield": True,
                "privacy_keywords": [],
                "mouse_takeover": True,
                "confirm_enabled": True,
                "monitor_count": 1,
                "monitor_mode": "auto",  # "auto" | "1" | "2" ...
                "sleeping": False,
                "quota": {},
            }
            self._panel_w = 372
            font_family = "PingFang SC" if is_mac else "Microsoft YaHei UI"
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setFixedWidth(self._panel_w)

            self.setStyleSheet(
                f"""
                QFrame#RootCard {{
                    background-color: #0C121D;
                    border: 1px solid #243347;
                    border-radius: 14px;
                    font-family: "{font_family}";
                }}
                QLabel {{
                    color: #E2E8F0;
                    background: transparent;
                    font-family: "{font_family}";
                }}
                QLabel#Section {{
                    color: #64748B;
                    font-size: 10px;
                    font-weight: bold;
                }}
                QLabel#CostBadge {{
                    background-color: #132132;
                    color: #6EE7B7;
                    border: 1px solid #1E3A5F;
                    border-radius: 8px;
                    padding: 2px 7px;
                    font-size: 10px;
                }}
                QLabel#CostBadge[quota="warn"] {{
                    background-color: #2B2110;
                    color: #FBBF24;
                    border-color: #78350F;
                }}
                QLabel#CostBadge[quota="exhausted"] {{
                    background-color: #2D1219;
                    color: #FCA5A5;
                    border-color: #7F1D2D;
                }}
                QPushButton {{
                    background-color: #162030;
                    color: #CBD5E1;
                    border: 1px solid #263549;
                    border-radius: 7px;
                    padding: 4px 9px;
                    font-size: 11px;
                    font-family: "{font_family}";
                }}
                QPushButton:hover {{
                    background-color: #213047;
                    color: #F8FAFC;
                }}
                QPushButton[active="true"] {{
                    background-color: #0E4433;
                    border-color: #34D399;
                    color: #A7F3D0;
                    font-weight: bold;
                }}
                QPushButton#ToggleBtn {{
                    min-width: 52px;
                    padding: 3px 8px;
                    border-radius: 10px;
                }}
                QPushButton#CloseMini {{
                    background: transparent;
                    border: none;
                    color: #94A3B8;
                    font-size: 13px;
                    padding: 0px 4px;
                }}
                QPushButton#CloseMini:hover {{
                    color: #F8FAFC;
                }}
                QPushButton#DangerBtn {{
                    background-color: #2A1419;
                    border-color: #5C212E;
                    color: #FCA5A5;
                }}
                QPushButton#DangerBtn:hover {{
                    background-color: #4C1D24;
                    color: #FFFFFF;
                }}
                QFrame#Sep {{
                    background-color: #1B2738;
                    max-height: 1px;
                }}
                """
            )

            outer = QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            card = QFrame()
            card.setObjectName("RootCard")
            outer.addWidget(card)

            lay = QVBoxLayout(card)
            lay.setContentsMargins(14, 12, 14, 12)
            lay.setSpacing(8)

            # Header
            hdr = QHBoxLayout()
            hdr.setSpacing(6)
            logo_badge = _LogoBadge(20)
            title = QLabel("LiteDive 控制台")
            title.setStyleSheet("font-size: 12px; font-weight: bold; color: #F8FAFC;")
            self._cost_lbl = QLabel("今日 0 / -- tokens")
            self._cost_lbl.setObjectName("CostBadge")
            close_x = QPushButton("×")
            close_x.setObjectName("CloseMini")
            close_x.setCursor(Qt.CursorShape.PointingHandCursor)
            close_x.clicked.connect(self.hide)
            hdr.addWidget(logo_badge)
            hdr.addWidget(title)
            hdr.addStretch(1)
            hdr.addWidget(self._cost_lbl)
            hdr.addWidget(close_x)
            lay.addLayout(hdr)

            def _add_sep() -> None:
                s = QFrame()
                s.setObjectName("Sep")
                lay.addWidget(s)

            def _make_toggle_row(label: str, key: str) -> QPushButton:
                row = QHBoxLayout()
                lbl = QLabel(label)
                lbl.setStyleSheet("font-size: 11px; color: #CBD5E1;")
                btn = QPushButton("开")
                btn.setObjectName("ToggleBtn")
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _c=False, k=key: self._toggle_bool(k))
                row.addWidget(lbl)
                row.addStretch(1)
                row.addWidget(btn)
                lay.addLayout(row)
                return btn

            _add_sep()
            sec1 = QLabel("语音与播报")
            sec1.setObjectName("Section")
            lay.addWidget(sec1)

            self._toggle_btns: dict[str, QPushButton] = {}
            self._toggle_btns["ptt"] = _make_toggle_row("按键说话 (按住右Option/右Alt)", "ptt")

            # 2-way local OS TTS toggle (开启 / 关闭)
            tts_row = QHBoxLayout()
            tts_lbl = QLabel("语音播报")
            tts_lbl.setStyleSheet("font-size: 11px; color: #CBD5E1;")
            tts_row.addWidget(tts_lbl)
            tts_row.addStretch(1)
            self._tts_btns: dict[str, QPushButton] = {}
            for val, txt in (("local", "开启"), ("off", "关闭")):
                b = QPushButton(txt)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.clicked.connect(lambda _c=False, v=val: self._set_choice("tts", v))
                tts_row.addWidget(b)
                self._tts_btns[val] = b
            lay.addLayout(tts_row)

            # 4-way Noise Gate sensitivity selector (reduces cloud `ignore` token cost!)
            ng_row = QHBoxLayout()
            ng_lbl = QLabel("降噪防误触")
            ng_lbl.setStyleSheet("font-size: 11px; color: #CBD5E1;")
            ng_row.addWidget(ng_lbl)
            ng_row.addStretch(1)
            self._ng_btns: dict[str, QPushButton] = {}
            for val, txt in (("off", "关"), ("quiet", "安静"), ("standard", "标准"), ("office", "办公")):
                b = QPushButton(txt)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.clicked.connect(lambda _c=False, v=val: self._set_choice("noise_profile", v))
                ng_row.addWidget(b)
                self._ng_btns[val] = b
            lay.addLayout(ng_row)

            _add_sep()
            sec2 = QLabel("安全与隐私护盾")
            sec2.setObjectName("Section")
            lay.addWidget(sec2)

            self._toggle_btns["privacy_shield"] = _make_toggle_row("隐私护盾 (密码/无痕/网银自动避让)", "privacy_shield")

            # Custom privacy keywords editor row
            kw_row = QHBoxLayout()
            kw_row.setSpacing(6)
            kw_lbl = QLabel("自定义避让词")
            kw_lbl.setStyleSheet("font-size: 11px; color: #94A3B8;")
            self._kw_preview = QLabel("未设置")
            self._kw_preview.setStyleSheet("font-size: 10px; color: #A78BFA;")
            kw_edit_btn = QPushButton("编辑")
            kw_edit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            kw_edit_btn.clicked.connect(self._on_edit_privacy_keywords)
            kw_row.addWidget(kw_lbl)
            kw_row.addWidget(self._kw_preview, 1)
            kw_row.addWidget(kw_edit_btn)
            lay.addLayout(kw_row)

            self._toggle_btns["mouse_takeover"] = _make_toggle_row("抢鼠标自动让权", "mouse_takeover")
            self._toggle_btns["confirm_enabled"] = _make_toggle_row("高危操作物理确认闸门", "confirm_enabled")

            # Monitor selector row (dynamically populated)
            self._mon_sep = QFrame()
            self._mon_sep.setObjectName("Sep")
            lay.addWidget(self._mon_sep)
            self._mon_wrap = QWidget()
            self._mon_row = QHBoxLayout(self._mon_wrap)
            self._mon_row.setContentsMargins(0, 0, 0, 0)
            self._mon_row.setSpacing(6)
            lay.addWidget(self._mon_wrap)
            self._mon_btns: dict[str, QPushButton] = {}

            _add_sep()
            # Footer quick actions
            act_row = QHBoxLayout()
            act_row.setSpacing(6)
            self._sleep_btn = QPushButton("立即休眠")
            self._sleep_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._sleep_btn.clicked.connect(self._on_sleep_click)

            doc_btn = QPushButton("环境体检")
            doc_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            doc_btn.clicked.connect(self._on_doctor_click)

            rst_btn = QPushButton("复位")
            rst_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            rst_btn.clicked.connect(self._on_reset_click)

            quit_btn = QPushButton("退出")
            quit_btn.setObjectName("DangerBtn")
            quit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            quit_btn.clicked.connect(self._on_quit_click)

            act_row.addWidget(self._sleep_btn)
            act_row.addWidget(doc_btn)
            act_row.addWidget(rst_btn)
            act_row.addWidget(quit_btn)
            lay.addLayout(act_row)

            self._refresh_ui()

        def sync_settings(self, updates: dict[str, Any]) -> None:
            self._settings.update(updates)
            if "quota" in updates:
                self.refresh_cost()
            self._refresh_ui()

        def _toggle_bool(self, key: str) -> None:
            new_val = not bool(self._settings.get(key))
            self._settings[key] = new_val
            self._refresh_ui()
            emit("setting", key=key, value=new_val)

        def _set_choice(self, key: str, val: str) -> None:
            self._settings[key] = val
            self._refresh_ui()
            emit("setting", key=key, value=val)

        def _on_edit_privacy_keywords(self) -> None:
            self.hide()
            font_family = "PingFang SC" if is_mac else "Microsoft YaHei UI"
            dlg = QDialog()
            dlg.setWindowTitle("自定义隐私避让词")
            dlg.setWindowFlags(dlg.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
            dlg.setFixedWidth(400)
            dlg.setStyleSheet(
                f"""
                QDialog {{ background-color: #0B1018; color: #F8FAFC; font-family: "{font_family}"; }}
                QLabel {{ color: #CBD5E1; font-size: 12px; }}
                QLineEdit {{
                    background-color: #0F172A; color: #F8FAFC;
                    border: 1px solid #334155; border-radius: 7px; padding: 7px 10px; font-size: 12px;
                }}
                QLineEdit:focus {{ border-color: #A78BFA; }}
                QPushButton {{
                    background-color: #1E293B; color: #E2E8F0; border: 1px solid #334155;
                    border-radius: 7px; padding: 6px 14px; font-size: 12px;
                }}
                QPushButton:hover {{ background-color: #334155; }}
                QPushButton#SaveBtn {{
                    background-color: #6D28D9; border-color: #8B5CF6; color: #FFFFFF; font-weight: bold;
                }}
                QPushButton#SaveBtn:hover {{ background-color: #7C3AED; }}
                """
            )
            dl = QVBoxLayout(dlg)
            dl.setContentsMargins(16, 14, 16, 14)
            dl.setSpacing(10)
            tip = QLabel("输入需要自动暂停截屏的应用名或窗口标题关键词（用逗号分隔）：")
            tip.setWordWrap(True)
            inp = QLineEdit()
            inp.setPlaceholderText("例如：招商银行, 公司内网, 工资条")
            cur_kws = self._settings.get("privacy_keywords") or []
            if isinstance(cur_kws, list) and cur_kws:
                inp.setText(", ".join(str(k) for k in cur_kws))
            row = QHBoxLayout()
            clear_btn = QPushButton("清空")
            cancel_btn = QPushButton("取消")
            save_btn = QPushButton("保存并生效")
            save_btn.setObjectName("SaveBtn")
            row.addWidget(clear_btn)
            row.addStretch(1)
            row.addWidget(cancel_btn)
            row.addWidget(save_btn)
            dl.addWidget(tip)
            dl.addWidget(inp)
            dl.addLayout(row)

            clear_btn.clicked.connect(lambda: inp.setText(""))
            cancel_btn.clicked.connect(dlg.reject)
            save_btn.clicked.connect(dlg.accept)
            inp.returnPressed.connect(dlg.accept)

            if dlg.exec() == QDialog.DialogCode.Accepted:
                raw = inp.text().strip()
                import re as _re

                kws = [k.strip() for k in _re.split(r"[,，;；]+", raw) if k.strip()]
                self._settings["privacy_keywords"] = kws
                self._refresh_ui()
                emit("setting", key="privacy_keywords", value=kws)

        def _on_sleep_click(self) -> None:
            emit("toggle_sleep")
            self.hide()

        def _on_doctor_click(self) -> None:
            try:
                cmd = (
                    [sys.executable, "--internal-doctor"]
                    if getattr(sys, "frozen", False)
                    else [sys.executable, "-m", "litedive.doctor"]
                )
                popen_kw: dict[str, Any] = {}
                if sys.platform == "win32":
                    popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **popen_kw,
                )
            except Exception:
                pass
            self.hide()

        def _on_reset_click(self) -> None:
            self._on_reset_pos()
            self.hide()

        def _on_quit_click(self) -> None:
            self.hide()
            emit("quit")

        def refresh_cost(self) -> None:
            q = self._settings.get("quota")
            if not isinstance(q, dict) or not q:
                q = load_quota_state() or {}
            local_today = today_usage_brief()
            srv_today = int(q.get("today_used") or 0) if isinstance(q, dict) else 0
            toks = max(local_today, srv_today)
            today_s = format_tok_short(toks)

            q_state = "ok"
            if isinstance(q, dict) and q:
                if q.get("unlimited"):
                    rem_s = "无限"
                else:
                    lim = int(q.get("limit") or 0)
                    rem = max(0, int(q.get("remaining") or 0))
                    rem_s = f"剩余 {format_tok_short(rem)}"
                    if lim > 0 and rem == 0:
                        q_state = "exhausted"
                    elif lim > 0 and (rem / float(lim)) <= 0.10:
                        q_state = "warn"
                self._cost_lbl.setText(f"今日 {today_s} / {rem_s} tokens")
            else:
                self._cost_lbl.setText(f"今日 {today_s} / -- tokens")
            self._cost_lbl.setProperty("quota", q_state)
            self._cost_lbl.style().unpolish(self._cost_lbl)
            self._cost_lbl.style().polish(self._cost_lbl)

        def _refresh_ui(self) -> None:
            for key, btn in self._toggle_btns.items():
                on = bool(self._settings.get(key))
                btn.setText("已开启" if on else "已关闭")
                btn.setProperty("active", "true" if on else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)

            raw_tts = str(self._settings.get("tts") or "local").strip().lower()
            cur_tts = "off" if raw_tts == "off" else "local"
            for val, btn in self._tts_btns.items():
                btn.setProperty("active", "true" if cur_tts == val else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)

            cur_ng = str(self._settings.get("noise_profile") or "standard")
            for val, btn in self._ng_btns.items():
                btn.setProperty("active", "true" if cur_ng == val else "false")
                btn.style().unpolish(btn)
                btn.style().polish(btn)

            kws = self._settings.get("privacy_keywords") or []
            if isinstance(kws, list) and kws:
                preview = ", ".join(str(k) for k in kws)
                if len(preview) > 14:
                    preview = preview[:13] + "…"
                self._kw_preview.setText(preview)
            else:
                self._kw_preview.setText("未设置")

            mon_cnt = max(1, int(self._settings.get("monitor_count") or 1))
            show_mon = mon_cnt > 1
            self._mon_sep.setVisible(show_mon)
            self._mon_wrap.setVisible(show_mon)
            if show_mon:
                while self._mon_row.count():
                    it = self._mon_row.takeAt(0)
                    if it.widget() is not None:
                        it.widget().deleteLater()
                self._mon_btns.clear()
                mlbl = QLabel("屏幕")
                mlbl.setStyleSheet("font-size: 11px; color: #CBD5E1;")
                self._mon_row.addWidget(mlbl)
                self._mon_row.addStretch(1)
                cur_m = str(self._settings.get("monitor_mode") or "auto")
                choices = [("auto", "自动跟随")] + [(str(i), f"{i}号屏") for i in range(1, min(mon_cnt, 4) + 1)]
                for val, txt in choices:
                    b = QPushButton(txt)
                    b.setCursor(Qt.CursorShape.PointingHandCursor)
                    b.setProperty("active", "true" if cur_m == val else "false")
                    b.clicked.connect(lambda _c=False, v=val: self._set_choice("monitor_mode", v))
                    self._mon_row.addWidget(b)
                    self._mon_btns[val] = b

            is_sleep = bool(self._settings.get("sleeping"))
            self._sleep_btn.setText("唤醒连接" if is_sleep else "立即休眠")
            self._sleep_btn.setProperty("active", "true" if is_sleep else "false")
            self._sleep_btn.style().unpolish(self._sleep_btn)
            self._sleep_btn.style().polish(self._sleep_btn)
            self.adjustSize()

        def toggle_near(self, anchor_pill: QWidget) -> None:
            if self.isVisible():
                self.hide()
                return
            self.refresh_cost()
            self._refresh_ui()
            self.adjustSize()
            ph = self.sizeHint().height()
            pw = self._panel_w
            scr = app.screenAt(anchor_pill.geometry().center()) or app.primaryScreen()
            sg = scr.geometry() if scr is not None else QRectF(0, 0, 1440, 900).toRect()
            tx = anchor_pill.x() + (anchor_pill.width() - pw) // 2
            tx = max(sg.x() + 8, min(sg.x() + sg.width() - pw - 8, tx))
            below_y = anchor_pill.y() + anchor_pill.height() + 8
            if below_y + ph <= sg.y() + sg.height() - 8:
                ty = below_y
            else:
                ty = max(sg.y() + 8, anchor_pill.y() - ph - 8)
            self.move(tx, ty)
            self.show()
            _apply_os_window_flags(self, level=1001, click_through=False)

    class _KeyToastOverlay(QWidget):
        """Calm action pill anchored directly below the Dynamic Island (click-through, capture-invisible)."""

        _MAC_SYMBOLS: dict[str, str] = {
            "cmd": "⌘",
            "command": "⌘",
            "meta": "⌘",
            "win": "⌘",
            "shift": "⇧",
            "alt": "⌥",
            "option": "⌥",
            "ctrl": "⌃",
            "control": "⌃",
            "enter": "↵",
            "return": "↵",
            "backspace": "⌫",
            "bksp": "⌫",
            "delete": "⌫",
            "del": "⌫",
            "forwarddelete": "⌦",
            "esc": "Esc",
            "escape": "Esc",
            "tab": "⇥",
            "space": "Space",
            "spacebar": "Space",
            "up": "↑",
            "arrowup": "↑",
            "down": "↓",
            "arrowdown": "↓",
            "left": "←",
            "arrowleft": "←",
            "right": "→",
            "arrowright": "→",
            "pageup": "PgUp",
            "pgup": "PgUp",
            "pagedown": "PgDn",
            "pgdn": "PgDn",
            "home": "Home",
            "end": "End",
        }
        _WIN_SYMBOLS: dict[str, str] = {
            "ctrl": "Ctrl",
            "control": "Ctrl",
            "shift": "Shift",
            "alt": "Alt",
            "option": "Alt",
            "win": "Win",
            "cmd": "Win",
            "command": "Win",
            "meta": "Win",
            "enter": "Enter",
            "return": "Enter",
            "backspace": "Backspace",
            "bksp": "Backspace",
            "delete": "Del",
            "del": "Del",
            "esc": "Esc",
            "escape": "Esc",
            "tab": "Tab",
            "space": "Space",
            "spacebar": "Space",
            "up": "↑",
            "arrowup": "↑",
            "down": "↓",
            "arrowdown": "↓",
            "left": "←",
            "arrowleft": "←",
            "right": "→",
            "arrowright": "→",
        }
        _HINTS: dict[str, str] = {
            "cmd+s": "保存",
            "ctrl+s": "保存",
            "cmd+z": "撤销",
            "ctrl+z": "撤销",
            "cmd+shift+z": "重做",
            "ctrl+y": "重做",
            "cmd+w": "关闭",
            "ctrl+w": "关闭",
            "cmd+q": "退出应用",
            "alt+f4": "退出应用",
            "cmd+n": "新建",
            "ctrl+n": "新建",
            "cmd+t": "新标签",
            "ctrl+t": "新标签",
            "cmd+l": "地址栏",
            "ctrl+l": "地址栏",
            "cmd+a": "全选",
            "ctrl+a": "全选",
            "cmd+c": "复制",
            "ctrl+c": "复制",
            "cmd+v": "粘贴",
            "ctrl+v": "粘贴",
            "cmd+x": "剪切",
            "ctrl+x": "剪切",
            "cmd+f": "查找",
            "ctrl+f": "查找",
            "cmd+r": "刷新",
            "ctrl+r": "刷新",
            "cmd+tab": "切换应用",
            "alt+tab": "切换应用",
            "cmd+space": "聚焦搜索",
            "cmd+shift+g": "前往路径",
            "cmd+backspace": "移到废纸篓",
            "cmd+delete": "移到废纸篓",
            "cmd+left": "后退",
            "alt+left": "后退",
            "cmd+right": "前进",
            "alt+right": "前进",
            "cmd+ctrl+f": "全屏",
            "f11": "全屏",
            "esc": "取消",
            "enter": "确认",
            "delete": "清除",
        }

        def __init__(self) -> None:
            super().__init__()
            self._tokens: list[str] = []
            self._label = ""
            self._kind = "key"
            self._started_at = 0.0
            self._duration_s = 2.2
            self._os_inited = False
            self._anchor: QWidget | None = None
            self._target_w = 140
            self._target_h = 32
            font_family = "PingFang SC" if is_mac else "Microsoft YaHei UI"
            self._font_key = QFont(font_family, 10 if is_mac else 9, QFont.Weight.DemiBold)
            self._font_lbl = QFont(font_family, 10 if is_mac else 9, QFont.Weight.Normal)
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
                | Qt.WindowType.WindowTransparentForInput
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setFixedSize(self._target_w, self._target_h)

            self._fps_timer = QTimer(self)
            self._fps_timer.timeout.connect(self.tick)

        def reposition(self, anchor_pill: QWidget | None = None) -> None:
            if anchor_pill is not None:
                self._anchor = anchor_pill
            pill_ref = self._anchor
            if pill_ref is None:
                return
            pg = pill_ref.geometry()
            scr = app.screenAt(pg.center()) or app.primaryScreen()
            sg = scr.geometry() if scr is not None else QRectF(0, 0, 1440, 900).toRect()
            sw, sh = self._target_w, self._target_h
            tx = round(pg.x() + (pg.width() - sw) / 2.0)
            tx = max(sg.x() + 10, min(sg.x() + sg.width() - sw - 10, tx))
            below_y = pg.y() + pg.height() + 5
            if below_y + sh <= sg.y() + sg.height() - 10:
                ty = below_y
            else:
                ty = max(sg.y() + 10, pg.y() - sh - 5)
            self.setFixedSize(sw, sh)
            self.setGeometry(tx, ty, sw, sh)

        @classmethod
        def _format_tokens(cls, keys: str) -> list[str]:
            sym = cls._MAC_SYMBOLS if is_mac else cls._WIN_SYMBOLS
            out: list[str] = []
            for part in keys.split("+"):
                p = part.strip()
                if not p:
                    continue
                low = p.lower()
                if low in sym:
                    out.append(sym[low])
                elif len(p) == 1:
                    out.append(p.upper())
                elif low.startswith("f") and low[1:].isdigit():
                    out.append(p.upper())
                else:
                    out.append(p.capitalize())
            return out

        def flash(self, anchor_pill: QWidget, keys: str, label: str = "", kind: str = "key") -> None:
            self._anchor = anchor_pill
            self._kind = kind if kind in ("key", "open", "type") else "key"
            if self._kind in ("open", "type"):
                self._tokens = [keys]
                self._label = label or ("打开" if self._kind == "open" else "输入")
                self._duration_s = 2.5 if self._kind == "open" else 2.2
            else:
                norm_k = "+".join(p.strip().lower() for p in keys.split("+") if p.strip())
                self._tokens = self._format_tokens(keys)
                if not self._tokens:
                    return
                self._label = label or self._HINTS.get(norm_k, "")
                self._duration_s = 2.2
            self._started_at = time.monotonic()

            fm_k = QFontMetrics(self._font_key)
            fm_l = QFontMetrics(self._font_lbl)
            if self._kind in ("open", "type"):
                lbl_w = fm_l.horizontalAdvance(self._label)
                val_w = fm_k.horizontalAdvance(self._tokens[0])
                box_w = max(84, min(360, lbl_w + val_w + 34))
            else:
                caps_w = sum(max(20, fm_k.horizontalAdvance(tok) + 12) for tok in self._tokens)
                gaps_w = max(0, len(self._tokens) - 1) * 4
                lbl_w = (fm_l.horizontalAdvance(self._label) + 9) if self._label else 0
                box_w = max(64, min(340, caps_w + gaps_w + lbl_w + 22))

            self._target_w = int(box_w + 8)
            self._target_h = 32
            self.reposition(anchor_pill)

            if not self.isVisible():
                self.show()
                self.reposition(anchor_pill)
                _apply_os_window_flags(self, level=1001, click_through=True)
                self._os_inited = True
            elif not self._os_inited:
                _apply_os_window_flags(self, level=1001, click_through=True)
                self._os_inited = True
            else:
                _keep_hud_on_top(self, level=1001)
            if not self._fps_timer.isActive():
                self._fps_timer.start(16)
            self.update()

        def tick(self) -> None:
            if not self.isVisible():
                if self._fps_timer.isActive():
                    self._fps_timer.stop()
                return
            if (time.monotonic() - self._started_at) >= self._duration_s:
                self._fps_timer.stop()
                self.hide()
                return
            self.update()

        def paintEvent(self, _ev) -> None:
            elapsed = time.monotonic() - self._started_at
            if elapsed >= self._duration_s or not self._tokens:
                return
            fade_in = min(1.0, elapsed / 0.12)
            rem = self._duration_s - elapsed
            fade_out = min(1.0, rem / 0.38) if rem < 0.38 else 1.0
            alpha = max(0.0, min(1.0, fade_in * fade_out))
            if alpha <= 0.01:
                return

            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

            accent = "#22D3EE" if self._kind == "open" else ("#34D399" if self._kind == "type" else "#818CF8")
            rect = QRectF(4.0, 3.0, float(self.width() - 8), float(self.height() - 6))
            rad = rect.height() / 2.0

            bg = QColor("#0B1120")
            bg.setAlpha(int(228 * alpha))
            bd = QColor(accent)
            bd.setAlpha(int(175 * alpha))
            p.setBrush(QBrush(bg))
            p.setPen(QPen(bd, 1.1))
            p.drawRoundedRect(rect, rad, rad)

            if self._kind in ("open", "type"):
                fm_l = QFontMetrics(self._font_lbl)
                fm_k = QFontMetrics(self._font_key)
                lw = float(fm_l.horizontalAdvance(self._label))
                max_vw = max(30.0, rect.width() - lw - 28.0)
                elided = fm_k.elidedText(self._tokens[0], Qt.TextElideMode.ElideRight, int(max_vw))
                vw = float(fm_k.horizontalAdvance(elided))
                gap = 7.0
                content_w = lw + gap + vw
                start_x = rect.x() + max(11.0, (rect.width() - content_w) / 2.0)

                p.setFont(self._font_lbl)
                ac = QColor(accent)
                ac.setAlpha(int(235 * alpha))
                p.setPen(QPen(ac))
                p.drawText(
                    QRectF(start_x, rect.y(), lw + 2.0, rect.height()),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    self._label,
                )
                p.setFont(self._font_key)
                tc = QColor("#F8FAFC")
                tc.setAlpha(int(245 * alpha))
                p.setPen(QPen(tc))
                p.drawText(
                    QRectF(start_x + lw + gap, rect.y(), vw + 4.0, rect.height()),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    elided,
                )
                p.end()
                return

            # Render crisp centered keycaps + optional short Chinese action label
            fm_k = QFontMetrics(self._font_key)
            fm_l = QFontMetrics(self._font_lbl)
            cap_widths = [float(max(20, fm_k.horizontalAdvance(tok) + 12)) for tok in self._tokens]
            caps_total = sum(cap_widths) + max(0, len(cap_widths) - 1) * 4.0
            lbl_w = float(fm_l.horizontalAdvance(self._label)) if self._label else 0.0
            lbl_gap = 7.0 if self._label else 0.0
            content_w = caps_total + lbl_gap + lbl_w
            cur_x = rect.x() + max(10.0, (rect.width() - content_w) / 2.0)

            p.setFont(self._font_key)
            cap_h = 18.0
            cap_y = rect.center().y() - cap_h / 2.0
            for tok, cap_w in zip(self._tokens, cap_widths):
                cap_bg = QColor("#1E293B")
                cap_bg.setAlpha(int(235 * alpha))
                cap_bd = QColor("#6366F1")
                cap_bd.setAlpha(int(165 * alpha))
                p.setBrush(QBrush(cap_bg))
                p.setPen(QPen(cap_bd, 1.0))
                p.drawRoundedRect(QRectF(cur_x, cap_y, cap_w, cap_h), 5.0, 5.0)

                tc = QColor("#F8FAFC")
                tc.setAlpha(int(248 * alpha))
                p.setPen(QPen(tc))
                p.drawText(
                    QRectF(cur_x, cap_y, cap_w, cap_h),
                    Qt.AlignmentFlag.AlignCenter,
                    tok,
                )
                cur_x += cap_w + 4.0

            if self._label:
                p.setFont(self._font_lbl)
                lc = QColor("#CBD5E1")
                lc.setAlpha(int(230 * alpha))
                p.setPen(QPen(lc))
                p.drawText(
                    QRectF(cur_x + (lbl_gap - 4.0), rect.y(), lbl_w + 4.0, rect.height()),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    self._label,
                )
            p.end()

    halo = _HaloOverlay()
    ripples = [_RippleOverlay() for _ in range(3)]
    ripple_cursor = [0]
    key_toast_ov = _KeyToastOverlay()

    def _spawn_ripple(rx: int, ry: int, rop: str = "c", rlabel: str = "") -> None:
        slot = ripples[ripple_cursor[0] % len(ripples)]
        ripple_cursor[0] = (ripple_cursor[0] + 1) % len(ripples)
        slot.flash(rx, ry, op=rop, label=rlabel)

    class _HudPill(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.setMouseTracking(True)
            self.setFixedSize(w, h)

            ix, iy = resolve_initial_position()
            self.move(ix, iy)

            font_family = "PingFang SC" if is_mac else "Microsoft YaHei UI"
            self._font_title = QFont(font_family, 12 if is_mac else 10, QFont.Weight.Bold)
            self._font_sub = QFont(font_family, 11 if is_mac else 9, QFont.Weight.Normal)

            self._state = "listening"
            self._detail = "随时待命"
            self._subtitle_text = ""
            self._subtitle_partial = False
            self._subtitle_until = 0.0
            self._muted = False
            self._paused = False
            self._hover = ""
            self._pressed = ""
            self._phase = 0.0
            self._level = 0.0
            self._level_smooth = 0.0
            self._level_ts = 0.0
            self._confirm_start = 0.0
            self._confirm_deadline = 0.0

            self._dragging = False
            self._drag_origin = QPoint(0, 0)
            self._win_origin = QPoint(ix, iy)

            self._passthrough_until = 0.0
            self._passthrough_active = False

            self._panel = _ControlPanel(on_reset_pos=self.reset_position)

            self._poll_timer = QTimer(self)
            self._poll_timer.timeout.connect(self._poll_inbox)
            self._poll_timer.start(15)

            self._anim_timer = QTimer(self)
            self._anim_timer.timeout.connect(self._tick_anim)
            self._anim_timer.start(33)

            self._top_timer = QTimer(self)
            self._top_timer.timeout.connect(self._keep_all_on_top)
            self._top_timer.start(800)

        def reset_position(self) -> None:
            dx, dy = default_position()
            self.move(dx, dy)
            save_prefs({"hud_x": None, "hud_y": None})
            if key_toast_ov.isVisible():
                key_toast_ov.reposition(self)
            self.emit_bounds()

        def _keep_all_on_top(self) -> None:
            _keep_hud_on_top(self, level=1000)
            if self._panel.isVisible():
                _keep_hud_on_top(self._panel, level=1001)
            if halo.isVisible():
                _keep_hud_on_top(halo, level=1001)
            if key_toast_ov.isVisible():
                _keep_hud_on_top(key_toast_ov, level=1001)

        def _hit_button(self, ex: float, ey: float) -> str:
            for name, bx, by in btn_centers:
                dx, dy = ex - bx, ey - by
                if dx * dx + dy * dy <= hit_r2:
                    return name
            return ""

        def apply_state(
            self,
            st: str,
            detail: str,
            *,
            muted: bool | None = None,
            paused: bool | None = None,
            confirm_timeout_s: float | None = None,
            halo_xy: list[int] | None = None,
        ) -> None:
            self._state = st if st in _THEME else "listening"
            self._detail = detail
            if muted is not None:
                self._muted = bool(muted)
            elif st == "muted":
                self._muted = True
            elif st == "listening":
                self._muted = False
            if paused is not None:
                self._paused = bool(paused)
            elif st in ("paused", "stopped", "sleeping"):
                self._paused = True
            elif st in ("listening", "thinking", "acting"):
                self._paused = False

            self._panel.sync_settings({"sleeping": self._state == "sleeping"})
            if self._state in ("confirm", "privacy", "paused", "stopped", "sleeping", "muted") or detail.startswith(
                ("已完成", "已停止", "已取消", "检测到")
            ):
                self._subtitle_text = ""
                self._subtitle_until = 0.0

            if self._state == "confirm":
                now_m = time.monotonic()
                dur = float(confirm_timeout_s) if (confirm_timeout_s and confirm_timeout_s > 0) else 15.0
                self._confirm_start = now_m
                self._confirm_deadline = now_m + dur
                if isinstance(halo_xy, list) and len(halo_xy) == 2:
                    halo.show_at(int(halo_xy[0]), int(halo_xy[1]))
            else:
                self._confirm_start = 0.0
                self._confirm_deadline = 0.0
                if halo.isVisible():
                    halo.hide()
            self.update()

        def emit_bounds(self) -> None:
            try:
                if sys.platform == "win32":
                    from ctypes import wintypes

                    hwnd = int(self.winId())
                    rc = wintypes.RECT()
                    if hwnd and ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                        print(
                            json.dumps(
                                {
                                    "bounds": [
                                        int(rc.left),
                                        int(rc.top),
                                        int(rc.right - rc.left),
                                        int(rc.bottom - rc.top),
                                    ]
                                }
                            ),
                            flush=True,
                        )
                        return
                print(json.dumps({"bounds": [int(self.x()), int(self.y()), int(w), int(h)]}), flush=True)
            except Exception:
                pass

        def _poll_inbox(self) -> None:
            try:
                while True:
                    item = inbox.get_nowait()
                    if item is None:
                        self._panel.hide()
                        halo.hide()
                        key_toast_ov.hide()
                        for r_ov in ripples:
                            r_ov.hide()
                        app.quit()
                        return
                    if "ripple" in item and isinstance(item["ripple"], list) and len(item["ripple"]) >= 2:
                        try:
                            rv = item["ripple"]
                            rop = str(rv[2]) if len(rv) >= 3 else "c"
                            rlabel = str(rv[3]) if len(rv) >= 4 else ""
                            _spawn_ripple(int(rv[0]), int(rv[1]), rop, rlabel)
                        except (TypeError, ValueError):
                            pass
                        continue
                    if "subtitle" in item and isinstance(item["subtitle"], dict):
                        sub_d = item["subtitle"]
                        stxt = str(sub_d.get("text") or "").strip()
                        if stxt:
                            dur_ms = int(sub_d.get("duration_ms", 3200) or 3200)
                            self._subtitle_text = stxt
                            self._subtitle_partial = bool(sub_d.get("partial", False))
                            self._subtitle_until = time.monotonic() + max(1.8, min(6.0, dur_ms / 1000.0))
                            self.update()
                        continue
                    if "key_toast" in item and isinstance(item["key_toast"], dict):
                        kt_d = item["key_toast"]
                        kstr = str(kt_d.get("keys") or "").strip()
                        if kstr:
                            key_toast_ov.flash(
                                self,
                                kstr,
                                label=str(kt_d.get("label") or ""),
                                kind=str(kt_d.get("kind") or "key"),
                            )
                        continue
                    if "level" in item:
                        try:
                            self._level = max(0.0, min(1.0, float(item["level"])))
                            self._level_ts = time.monotonic()
                        except (TypeError, ValueError):
                            pass
                        continue
                    if "settings" in item and isinstance(item["settings"], dict):
                        self._panel.sync_settings(item["settings"])
                        continue
                    if "passthrough_ms" in item:
                        ms = max(50, min(1500, int(item["passthrough_ms"])))
                        self._passthrough_until = time.monotonic() + ms / 1000.0
                        if not self._passthrough_active:
                            _set_os_click_through(self, True)
                            self._passthrough_active = True
                        continue
                    self.apply_state(
                        str(item.get("state", "listening")),
                        str(item.get("detail", "")).strip(),
                        muted=item.get("muted") if "muted" in item else None,
                        paused=item.get("paused") if "paused" in item else None,
                        confirm_timeout_s=item.get("confirm_timeout_s"),
                        halo_xy=item.get("halo_xy"),
                    )
            except queue.Empty:
                pass

            if self._passthrough_active and time.monotonic() >= self._passthrough_until:
                _set_os_click_through(self, False)
                self._passthrough_active = False

        def _tick_anim(self) -> None:
            self._phase += 0.19
            now_t = time.monotonic()
            if self._subtitle_until > 0.0 and now_t >= self._subtitle_until:
                self._subtitle_text = ""
                self._subtitle_until = 0.0
            if self._state == "listening":
                target = self._level if (now_t - self._level_ts) <= 0.28 else 0.0
                alpha = 0.62 if target > self._level_smooth else 0.28
                self._level_smooth += (target - self._level_smooth) * alpha
                if self._level_smooth < 0.005:
                    self._level_smooth = 0.0
            halo.tick(self._phase)
            self.update()

        def mouseMoveEvent(self, ev) -> None:
            if self._dragging:
                delta = ev.globalPosition().toPoint() - self._drag_origin
                self.move(self._win_origin + delta)
                if key_toast_ov.isVisible():
                    key_toast_ov.reposition(self)
                return
            pos = ev.position()
            hit = self._hit_button(pos.x(), pos.y())
            self.setCursor(Qt.CursorShape.PointingHandCursor if hit else Qt.CursorShape.OpenHandCursor)
            if hit != self._hover:
                self._hover = hit
                self.update()

        def leaveEvent(self, _ev) -> None:
            if not self._dragging:
                self.unsetCursor()
            if self._hover or self._pressed:
                self._hover = ""
                self._pressed = ""
                self.update()

        def mousePressEvent(self, ev) -> None:
            if ev.button() == Qt.MouseButton.RightButton:
                self._panel.toggle_near(self)
                return
            if ev.button() != Qt.MouseButton.LeftButton:
                return
            if self._panel.isVisible():
                self._panel.hide()
            pos = ev.position()
            hit = self._hit_button(pos.x(), pos.y())
            if hit:
                self._pressed = hit
                self._hover = hit
                if self._state == "confirm":
                    if hit == "mute":
                        self.apply_state("acting", "已确认，执行中", muted=self._muted, paused=self._paused)
                        emit("confirm_approve")
                    elif hit == "stop":
                        self.apply_state(
                            "muted" if self._muted else "listening",
                            "已取消",
                            muted=self._muted,
                            paused=self._paused,
                        )
                        emit("confirm_reject")
                    elif hit == "quit":
                        self.apply_state("stopped", "正在退出...", muted=self._muted, paused=self._paused)
                        emit("quit")
                    return
                if self._state == "sleeping" and hit in ("mute", "stop"):
                    self.apply_state("thinking", "正在唤醒连接...", muted=self._muted, paused=False)
                    emit("toggle_sleep")
                    return
                if hit == "mute":
                    self._muted = not self._muted
                    if not self._paused:
                        self.apply_state(
                            "muted" if self._muted else "listening",
                            "已静音" if self._muted else "随时待命",
                            muted=self._muted,
                            paused=self._paused,
                        )
                    else:
                        self.update()
                    emit("toggle_mute")
                elif hit == "stop":
                    self._paused = not self._paused
                    if self._paused:
                        self.apply_state("paused", "人工接手 · 点 ▶ 继续", muted=self._muted, paused=True)
                    else:
                        self.apply_state(
                            "muted" if self._muted else "listening",
                            "已静音" if self._muted else "已恢复，请说",
                            muted=self._muted,
                            paused=False,
                        )
                    emit("stop")
                elif hit == "quit":
                    self.apply_state("stopped", "正在退出...", muted=self._muted, paused=self._paused)
                    emit("quit")
                return

            self._dragging = True
            self._drag_origin = ev.globalPosition().toPoint()
            self._win_origin = self.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

        def mouseReleaseEvent(self, ev) -> None:
            if ev.button() != Qt.MouseButton.LeftButton:
                return
            if self._dragging:
                self._dragging = False
                pos = ev.position()
                hit = self._hit_button(pos.x(), pos.y())
                self.setCursor(Qt.CursorShape.PointingHandCursor if hit else Qt.CursorShape.OpenHandCursor)
                save_prefs({"hud_x": int(self.x()), "hud_y": int(self.y())})
                self.emit_bounds()
            if self._pressed:
                self._pressed = ""
                self.update()

        def _subtitle_text_and_color(self) -> tuple[str, str]:
            st = self._state
            hov = self._hover
            is_confirm = st == "confirm"
            if hov == "mute":
                if is_confirm:
                    return "确认执行 (Ctrl+Shift+Y)", "#6EE7B7"
                if st == "sleeping":
                    return "点击唤醒 LiteDive", "#6EE7B7"
                return ("点击恢复麦克风" if self._muted else "点击静音麦克风"), "#CBD5E1"
            if hov == "stop":
                if is_confirm:
                    return "取消该操作", "#FCA5A5"
                if st == "sleeping":
                    return "点击唤醒 LiteDive", "#6EE7B7"
                return ("点击继续 AI 接管" if self._paused else "急停并由人工接手"), "#CBD5E1"
            if hov == "quit":
                return "退出 LiteDive", "#FCA5A5"
            if (
                self._subtitle_text
                and time.monotonic() < self._subtitle_until
                and st in ("listening", "thinking", "acting", "writing")
            ):
                return self._subtitle_text, ("#A7F3D0" if self._subtitle_partial else "#F8FAFC")
            label = _THEME.get(st, _THEME["listening"])["label"]
            detail = self._detail
            sub = detail if (detail and detail != label) else "LiteDive"
            if is_confirm and self._confirm_deadline > 0:
                rem = max(0, int(math.ceil(self._confirm_deadline - time.monotonic())))
                sub = f"{sub} ({rem}s)"
            col = (
                "#FDE68A"
                if is_confirm
                else ("#C4B5FD" if st == "privacy" else ("#94A3B8" if detail else "#475569"))
            )
            return sub, col

        def paintEvent(self, _ev) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

            st = self._state
            theme = _THEME.get(st, _THEME["listening"])
            accent = theme["accent"]
            glow = theme["glow"]

            # 1. Outer opaque rounded pill
            pill_rect = QRectF(pad, pad, w - 2.0 * pad, h - 2.0 * pad)
            radius = (h - 2.0 * pad) / 2.0
            p.setBrush(QBrush(QColor(theme["bg"])))
            p.setPen(QPen(QColor(theme["border"]), 1.2))
            p.drawRoundedRect(pill_rect, radius, radius)

            # 1b. Confirm 15s countdown progress bar clipped cleanly to pill bottom edge
            if st == "confirm" and self._confirm_deadline > self._confirm_start:
                total = max(0.1, self._confirm_deadline - self._confirm_start)
                frac = max(0.0, min(1.0, (self._confirm_deadline - time.monotonic()) / total))
                if frac > 0.0:
                    p.save()
                    clip = QPainterPath()
                    clip.addRoundedRect(pill_rect.adjusted(0.8, 0.8, -0.8, -0.8), radius - 0.8, radius - 0.8)
                    p.setClipPath(clip)
                    bar_col = QColor("#F87171" if frac < 0.25 else "#F59E0B")
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QBrush(bar_col))
                    bar_w = (w - 2.0 * pad) * frac
                    p.drawRect(QRectF(pad, h - pad - 2.8, bar_w, 2.8))
                    p.restore()

            # 2. Left status indicator (centered at x=26)
            ph = self._phase
            if st == "listening":
                smooth = self._level_smooth
                if smooth < 0.03:
                    heights = (1.6, 2.2, 1.6)
                    bar_col_s = "#247A5E"
                else:
                    m0 = 0.72 + 0.28 * abs(math.sin(ph * 1.45))
                    m1 = 0.88 + 0.12 * abs(math.sin(ph * 1.15 + 0.9))
                    m2 = 0.72 + 0.28 * abs(math.sin(ph * 1.45 + 2.1))
                    heights = (
                        1.8 + smooth * 7.8 * m0,
                        2.2 + smooth * 9.6 * m1,
                        1.8 + smooth * 7.8 * m2,
                    )
                    bar_col_s = "#6EE7B7" if smooth > 0.65 else accent
                bar_pen = QPen(QColor(bar_col_s), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                p.setPen(bar_pen)
                for i, hh in enumerate(heights):
                    bx = 21.0 + i * 5.0
                    p.drawLine(QLineF(bx, cy - hh, bx, cy + hh))
            elif st in ("thinking", "acting", "writing", "confirm"):
                r = 6.5 + 3.2 * (0.5 + 0.5 * math.sin(ph * 1.3))
                ring_col = accent if math.sin(ph * 1.3) > -0.2 else glow
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(ring_col), 1.6))
                p.drawEllipse(QPointF(26.0, cy), r, r)
                p.setBrush(QBrush(QColor(accent)))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(26.0, cy), 3.5, 3.5)
            else:
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(glow), 1.4))
                p.drawEllipse(QPointF(26.0, cy), 7.5, 7.5)
                p.setBrush(QBrush(QColor(accent)))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(26.0, cy), 3.5, 3.5)

            # 3. Title + dynamically elided subtitle (never overlaps divider at x=270)
            label = theme["label"]
            p.setFont(self._font_title)
            p.setPen(QColor("#F8FAFC"))
            fm_title = QFontMetrics(self._font_title)
            title_w = fm_title.horizontalAdvance(label)
            p.drawText(
                QRectF(46.0, 0.0, title_w + 6.0, float(h)),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                label,
            )

            sub_text, sub_col = self._subtitle_text_and_color()
            sub_x = 46.0 + title_w + 8.0
            max_sub_w = max(20.0, 263.0 - sub_x)
            p.setFont(self._font_sub)
            p.setPen(QColor(sub_col))
            fm_sub = QFontMetrics(self._font_sub)
            elided = fm_sub.elidedText(sub_text, Qt.TextElideMode.ElideRight, int(max_sub_w))
            p.drawText(
                QRectF(sub_x, 0.5, max_sub_w, float(h)),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                elided,
            )

            # 4. Divider
            p.setPen(QPen(QColor("#1E293B"), 1.0))
            p.drawLine(QLineF(270.0, 14.0, 270.0, h - 14.0))

            # 5. Three circular vector icon buttons
            hov, prs = self._hover, self._pressed
            is_confirm = st == "confirm"

            # Button 1: Mute/Unmute OR Confirm ✓
            if is_confirm:
                b1_fill = "#1F6B50" if prs == "mute" else ("#164E3B" if hov == "mute" else "#103227")
                b1_out = "#6EE7B7" if prs == "mute" else ("#34D399" if hov == "mute" else "#1E5E47")
                p.setBrush(QBrush(QColor(b1_fill)))
                p.setPen(QPen(QColor(b1_out), 1.0))
                p.drawEllipse(QPointF(mx, cy), r_btn, r_btn)
                ok_col = "#FFFFFF" if prs == "mute" else ("#A7F3D0" if hov == "mute" else "#34D399")
                p.setPen(QPen(QColor(ok_col), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.drawPolyline(QPolygonF([QPointF(mx - 5.2, cy + 0.4), QPointF(mx - 1.4, cy + 4.4), QPointF(mx + 5.6, cy - 4.4)]))
            else:
                if self._muted:
                    b1_fill = "#475569" if prs == "mute" else ("#334155" if hov == "mute" else "#232E40")
                    b1_out = "#94A3B8" if prs == "mute" else ("#64748B" if hov == "mute" else "#475569")
                    fg = "#CBD5E1" if hov == "mute" else "#94A3B8"
                else:
                    b1_fill = "#334155" if prs == "mute" else ("#24334A" if hov == "mute" else "#172030")
                    b1_out = "#60A5FA" if prs == "mute" else ("#3B4E6B" if hov == "mute" else "#283548")
                    fg = "#F8FAFC" if hov == "mute" else "#CBD5E1"
                p.setBrush(QBrush(QColor(b1_fill)))
                p.setPen(QPen(QColor(b1_out), 1.0))
                p.drawEllipse(QPointF(mx, cy), r_btn, r_btn)

                p.setPen(QPen(QColor(fg), 4.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QLineF(mx, cy - 4.6, mx, cy - 0.8))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(fg), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawArc(QRectF(mx - 5.2, cy - 4.2, 10.4, 7.8), 180 * 16, 180 * 16)
                p.drawLine(QLineF(mx, cy + 3.6, mx, cy + 6.4))
                p.drawLine(QLineF(mx - 2.8, cy + 6.4, mx + 2.8, cy + 6.4))
                if self._muted:
                    p.setPen(QPen(QColor("#F87171"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawLine(QLineF(mx - 6.0, cy - 6.0, mx + 6.0, cy + 6.0))

            # Button 2: Stop ■ / Play ▶ OR Reject ✗
            if is_confirm:
                b2_fill = "#7F1D2D" if prs == "stop" else ("#581C26" if hov == "stop" else "#2A1419")
                b2_out = "#F87171" if prs == "stop" else ("#991B1B" if hov == "stop" else "#4E1F29")
                p.setBrush(QBrush(QColor(b2_fill)))
                p.setPen(QPen(QColor(b2_out), 1.0))
                p.drawEllipse(QPointF(px, cy), r_btn, r_btn)
                no_col = "#FFFFFF" if prs == "stop" else ("#FEE2E2" if hov == "stop" else "#FCA5A5")
                p.setPen(QPen(QColor(no_col), 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QLineF(px - 4.5, cy - 4.5, px + 4.5, cy + 4.5))
                p.drawLine(QLineF(px + 4.5, cy - 4.5, px - 4.5, cy + 4.5))
            elif self._paused or st == "sleeping":
                b2_fill = "#1F6B50" if prs == "stop" else ("#164E3B" if hov == "stop" else "#103227")
                b2_out = "#6EE7B7" if prs == "stop" else ("#34D399" if hov == "stop" else "#1E5E47")
                p.setBrush(QBrush(QColor(b2_fill)))
                p.setPen(QPen(QColor(b2_out), 1.0))
                p.drawEllipse(QPointF(px, cy), r_btn, r_btn)
                tri_col = "#A7F3D0" if prs == "stop" else ("#6EE7B7" if hov == "stop" else "#34D399")
                p.setBrush(QBrush(QColor(tri_col)))
                p.setPen(QPen(QColor(tri_col), 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.drawPolygon(QPolygonF([QPointF(px - 3.2, cy - 5.4), QPointF(px + 5.6, cy), QPointF(px - 3.2, cy + 5.4)]))
            else:
                b2_fill = "#7F1D2D" if prs == "stop" else ("#581C26" if hov == "stop" else "#2A1419")
                b2_out = "#F87171" if prs == "stop" else ("#991B1B" if hov == "stop" else "#4E1F29")
                p.setBrush(QBrush(QColor(b2_fill)))
                p.setPen(QPen(QColor(b2_out), 1.0))
                p.drawEllipse(QPointF(px, cy), r_btn, r_btn)
                sq_col = "#FFFFFF" if prs == "stop" else ("#FEE2E2" if hov == "stop" else "#FCA5A5")
                p.setBrush(QBrush(QColor(sq_col)))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawRoundedRect(QRectF(px - 4.6, cy - 4.6, 9.2, 9.2), 1.8, 1.8)

            # Button 3: Quit ×
            b3_fill = "#7F1D2D" if prs == "quit" else ("#4C1D24" if hov == "quit" else "#161C27")
            b3_out = "#F87171" if prs == "quit" else ("#7F1D2D" if hov == "quit" else "#273142")
            p.setBrush(QBrush(QColor(b3_fill)))
            p.setPen(QPen(QColor(b3_out), 1.0))
            p.drawEllipse(QPointF(qx, cy), r_btn, r_btn)
            q_col = "#FFFFFF" if prs == "quit" else ("#FEE2E2" if hov == "quit" else "#94A3B8")
            p.setPen(QPen(QColor(q_col), 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QLineF(qx - 4.4, cy - 4.4, qx + 4.4, cy + 4.4))
            p.drawLine(QLineF(qx + 4.4, cy - 4.4, qx - 4.4, cy + 4.4))

            p.end()

    pill = _HudPill()
    pill.show()
    _apply_os_window_flags(pill, level=1000)

    def finish_setup() -> None:
        _apply_os_window_flags(pill, level=1000)
        pill.emit_bounds()

    QTimer.singleShot(120, finish_setup)
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(_run_hud_process())
