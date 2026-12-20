"""Dynamic-Island style floating HUD pill (isolated subprocess) + zero-dep global hotkeys.

- True-arc Retina-smooth transparent capsule on macOS (`systemTransparent`) and Windows (`-transparentcolor`).
- Three crisp vector icon buttons (Mute/Unmute mic, Stop/Resume takeover, Quit) — no text button boxes.
- Never steals focus; Windows sets WDA_EXCLUDEFROMCAPTURE (0x11) so screen capture never sees the pill.
- Global hotkeys: Ctrl+Shift+M (toggle mute) and Ctrl+Shift+X (stop/resume takeover).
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
        self._thread = threading.Thread(target=target, name="fastdive-hotkeys", daemon=True)
        self._thread.start()
        if sys.platform == "win32" and self._on_ptt_change is not None:
            self._ptt_thread = threading.Thread(target=self._run_win_ptt, name="fastdive-ptt", daemon=True)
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
        except Exception:
            return

        def down(kc: int) -> bool:
            return bool(asvc.CGEventSourceKeyState(0, kc))

        prev_m = False
        prev_x = False
        prev_y = False
        prev_ptt = False
        while not self._stop_ev.is_set():
            ctrl = down(59) or down(62)
            shift = down(56) or down(60)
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
                # Hold Right Option (keycode 61) or Ctrl+Shift+Space (keycode 49) for Push-to-Talk
                cur_ptt = down(61) or (ctrl and shift and down(49))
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
        on_quit: Callable[[], None] = lambda: None,
        on_ptt_change: Callable[[bool], None] | None = None,
    ) -> None:
        self.enabled = enabled
        self._on_toggle_mute = on_toggle_mute
        self._on_stop = on_stop
        self._on_confirm_approve = on_confirm_approve
        self._on_confirm_reject = on_confirm_reject
        self._on_quit = on_quit
        self._proc: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._bounds: tuple[int, int, int, int] | None = None  # (x, y, w, h) in screen coords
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
            self._proc = subprocess.Popen(
                [sys.executable, "-m", "fastdive.hud"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            self._reader = threading.Thread(target=self._read_events, name="fastdive-hud-io", daemon=True)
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
    ) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        payload: dict[str, object] = {"state": state, "detail": detail[:40]}
        if muted is not None:
            payload["muted"] = bool(muted)
        if paused is not None:
            payload["paused"] = bool(paused)
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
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


class _SmoothPill:
    """True-arc Retina-smooth rounded pill drawn with native ovals/arcs (zero polygon jaggies)."""

    def __init__(
        self,
        canvas,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        r: float,
        *,
        fill: str,
        outline: str,
        width: float = 1.0,
        tags: tuple[str, ...] = (),
    ) -> None:
        self.canvas = canvas
        r = min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0)
        d = 2.0 * r
        self._fills = [
            canvas.create_oval(x1, y1, x1 + d, y1 + d, fill=fill, outline="", tags=tags),
            canvas.create_oval(x2 - d, y1, x2, y1 + d, fill=fill, outline="", tags=tags),
            canvas.create_oval(x1, y2 - d, x1 + d, y2, fill=fill, outline="", tags=tags),
            canvas.create_oval(x2 - d, y2 - d, x2, y2, fill=fill, outline="", tags=tags),
            canvas.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline="", tags=tags),
            canvas.create_rectangle(x1, y1 + r, x2, y2 - r, fill=fill, outline="", tags=tags),
        ]
        self._strokes = [
            canvas.create_arc(x1, y1, x1 + d, y1 + d, start=90, extent=90, style="arc", outline=outline, width=width, tags=tags),
            canvas.create_arc(x2 - d, y1, x2, y1 + d, start=0, extent=90, style="arc", outline=outline, width=width, tags=tags),
            canvas.create_arc(x1, y2 - d, x1 + d, y2, start=180, extent=90, style="arc", outline=outline, width=width, tags=tags),
            canvas.create_arc(x2 - d, y2 - d, x2, y2, start=270, extent=90, style="arc", outline=outline, width=width, tags=tags),
            canvas.create_line(x1 + r, y1, x2 - r, y1, fill=outline, width=width, tags=tags),
            canvas.create_line(x1 + r, y2, x2 - r, y2, fill=outline, width=width, tags=tags),
        ]
        if y2 - y1 > d + 0.5:
            self._strokes.extend([
                canvas.create_line(x1, y1 + r, x1, y2 - r, fill=outline, width=width, tags=tags),
                canvas.create_line(x2, y1 + r, x2, y2 - r, fill=outline, width=width, tags=tags),
            ])

    def recolor(self, *, fill: str, outline: str) -> None:
        for item in self._fills:
            self.canvas.itemconfig(item, fill=fill)
        for item in self._strokes:
            if self.canvas.type(item) == "arc":
                self.canvas.itemconfig(item, outline=outline)
            else:
                self.canvas.itemconfig(item, fill=outline)


def _apply_os_window_flags(root, transparent_key: str) -> None:
    if sys.platform == "win32":
        try:
            root.wm_attributes("-transparentcolor", transparent_key)
        except Exception:
            pass
        try:
            root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
            # WDA_EXCLUDEFROMCAPTURE = 0x11: invisible to mss/screen capture!
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x00000011)
            # WS_EX_NOACTIVATE (0x08000000) | WS_EX_TOOLWINDOW (0x00000080)
            style = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
            ctypes.windll.user32.SetWindowLongW(hwnd, -20, style | 0x08000000 | 0x00000080)
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            root.wm_attributes("-transparent", True)
            root.config(bg="systemTransparent")
        except Exception:
            pass
        try:
            root.update_idletasks()
            objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
            ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
            objc.objc_getClass.argtypes = [ctypes.c_char_p]
            objc.objc_getClass.restype = ctypes.c_void_p
            objc.sel_registerName.argtypes = [ctypes.c_char_p]
            objc.sel_registerName.restype = ctypes.c_void_p

            msg0 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            msg_ul = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            msg_idx = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
            msg_set_i = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
            msg_set_u = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
            msg_set_b = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
            msg_set_p = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            msg_v = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

            ns_app = msg0(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
            msg_set_i(ns_app, objc.sel_registerName(b"setActivationPolicy:"), 1)
            clear_color = msg0(objc.objc_getClass(b"NSColor"), objc.sel_registerName(b"clearColor"))
            windows = msg0(ns_app, objc.sel_registerName(b"windows"))
            count = msg_ul(windows, objc.sel_registerName(b"count")) if windows else 0
            for i in range(count):
                win = msg_idx(windows, objc.sel_registerName(b"objectAtIndex:"), i)
                if not win:
                    continue
                msg_set_b(win, objc.sel_registerName(b"setOpaque:"), False)
                msg_set_p(win, objc.sel_registerName(b"setBackgroundColor:"), clear_color)
                msg_set_b(win, objc.sel_registerName(b"setHasShadow:"), True)
                # NSWindowSharingNone = 0: invisible to mss/CGWindowListCreateImage so AI never clicks its own HUD!
                msg_set_u(win, objc.sel_registerName(b"setSharingType:"), 0)
                msg_set_i(win, objc.sel_registerName(b"setLevel:"), 25)
                msg_set_u(win, objc.sel_registerName(b"setCollectionBehavior:"), (1 << 0) | (1 << 4) | (1 << 8))
                msg_v(win, objc.sel_registerName(b"orderFrontRegardless"))
        except Exception:
            pass


def _yield_mac_focus() -> None:
    """Immediately yield macOS keyboard focus back to the previous app after a HUD click."""
    if sys.platform != "darwin":
        return
    try:
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        msg0 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_v = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        ns_app = msg0(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
        if ns_app:
            msg_v(ns_app, objc.sel_registerName(b"deactivate"))
    except Exception:
        pass


def _set_os_click_through(root, enabled: bool) -> None:
    """Temporarily make the HUD pill click-through so AI pointer actions pass straight through to underlying apps."""
    if sys.platform == "darwin":
        try:
            objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
            objc.objc_getClass.argtypes = [ctypes.c_char_p]
            objc.objc_getClass.restype = ctypes.c_void_p
            objc.sel_registerName.argtypes = [ctypes.c_char_p]
            objc.sel_registerName.restype = ctypes.c_void_p
            msg0 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            msg_ul = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            msg_idx = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
            msg_set_b = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
            ns_app = msg0(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
            windows = msg0(ns_app, objc.sel_registerName(b"windows")) if ns_app else None
            count = msg_ul(windows, objc.sel_registerName(b"count")) if windows else 0
            sel = objc.sel_registerName(b"setIgnoresMouseEvents:")
            for i in range(count):
                win = msg_idx(windows, objc.sel_registerName(b"objectAtIndex:"), i)
                if win:
                    msg_set_b(win, sel, bool(enabled))
        except Exception:
            pass
    elif sys.platform == "win32":
        try:
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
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
    import tkinter as tk

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)

    is_mac = sys.platform == "darwin"
    win_key = "#010203"
    canvas_bg = "systemTransparent" if is_mac else win_key
    root.configure(bg=canvas_bg)

    w, h = 398, 46
    sw = root.winfo_screenwidth()
    x = max(0, (sw - w) // 2)
    y = 32 if is_mac else 12
    root.geometry(f"{w}x{h}+{x}+{y}")

    _apply_os_window_flags(root, win_key)

    canvas = tk.Canvas(root, width=w, height=h, bg=canvas_bg, highlightthickness=0, bd=0)
    canvas.pack(fill="both", expand=True)

    font_family = "PingFang SC" if is_mac else "Microsoft YaHei UI"
    font_title = (font_family, 12 if is_mac else 10, "bold")
    font_sub = (font_family, 11 if is_mac else 9)

    pad = 3
    cy = h / 2.0
    pill = _SmoothPill(
        canvas,
        pad,
        pad,
        w - pad,
        h - pad,
        (h - 2 * pad) / 2.0,
        fill=_THEME["listening"]["bg"],
        outline=_THEME["listening"]["border"],
        width=1.2,
    )

    # Left animated status indicator
    pulse_ring = canvas.create_oval(19, cy - 9, 37, cy + 9, outline="", width=1.5)
    core_dot = canvas.create_oval(24, cy - 4, 32, cy + 4, fill="", outline="")
    wave_bars = [
        canvas.create_line(21 + i * 5, cy - 4, 21 + i * 5, cy + 4, fill=_THEME["listening"]["accent"], width=2.4, capstyle="round")
        for i in range(3)
    ]

    # Center text block
    title_id = canvas.create_text(46, cy, text="聆听中", fill="#F8FAFC", font=font_title, anchor="w")
    detail_id = canvas.create_text(102, cy + 0.5, text="随时待命", fill="#64748B", font=font_sub, anchor="w")

    # Subtle divider before icon group
    canvas.create_line(270, 14, 270, h - 14, fill="#1E293B", width=1)

    # === 3 Circular Vector Icon Buttons (r=13.5, spacing=36) ===
    r_btn = 13.5

    # 1. Mute / Unmute Microphone Icon (cx=294) — transforms into Approve ✓ in confirm mode
    mx = 294.0
    mute_circle = canvas.create_oval(mx - r_btn, cy - r_btn, mx + r_btn, cy + r_btn, fill="#172030", outline="#283548", width=1, tags=("btn_mute",))
    mic_head = canvas.create_line(mx, cy - 4.8, mx, cy - 0.8, fill="#CBD5E1", width=4.4, capstyle="round", tags=("btn_mute", "icon_mic"))
    mic_arc = canvas.create_arc(mx - 5.2, cy - 4.2, mx + 5.2, cy + 3.6, start=180, extent=180, style="arc", outline="#CBD5E1", width=1.5, tags=("btn_mute", "icon_mic"))
    mic_stem = canvas.create_line(mx, cy + 3.6, mx, cy + 6.4, fill="#CBD5E1", width=1.5, capstyle="round", tags=("btn_mute", "icon_mic"))
    mic_base = canvas.create_line(mx - 2.8, cy + 6.4, mx + 2.8, cy + 6.4, fill="#CBD5E1", width=1.5, capstyle="round", tags=("btn_mute", "icon_mic"))
    mic_slash = canvas.create_line(mx - 6.0, cy - 6.0, mx + 6.0, cy + 6.0, fill="#F87171", width=1.8, capstyle="round", state="hidden", tags=("btn_mute",))
    confirm_ok_icon = canvas.create_line(
        mx - 5.2, cy + 0.4, mx - 1.4, cy + 4.4, mx + 5.6, cy - 4.4,
        fill="#34D399", width=2.2, capstyle="round", joinstyle="round", state="hidden", tags=("btn_mute", "icon_confirm_ok"),
    )

    # 2. Emergency Stop (■) / Resume Play (▶) Icon (cx=330) — transforms into Reject ✗ in confirm mode
    px = 330.0
    pause_circle = canvas.create_oval(px - r_btn, cy - r_btn, px + r_btn, cy + r_btn, fill="#2A1419", outline="#4E1F29", width=1, tags=("btn_stop",))
    stop_sq = _SmoothPill(canvas, px - 4.6, cy - 4.6, px + 4.6, cy + 4.6, 1.8, fill="#FCA5A5", outline="#FCA5A5", width=0.6, tags=("btn_stop", "icon_stop"))
    play_tri = canvas.create_polygon(
        px - 3.2, cy - 5.4,
        px + 5.6, cy,
        px - 3.2, cy + 5.4,
        fill="#34D399",
        outline="#34D399",
        width=1.0,
        joinstyle="round",
        state="hidden",
        tags=("btn_stop", "icon_play"),
    )
    confirm_no_1 = canvas.create_line(px - 4.5, cy - 4.5, px + 4.5, cy + 4.5, fill="#FCA5A5", width=2.1, capstyle="round", state="hidden", tags=("btn_stop", "icon_confirm_no"))
    confirm_no_2 = canvas.create_line(px + 4.5, cy - 4.5, px - 4.5, cy + 4.5, fill="#FCA5A5", width=2.1, capstyle="round", state="hidden", tags=("btn_stop", "icon_confirm_no"))

    # 3. Quit (×) Icon (cx=366)
    qx = 366.0
    quit_circle = canvas.create_oval(qx - r_btn, cy - r_btn, qx + r_btn, cy + r_btn, fill="#161C27", outline="#273142", width=1, tags=("btn_quit",))
    quit_x1 = canvas.create_line(qx - 4.4, cy - 4.4, qx + 4.4, cy + 4.4, fill="#94A3B8", width=1.7, capstyle="round", tags=("btn_quit",))
    quit_x2 = canvas.create_line(qx + 4.4, cy - 4.4, qx - 4.4, cy + 4.4, fill="#94A3B8", width=1.7, capstyle="round", tags=("btn_quit",))

    def emit(cmd: str) -> None:
        try:
            print(json.dumps({"cmd": cmd}), flush=True)
        except Exception:
            pass

    cur = {
        "state": "listening",
        "detail": "",
        "muted": False,
        "paused": False,
        "hover": "",    # "" | "mute" | "stop" | "quit"
        "pressed": "",  # active mouse-down visual feedback
        "phase": 0.0,
    }

    # Unified geometric hit-testing (generous r=16.5px radius, never misses on thin icon strokes)
    _BTN_CENTERS = (("mute", mx, cy), ("stop", px, cy), ("quit", qx, cy))
    _HIT_R2 = 16.5 * 16.5

    def hit_button(ex: float, ey: float) -> str:
        for name, bx, by in _BTN_CENTERS:
            dx, dy = ex - bx, ey - by
            if dx * dx + dy * dy <= _HIT_R2:
                return name
        return ""

    def render_subtitle() -> None:
        st = cur["state"]
        hov = cur["hover"]
        is_confirm = st == "confirm"
        if hov == "mute":
            if is_confirm:
                sub, col = "确认执行 (Ctrl+Shift+Y)", "#6EE7B7"
            else:
                sub, col = ("点击恢复麦克风" if cur["muted"] else "点击静音麦克风"), "#CBD5E1"
        elif hov == "stop":
            if is_confirm:
                sub, col = "取消该操作", "#FCA5A5"
            else:
                sub, col = ("点击继续 AI 接管" if cur["paused"] else "急停并由人工接手"), "#CBD5E1"
        elif hov == "quit":
            sub, col = "退出 FastDive", "#FCA5A5"
        else:
            label = _THEME.get(st, _THEME["listening"])["label"]
            detail = cur["detail"]
            sub = detail if (detail and detail != label) else "FastDive"
            col = "#FDE68A" if is_confirm else ("#94A3B8" if detail else "#475569")
        if len(sub) > 15:
            sub = sub[:14] + "…"
        canvas.itemconfig(detail_id, text=sub, fill=col)
        bbox = canvas.bbox(title_id)
        if bbox:
            canvas.coords(detail_id, bbox[2] + 8, cy + 0.5)

    def refresh_icons() -> None:
        hov = cur["hover"]
        prs = cur["pressed"]
        is_muted = bool(cur["muted"])
        is_paused = bool(cur["paused"])
        is_confirm = cur["state"] == "confirm"

        if is_confirm:
            # Confirm mode: Btn 1 = Approve ✓ (emerald), Btn 2 = Reject ✗ (coral red)
            canvas.itemconfig("icon_mic", state="hidden")
            canvas.itemconfig(mic_slash, state="hidden")
            canvas.itemconfig("icon_stop", state="hidden")
            canvas.itemconfig(play_tri, state="hidden")

            ok_fill = "#1F6B50" if prs == "mute" else ("#164E3B" if hov == "mute" else "#103227")
            ok_out = "#6EE7B7" if prs == "mute" else ("#34D399" if hov == "mute" else "#1E5E47")
            canvas.itemconfig(mute_circle, fill=ok_fill, outline=ok_out)
            canvas.itemconfig(confirm_ok_icon, state="normal", fill="#FFFFFF" if prs == "mute" else ("#A7F3D0" if hov == "mute" else "#34D399"))

            no_fill = "#7F1D2D" if prs == "stop" else ("#581C26" if hov == "stop" else "#2A1419")
            no_out = "#F87171" if prs == "stop" else ("#991B1B" if hov == "stop" else "#4E1F29")
            canvas.itemconfig(pause_circle, fill=no_fill, outline=no_out)
            no_col = "#FFFFFF" if prs == "stop" else ("#FEE2E2" if hov == "stop" else "#FCA5A5")
            canvas.itemconfig(confirm_no_1, state="normal", fill=no_col)
            canvas.itemconfig(confirm_no_2, state="normal", fill=no_col)
        else:
            canvas.itemconfig(confirm_ok_icon, state="hidden")
            canvas.itemconfig("icon_confirm_no", state="hidden")
            canvas.itemconfig("icon_mic", state="normal")

            # 1. Mic icon (tracks `muted` independently of `paused`)
            if is_muted:
                fill = "#475569" if prs == "mute" else ("#334155" if hov == "mute" else "#232E40")
                out = "#94A3B8" if prs == "mute" else ("#64748B" if hov == "mute" else "#475569")
                canvas.itemconfig(mute_circle, fill=fill, outline=out)
                fg = "#CBD5E1" if hov == "mute" else "#94A3B8"
                canvas.itemconfig(mic_slash, state="normal")
            else:
                fill = "#334155" if prs == "mute" else ("#24334A" if hov == "mute" else "#172030")
                out = "#60A5FA" if prs == "mute" else ("#3B4E6B" if hov == "mute" else "#283548")
                canvas.itemconfig(mute_circle, fill=fill, outline=out)
                fg = "#F8FAFC" if hov == "mute" else "#CBD5E1"
                canvas.itemconfig(mic_slash, state="hidden")
            canvas.itemconfig(mic_head, fill=fg)
            canvas.itemconfig(mic_arc, outline=fg)
            canvas.itemconfig(mic_stem, fill=fg)
            canvas.itemconfig(mic_base, fill=fg)

            # 2. Stop / Play icon (tracks `paused` independently of `muted`)
            if is_paused:
                fill = "#1F6B50" if prs == "stop" else ("#164E3B" if hov == "stop" else "#103227")
                out = "#6EE7B7" if prs == "stop" else ("#34D399" if hov == "stop" else "#1E5E47")
                canvas.itemconfig(pause_circle, fill=fill, outline=out)
                canvas.itemconfig("icon_stop", state="hidden")
                canvas.itemconfig(play_tri, state="normal", fill="#A7F3D0" if prs == "stop" else ("#6EE7B7" if hov == "stop" else "#34D399"), outline="#6EE7B7" if hov == "stop" else "#34D399")
            else:
                fill = "#7F1D2D" if prs == "stop" else ("#581C26" if hov == "stop" else "#2A1419")
                out = "#F87171" if prs == "stop" else ("#991B1B" if hov == "stop" else "#4E1F29")
                canvas.itemconfig(pause_circle, fill=fill, outline=out)
                canvas.itemconfig(play_tri, state="hidden")
                canvas.itemconfig("icon_stop", state="normal")
                sq_col = "#FFFFFF" if prs == "stop" else ("#FEE2E2" if hov == "stop" else "#FCA5A5")
                stop_sq.recolor(fill=sq_col, outline=sq_col)

        # 3. Quit icon
        fill = "#7F1D2D" if prs == "quit" else ("#4C1D24" if hov == "quit" else "#161C27")
        out = "#F87171" if prs == "quit" else ("#7F1D2D" if hov == "quit" else "#273142")
        canvas.itemconfig(quit_circle, fill=fill, outline=out)
        q_col = "#FFFFFF" if prs == "quit" else ("#FEE2E2" if hov == "quit" else "#94A3B8")
        canvas.itemconfig(quit_x1, fill=q_col)
        canvas.itemconfig(quit_x2, fill=q_col)

        render_subtitle()

    # Unified pointer handler: instant 0ms optimistic visual response on press, drag on left body
    drag = {"active": False, "x": 0, "y": 0}

    def on_motion(ev) -> None:
        hit = hit_button(ev.x, ev.y)
        if hit != cur["hover"]:
            cur["hover"] = hit
            canvas.configure(cursor="hand2" if hit else "")
            refresh_icons()

    def on_leave(_ev) -> None:
        if cur["hover"] or cur["pressed"]:
            cur["hover"] = ""
            cur["pressed"] = ""
            canvas.configure(cursor="")
            refresh_icons()

    def on_press(ev) -> None:
        hit = hit_button(ev.x, ev.y)
        if hit:
            cur["pressed"] = hit
            cur["hover"] = hit
            # Instant optimistic feedback + fire command right on click down so non-active clicks feel crisp
            if cur["state"] == "confirm":
                if hit == "mute":
                    apply_state("acting", "已确认，执行中", muted=cur["muted"], paused=cur["paused"])
                    _yield_mac_focus()
                    emit("confirm_approve")
                elif hit == "stop":
                    apply_state("muted" if cur["muted"] else "listening", "已取消", muted=cur["muted"], paused=cur["paused"])
                    _yield_mac_focus()
                    emit("confirm_reject")
                elif hit == "quit":
                    refresh_icons()
                    emit("quit")
                return
            if hit == "mute":
                cur["muted"] = not cur["muted"]
                if not cur["paused"]:
                    apply_state("muted" if cur["muted"] else "listening", "已静音" if cur["muted"] else "随时待命", muted=cur["muted"], paused=cur["paused"])
                else:
                    refresh_icons()
                _yield_mac_focus()
                emit("toggle_mute")
            elif hit == "stop":
                cur["paused"] = not cur["paused"]
                if cur["paused"]:
                    apply_state("paused", "人工接手 · 点 ▶ 继续", muted=cur["muted"], paused=True)
                else:
                    apply_state("muted" if cur["muted"] else "listening", "已静音" if cur["muted"] else "已恢复，请说", muted=cur["muted"], paused=False)
                _yield_mac_focus()
                emit("stop")
            elif hit == "quit":
                refresh_icons()
                emit("quit")
            return
        drag["active"] = True
        drag["x"], drag["y"] = ev.x, ev.y

    def on_drag(ev) -> None:
        if not drag["active"]:
            return
        root.geometry(f"+{root.winfo_x() + ev.x - drag['x']}+{root.winfo_y() + ev.y - drag['y']}")

    def emit_bounds() -> None:
        try:
            if sys.platform == "win32":
                from ctypes import wintypes

                hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
                rc = wintypes.RECT()
                if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    print(
                        json.dumps({"bounds": [int(rc.left), int(rc.top), int(rc.right - rc.left), int(rc.bottom - rc.top)]}),
                        flush=True,
                    )
                    return
            print(json.dumps({"bounds": [int(root.winfo_x()), int(root.winfo_y()), int(w), int(h)]}), flush=True)
        except Exception:
            pass

    def on_release(_ev) -> None:
        was_drag = drag["active"]
        drag["active"] = False
        if was_drag:
            emit_bounds()
        if cur["pressed"]:
            cur["pressed"] = ""
            refresh_icons()

    canvas.bind("<Motion>", on_motion)
    canvas.bind("<Leave>", on_leave)
    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)

    def apply_state(st: str, detail: str, *, muted: bool | None = None, paused: bool | None = None) -> None:
        theme = _THEME.get(st, _THEME["listening"])
        cur["state"] = st
        cur["detail"] = detail
        if muted is not None:
            cur["muted"] = bool(muted)
        elif st == "muted":
            cur["muted"] = True
        elif st == "listening":
            cur["muted"] = False
        if paused is not None:
            cur["paused"] = bool(paused)
        elif st in ("paused", "stopped"):
            cur["paused"] = True
        elif st in ("listening", "thinking", "acting"):
            cur["paused"] = False
        pill.recolor(fill=theme["bg"], outline=theme["border"])
        canvas.itemconfig(title_id, text=theme["label"], fill="#F8FAFC")
        refresh_icons()

    inbox: queue.Queue[dict | None] = queue.Queue()

    def stdin_reader() -> None:
        for raw in sys.stdin:
            try:
                inbox.put(json.loads(raw))
            except Exception:
                continue
        inbox.put(None)

    threading.Thread(target=stdin_reader, daemon=True).start()

    passthrough_state = {"until": 0.0, "active": False}

    def poll_inbox() -> None:
        try:
            while True:
                item = inbox.get_nowait()
                if item is None:
                    root.destroy()
                    return
                if "passthrough_ms" in item:
                    ms = max(50, min(1500, int(item["passthrough_ms"])))
                    passthrough_state["until"] = time.monotonic() + ms / 1000.0
                    if not passthrough_state["active"]:
                        _set_os_click_through(root, True)
                        passthrough_state["active"] = True
                    continue
                apply_state(
                    str(item.get("state", "listening")),
                    str(item.get("detail", "")).strip(),
                    muted=item.get("muted") if "muted" in item else None,
                    paused=item.get("paused") if "paused" in item else None,
                )
        except queue.Empty:
            pass

        if passthrough_state["active"] and time.monotonic() >= passthrough_state["until"]:
            _set_os_click_through(root, False)
            passthrough_state["active"] = False

        root.after(12, poll_inbox)

    def animate() -> None:
        cur["phase"] += 0.24
        ph = cur["phase"]
        st = cur["state"]
        theme = _THEME.get(st, _THEME["listening"])
        accent = theme["accent"]
        glow = theme["glow"]

        if st == "listening":
            canvas.itemconfig(pulse_ring, outline="")
            canvas.itemconfig(core_dot, fill="")
            heights = [
                3.0 + 3.5 * abs(math.sin(ph)),
                3.5 + 5.5 * abs(math.sin(ph + 1.1)),
                3.0 + 3.5 * abs(math.sin(ph + 2.2)),
            ]
            for i, bar in enumerate(wave_bars):
                bx = 21 + i * 5
                hh = heights[i]
                canvas.coords(bar, bx, cy - hh, bx, cy + hh)
                canvas.itemconfig(bar, fill=accent, state="normal")
        elif st in ("thinking", "acting", "confirm"):
            for bar in wave_bars:
                canvas.itemconfig(bar, state="hidden")
            r = 6.0 + 3.2 * (0.5 + 0.5 * math.sin(ph * 1.3))
            canvas.coords(pulse_ring, 26 - r, cy - r, 26 + r, cy + r)
            canvas.itemconfig(pulse_ring, outline=accent if math.sin(ph * 1.3) > -0.2 else glow, width=1.6)
            canvas.coords(core_dot, 22.5, cy - 3.5, 29.5, cy + 3.5)
            canvas.itemconfig(core_dot, fill=accent)
        else:
            for bar in wave_bars:
                canvas.itemconfig(bar, state="hidden")
            canvas.coords(pulse_ring, 19, cy - 7, 33, cy + 7)
            canvas.itemconfig(pulse_ring, outline=glow, width=1.4)
            canvas.coords(core_dot, 22.5, cy - 3.5, 29.5, cy + 3.5)
            canvas.itemconfig(core_dot, fill=accent)

        root.after(45, animate)

    apply_state("listening", "随时待命")
    root.after(120, lambda: (_apply_os_window_flags(root, win_key), emit_bounds()))
    root.after(12, poll_inbox)
    root.after(45, animate)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_hud_process())
