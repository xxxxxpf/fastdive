"""Fast screen capture, adaptive JPEG encoding, and 25Hz ChangeGate settle detection.

Replaces blind time.sleep(1.5) and static-frame spam:
- Only pushes live frames when the desktop actually changes (0 FPS when static)
- After an action runs, polls lightweight 96x60 grayscale thumbnails at 25Hz and
  returns the fresh JPEG as soon as UI finishes moving and stays calm for settle_ms.
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Protocol

THUMB_SIZE = (96, 60)


@dataclass(frozen=True)
class CapturedFrame:
    jpeg: bytes
    width: int
    height: int
    monitor_left: int
    monitor_top: int
    monitor_width: int
    monitor_height: int
    thumb: bytes  # 96*60 raw grayscale bytes for ultra-fast MAD diff
    taken_at: float
    roi: tuple[int, int, int, int] | None = None  # Normalized (x0,y0,x1,y1) if cropped to active window/zoom


def mad_diff(a: bytes | None, b: bytes) -> float:
    """Mean absolute difference (0..255) between two equal-sized grayscale thumbs."""
    if a is None or len(a) != len(b) or not b:
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(b)


def changed_percent(a: bytes | None, b: bytes, pixel_tol: int = 12) -> float:
    """Percentage (0..100) of thumbnail pixels changing by more than pixel_tol.

    Far more sensitive than global MAD for small UI updates (typing, button clicks, menus).
    """
    if a is None or len(a) != len(b) or not b:
        return 100.0
    try:
        import numpy as np

        arr_a = np.frombuffer(a, dtype=np.uint8)
        arr_b = np.frombuffer(b, dtype=np.uint8)
        diff = np.abs(arr_a.astype(np.int16) - arr_b.astype(np.int16))
        return float((diff > pixel_tol).mean() * 100.0)
    except ImportError:
        changed = sum(1 for x, y in zip(a, b) if abs(x - y) > pixel_tol)
        return changed * 100.0 / len(b)


class ScreenSource(Protocol):
    def grab_thumb(self) -> bytes: ...
    def grab(self, marker: tuple[int, int] | None = None) -> CapturedFrame: ...
    def grab_zoom(
        self, cx_norm: int, cy_norm: int, marker: tuple[int, int] | None = None
    ) -> CapturedFrame: ...


class MssScreen:
    """Cross-platform primary-monitor capture via mss + OpenCV (fast path) or Pillow."""

    def __init__(
        self,
        monitor_index: int = 1,
        max_edge: int = 1024,
        max_bytes: int = 100_000,
        show_grid: bool = True,
    ):
        self.monitor_index = monitor_index
        self.max_edge = max_edge
        self.max_bytes = max_bytes
        self.show_grid = show_grid
        self._tls = threading.local()

    def _active_monitor(self, sct) -> dict:
        mons = sct.monitors
        if len(mons) <= 1:
            return mons[0]
        if not (1 <= self.monitor_index < len(mons)):
            self.monitor_index = 1
        return mons[self.monitor_index]

    def list_monitors(self) -> list[dict[str, int]]:
        """Return 1-indexed physical monitor bounds sorted by OS monitor index."""
        sct = self._sct()
        mons = sct.monitors
        if len(mons) <= 1:
            m = mons[0]
            return [{"index": 1, "left": int(m["left"]), "top": int(m["top"]), "width": int(m["width"]), "height": int(m["height"])}]
        return [
            {
                "index": i,
                "left": int(m["left"]),
                "top": int(m["top"]),
                "width": int(m["width"]),
                "height": int(m["height"]),
            }
            for i, m in enumerate(mons[1:], start=1)
        ]

    def monitor_count(self) -> int:
        return len(self.list_monitors())

    def monitor_tag(self) -> str:
        """Return compact multi-monitor tag like '[Screen 2/2 右屏]' (empty on single-monitor setups)."""
        mons = self.list_monitors()
        if len(mons) <= 1:
            return ""
        idx = self.monitor_index if 1 <= self.monitor_index <= len(mons) else 1
        cur = mons[idx - 1]
        xs = sorted(m["left"] for m in mons)
        pos = ""
        if len(mons) == 2 and xs[0] != xs[1]:
            pos = " 左屏" if cur["left"] == xs[0] else " 右屏"
        elif len(mons) >= 3 and xs[0] != xs[-1]:
            pos = " 左屏" if cur["left"] == xs[0] else (" 右屏" if cur["left"] == xs[-1] else " 中屏")
        return f"[Screen {idx}/{len(mons)}{pos}]"

    def follow_active_monitor(self) -> tuple[int, int, bool]:
        """Auto-switch monitor_index to the screen under the mouse cursor (or frontmost window center)."""
        mons = self.list_monitors()
        total = len(mons)
        if total <= 1:
            self.monitor_index = 1
            return 1, 1, False

        pt = _cursor_position()
        if pt is None:
            rect = _frontmost_window_rect()
            if rect is not None:
                pt = (rect[0] + rect[2] * 0.5, rect[1] + rect[3] * 0.5)
        if pt is None:
            return self.monitor_index, total, False

        px, py = pt
        for m in mons:
            if m["left"] <= px < m["left"] + m["width"] and m["top"] <= py < m["top"] + m["height"]:
                changed = self.monitor_index != m["index"]
                self.monitor_index = m["index"]
                return self.monitor_index, total, changed
        return self.monitor_index, total, False

    def switch_monitor(self, target: int | str) -> tuple[int, int, str]:
        """Switch active monitor by 1-based index or direction ('next'/'other'/'primary'/'secondary'/'left'/'right')."""
        mons = self.list_monitors()
        total = len(mons)
        if total <= 1:
            self.monitor_index = 1
            return 1, 1, "当前仅有 1 块显示器"

        cur_idx = self.monitor_index if 1 <= self.monitor_index <= total else 1
        new_idx = cur_idx
        if isinstance(target, int):
            new_idx = max(1, min(total, target))
        else:
            t = str(target).strip().lower()
            if t.isdigit():
                new_idx = max(1, min(total, int(t)))
            elif t in ("primary", "main", "1"):
                new_idx = 1
            elif t in ("secondary", "sub", "2"):
                new_idx = 2 if total >= 2 else 1
            elif t in ("next", "other", "toggle"):
                new_idx = (cur_idx % total) + 1
            elif t == "left":
                by_x = sorted(mons, key=lambda m: (m["left"], m["index"]))
                pos = next(i for i, m in enumerate(by_x) if m["index"] == cur_idx)
                new_idx = by_x[max(0, pos - 1)]["index"]
            elif t == "right":
                by_x = sorted(mons, key=lambda m: (m["left"], m["index"]))
                pos = next(i for i, m in enumerate(by_x) if m["index"] == cur_idx)
                new_idx = by_x[min(len(by_x) - 1, pos + 1)]["index"]

        self.monitor_index = new_idx
        tag = self.monitor_tag()
        return new_idx, total, f"已切换到 {new_idx}/{total} 号屏 {tag}".strip()

    def _sct(self):
        sct = getattr(self._tls, "sct", None)
        if sct is None:
            if sys.platform == "win32":
                try:
                    import ctypes

                    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
                except Exception:
                    try:
                        import ctypes

                        ctypes.windll.user32.SetProcessDPIAware()
                    except Exception:
                        pass
            import mss

            sct = mss.mss()
            self._tls.sct = sct
        return sct

    @staticmethod
    def _overlay_ruler_cv2(
        bgr,
        x0_norm: int = 0,
        y0_norm: int = 0,
        x1_norm: int = 1000,
        y1_norm: int = 1000,
        step_norm: int = 100,
    ) -> None:
        """Draw a subtle global 0..1000 coordinate ruler (works for both full-screen and 3x zoom)."""
        import cv2

        h, w = bgr.shape[:2]
        span_x = max(1, x1_norm - x0_norm)
        span_y = max(1, y1_norm - y0_norm)
        overlay = bgr.copy()
        line_color = (0, 220, 255)

        first_x = ((x0_norm // step_norm) + 1) * step_norm
        first_y = ((y0_norm // step_norm) + 1) * step_norm
        for gx in range(first_x, x1_norm, step_norm):
            x = round(w * (gx - x0_norm) / span_x)
            cv2.line(overlay, (x, 0), (x, h), line_color, 1)
        for gy in range(first_y, y1_norm, step_norm):
            y = round(h * (gy - y0_norm) / span_y)
            cv2.line(overlay, (0, y), (w, y), line_color, 1)
        cv2.addWeighted(overlay, 0.16, bgr, 0.84, 0, dst=bgr)

        for gx in range(first_x, x1_norm, step_norm):
            x = round(w * (gx - x0_norm) / span_x)
            label = str(gx)
            cv2.putText(bgr, label, (x + 2, 13), cv2.FONT_HERSHEY_SIMPLEX, 0.36, (0, 0, 0), 2, cv2.LINE_AA)
            cv2.putText(bgr, label, (x + 2, 13), cv2.FONT_HERSHEY_SIMPLEX, 0.36, (0, 240, 255), 1, cv2.LINE_AA)
        for gy in range(first_y, y1_norm, step_norm):
            y = round(h * (gy - y0_norm) / span_y)
            label = str(gy)
            # Place Y-axis labels on the right edge so they never occlude left-edge
            # Excel row numbers, IDE line numbers, or sidebar icons.
            (tw, _th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.36, 1)
            lx = max(2, w - tw - 4)
            cv2.putText(bgr, label, (lx, y - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.36, (0, 0, 0), 2, cv2.LINE_AA)
            cv2.putText(bgr, label, (lx, y - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.36, (0, 240, 255), 1, cv2.LINE_AA)

    @staticmethod
    def _overlay_marker_cv2(
        bgr,
        marker: tuple[int, int] | None,
        x0_norm: int = 0,
        y0_norm: int = 0,
        x1_norm: int = 1000,
        y1_norm: int = 1000,
    ) -> None:
        """Draw a crisp red crosshair where the previous click landed (closed-loop visual echo)."""
        if marker is None:
            return
        mx, my = marker
        if not (x0_norm <= mx <= x1_norm and y0_norm <= my <= y1_norm):
            return
        import cv2

        h, w = bgr.shape[:2]
        px = round(w * (mx - x0_norm) / max(1, x1_norm - x0_norm))
        py = round(h * (my - y0_norm) / max(1, y1_norm - y0_norm))
        cv2.circle(bgr, (px, py), 9, (0, 0, 255), 2, cv2.LINE_AA)
        cv2.line(bgr, (px - 14, py), (px + 14, py), (0, 0, 255), 1, cv2.LINE_AA)
        cv2.line(bgr, (px, py - 14), (px, py + 14), (0, 0, 255), 1, cv2.LINE_AA)

    def _encode_cv2(self, bgr) -> bytes:
        import cv2

        jpeg = b""
        for quality in (75, 65, 55, 40):
            ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, quality])
            if ok:
                jpeg = buf.tobytes()
                if len(jpeg) <= self.max_bytes:
                    break
        return jpeg

    def grab_thumb(self) -> bytes:
        """Ultra-fast 96x60 grayscale thumbnail only (skips 1024px resize, grid, and JPEG)."""
        sct = self._sct()
        mon = self._active_monitor(sct)
        raw = sct.grab(mon)
        try:
            import cv2
            import numpy as np

            bgra = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))
            gray = cv2.cvtColor(bgra[:, :, :3], cv2.COLOR_BGR2GRAY)
            return cv2.resize(gray, THUMB_SIZE, interpolation=cv2.INTER_AREA).tobytes()
        except ImportError:
            from PIL import Image

            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            return img.convert("L").resize(THUMB_SIZE, Image.Resampling.BILINEAR).tobytes()

    def grab(self, marker: tuple[int, int] | None = None) -> CapturedFrame:
        sct = self._sct()
        mon = self._active_monitor(sct)
        raw = sct.grab(mon)

        try:
            import cv2
            import numpy as np

            bgra = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))
            bgr = bgra[:, :, :3]
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            thumb = cv2.resize(gray, THUMB_SIZE, interpolation=cv2.INTER_AREA).tobytes()

            h, w = bgr.shape[:2]
            long_edge = max(w, h)
            if long_edge > self.max_edge:
                scale = self.max_edge / long_edge
                bgr = cv2.resize(
                    bgr,
                    (max(1, round(w * scale)), max(1, round(h * scale))),
                    interpolation=cv2.INTER_AREA,
                )
            else:
                bgr = bgr.copy()

            if self.show_grid:
                self._overlay_ruler_cv2(bgr)
            self._overlay_marker_cv2(bgr, marker)

            jpeg = self._encode_cv2(bgr)
            out_w, out_h = bgr.shape[1], bgr.shape[0]
        except ImportError:
            from PIL import Image

            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            thumb = img.convert("L").resize(THUMB_SIZE, Image.Resampling.BILINEAR).tobytes()

            w, h = img.size
            long_edge = max(w, h)
            if long_edge > self.max_edge:
                scale = self.max_edge / long_edge
                img = img.resize(
                    (max(1, round(w * scale)), max(1, round(h * scale))),
                    Image.Resampling.BILINEAR,
                )

            jpeg = b""
            for quality in (75, 65, 55, 40):
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality, optimize=False)
                jpeg = buf.getvalue()
                if len(jpeg) <= self.max_bytes:
                    break
            out_w, out_h = img.width, img.height

        return CapturedFrame(
            jpeg=jpeg,
            width=out_w,
            height=out_h,
            monitor_left=int(mon["left"]),
            monitor_top=int(mon["top"]),
            monitor_width=int(mon["width"]),
            monitor_height=int(mon["height"]),
            thumb=thumb,
            taken_at=time.perf_counter(),
        )

    def grab_region(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        marker: tuple[int, int] | None = None,
    ) -> CapturedFrame:
        """Crop normalized [x0..x1, y0..y1] from native high-DPI screen and resize to max_edge with GLOBAL 0..1000 ticks."""
        x0, x1 = max(0, min(999, int(x0))), max(1, min(1000, int(x1)))
        y0, y1 = max(0, min(999, int(y0))), max(1, min(1000, int(y1)))
        if x1 <= x0 + 20 or y1 <= y0 + 20:
            return self.grab(marker=marker)

        sct = self._sct()
        mon = self._active_monitor(sct)
        raw = sct.grab(mon)

        try:
            import cv2
            import numpy as np

            bgra = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))
            bgr = bgra[:, :, :3]
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            thumb = cv2.resize(gray, THUMB_SIZE, interpolation=cv2.INTER_AREA).tobytes()

            h, w = bgr.shape[:2]
            px0, px1 = round(w * x0 / 1000), max(1, round(w * x1 / 1000))
            py0, py1 = round(h * y0 / 1000), max(1, round(h * y1 / 1000))
            crop = bgr[py0:py1, px0:px1].copy()
            ch, cw = crop.shape[:2]
            scale = self.max_edge / max(1, max(cw, ch))
            interp = cv2.INTER_AREA if scale <= 1.0 else cv2.INTER_CUBIC
            zoomed = cv2.resize(
                crop,
                (max(1, round(cw * scale)), max(1, round(ch * scale))),
                interpolation=interp,
            )
            span = max(x1 - x0, y1 - y0)
            step = 25 if span <= 420 else 50
            if self.show_grid:
                self._overlay_ruler_cv2(zoomed, x0, y0, x1, y1, step_norm=step)
            self._overlay_marker_cv2(zoomed, marker, x0, y0, x1, y1)
            jpeg = self._encode_cv2(zoomed)
            out_w, out_h = zoomed.shape[1], zoomed.shape[0]
        except ImportError:
            return self.grab(marker=marker)

        return CapturedFrame(
            jpeg=jpeg,
            width=out_w,
            height=out_h,
            monitor_left=int(mon["left"]),
            monitor_top=int(mon["top"]),
            monitor_width=int(mon["width"]),
            monitor_height=int(mon["height"]),
            thumb=thumb,
            taken_at=time.perf_counter(),
            roi=(x0, y0, x1, y1),
        )

    def grab_zoom(
        self, cx_norm: int, cy_norm: int, marker: tuple[int, int] | None = None
    ) -> CapturedFrame:
        """3x local zoom centered at (cx_norm, cy_norm) with GLOBAL 0..1000 coordinate ruler."""
        half = 170
        x0 = max(0, min(1000 - 2 * half, cx_norm - half))
        y0 = max(0, min(1000 - 2 * half, cy_norm - half))
        return self.grab_region(x0, y0, x0 + 2 * half, y0 + 2 * half, marker=marker)

    def active_window_box(
        self,
        *,
        min_area: float = 0.04,
        max_area: float = 0.62,
        pad_x: int = 45,
        pad_top: int = 40,
        pad_bottom: int = 120,
    ) -> tuple[int, int, int, int] | None:
        """Return padded normalized (x0, y0, x1, y1) if the frontmost window/dialog occupies 4%..62% of screen.

        Generous side/bottom padding keeps dropdown menus and dialog popovers visible inside the crop.
        """
        sct = self._sct()
        mon = self._active_monitor(sct)
        ml, mt, mw, mh = float(mon["left"]), float(mon["top"]), float(mon["width"]), float(mon["height"])
        if mw <= 0 or mh <= 0:
            return None

        rect = _frontmost_window_rect()
        if rect is None:
            return None
        rx, ry, rw, rh = rect
        if rw < 120 or rh < 80:
            return None
        # Ensure the window's center actually belongs to this monitor (multi-monitor safety)
        cx, cy = rx + rw * 0.5, ry + rh * 0.5
        if not (ml <= cx < ml + mw and mt <= cy < mt + mh):
            return None

        x0 = max(0, min(1000, round((rx - ml) * 1000.0 / mw)))
        y0 = max(0, min(1000, round((ry - mt) * 1000.0 / mh)))
        x1 = max(0, min(1000, round((rx + rw - ml) * 1000.0 / mw)))
        y1 = max(0, min(1000, round((ry + rh - mt) * 1000.0 / mh)))
        if x1 <= x0 + 40 or y1 <= y0 + 40:
            return None

        area_ratio = ((x1 - x0) * (y1 - y0)) / 1_000_000.0
        if not (min_area <= area_ratio <= max_area):
            return None
        return (
            max(0, x0 - pad_x),
            max(0, y0 - pad_top),
            min(1000, x1 + pad_x),
            min(1000, y1 + pad_bottom),
        )


def _cursor_position() -> tuple[float, float] | None:
    """Return current global mouse cursor coordinates (x, y) across multi-monitor virtual desktop."""
    if sys.platform == "darwin":
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

            class _CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            cg.CGEventCreate.argtypes = [ctypes.c_void_p]
            cg.CGEventCreate.restype = ctypes.c_void_p
            cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
            cg.CGEventGetLocation.restype = _CGPoint
            cf.CFRelease.argtypes = [ctypes.c_void_p]

            ev = cg.CGEventCreate(None)
            if not ev:
                return None
            try:
                pt = cg.CGEventGetLocation(ev)
                return float(pt.x), float(pt.y)
            finally:
                cf.CFRelease(ev)
        except Exception:
            return None
    elif sys.platform == "win32":
        try:
            from ctypes import wintypes

            pt = wintypes.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                return float(pt.x), float(pt.y)
        except Exception:
            return None
    return None


def _frontmost_window_rect() -> tuple[float, float, float, float] | None:
    """Return (x, y, w, h) of the frontmost active window/dialog in logical screen coordinates."""
    if sys.platform == "darwin":
        try:
            asn = subprocess.run(
                ["lsappinfo", "front"], capture_output=True, text=True, timeout=1.0
            ).stdout.strip()
            if not asn:
                return None
            out = subprocess.run(
                ["lsappinfo", "info", "-only", "pid", asn], capture_output=True, text=True, timeout=1.0
            ).stdout
            pid = 0
            for line in out.splitlines():
                if "pid" in line and "=" in line:
                    rhs = line.split("=", 1)[1].strip().split()[0]
                    if rhs.isdigit():
                        pid = int(rhs)
                        break
            if pid <= 0:
                return None

            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
            cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
            cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
            cf.CFArrayGetCount.restype = ctypes.c_long
            cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
            cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
            cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            cf.CFDictionaryGetValue.restype = ctypes.c_void_p
            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            cf.CFNumberGetValue.restype = ctypes.c_bool
            cf.CFRelease.argtypes = [ctypes.c_void_p]

            class _CGRect(ctypes.Structure):
                _fields_ = [
                    ("x", ctypes.c_double),
                    ("y", ctypes.c_double),
                    ("w", ctypes.c_double),
                    ("h", ctypes.c_double),
                ]

            cg.CGRectMakeWithDictionaryRepresentation.argtypes = [ctypes.c_void_p, ctypes.POINTER(_CGRect)]
            cg.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool

            k_pid = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerPID", 0x08000100)
            k_layer = cf.CFStringCreateWithCString(None, b"kCGWindowLayer", 0x08000100)
            k_bounds = cf.CFStringCreateWithCString(None, b"kCGWindowBounds", 0x08000100)
            arr = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
            try:
                n = cf.CFArrayGetCount(arr) if arr else 0
                for i in range(n):
                    d = cf.CFArrayGetValueAtIndex(arr, i)
                    v_pid = cf.CFDictionaryGetValue(d, k_pid)
                    v_layer = cf.CFDictionaryGetValue(d, k_layer)
                    if not v_pid or not v_layer:
                        continue
                    wpid = ctypes.c_int(0)
                    wlayer = ctypes.c_int(0)
                    cf.CFNumberGetValue(v_pid, 3, ctypes.byref(wpid))
                    cf.CFNumberGetValue(v_layer, 3, ctypes.byref(wlayer))
                    if wpid.value != pid or not (0 <= wlayer.value <= 10):
                        continue
                    v_b = cf.CFDictionaryGetValue(d, k_bounds)
                    rect = _CGRect()
                    if v_b and cg.CGRectMakeWithDictionaryRepresentation(v_b, ctypes.byref(rect)):
                        # Skip thin chrome/toolbar auxiliary strips (e.g. Safari/VS Code 1470x124 top bar)
                        if rect.w >= 200 and rect.h >= 180 and (rect.w / max(1.0, rect.h)) <= 4.2:
                            return (float(rect.x), float(rect.y), float(rect.w), float(rect.h))
            finally:
                if arr:
                    cf.CFRelease(arr)
                cf.CFRelease(k_pid)
                cf.CFRelease(k_layer)
                cf.CFRelease(k_bounds)
        except Exception:
            return None
    elif sys.platform == "win32":
        try:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return None
            rc = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                w, h = rc.right - rc.left, rc.bottom - rc.top
                if w >= 120 and h >= 80:
                    return (float(rc.left), float(rc.top), float(w), float(h))
        except Exception:
            return None
    return None


class ChangeGate:
    """Tracks desktop visual deltas to drive both event-based streaming and fast settle.

    Uses changed_percent (default threshold 0.15% ≈ 9 pixels in 96x60 thumb) so even
    typing a few characters or clicking a small button triggers fast settle without timeout.
    """

    def __init__(self, threshold: float = 0.15):
        self.threshold = threshold
        self.last_pushed_thumb: bytes | None = None

    def should_push(self, frame: CapturedFrame, force: bool = False) -> bool:
        score = changed_percent(self.last_pushed_thumb, frame.thumb)
        if force or score >= self.threshold:
            self.last_pushed_thumb = frame.thumb
            return True
        return False

    async def wait_until_settled(
        self,
        source: ScreenSource,
        baseline_thumb: bytes | None,
        *,
        settle_ms: int = 90,
        timeout_ms: int = 750,
        max_moving_ms: int = 320,
        poll_interval_s: float = 0.02,
        min_wait_s: float = 0.03,
        marker: tuple[int, int] | None = None,
        use_active_window: bool = False,
    ) -> tuple[CapturedFrame, bool, float]:
        """Wait until UI changes from baseline and settles for settle_ms.

        Polls lightweight 96x60 thumbs (~6-10ms, zero JPEG/grid overhead) and encodes only
        ONE final JPEG once settled. Early-exits after max_moving_ms on animated content.
        """
        started = time.perf_counter()
        if min_wait_s > 0:
            await asyncio.sleep(min_wait_s)

        thumb_fn = getattr(source, "grab_thumb", None)
        latest_frame: CapturedFrame | None = None

        async def _poll_thumb() -> bytes:
            nonlocal latest_frame
            if callable(thumb_fn):
                return await asyncio.to_thread(thumb_fn)
            latest_frame = await asyncio.to_thread(source.grab, marker)
            return latest_frame.thumb

        prev_thumb = baseline_thumb
        first_change_at: float | None = None
        calm_since: float | None = None
        deadline = started + timeout_ms / 1000.0
        cur_thumb = await _poll_thumb()

        while True:
            now = time.perf_counter()
            if (
                first_change_at is None
                and baseline_thumb is not None
                and changed_percent(baseline_thumb, cur_thumb) >= self.threshold
            ):
                first_change_at = now

            step_diff = changed_percent(prev_thumb, cur_thumb)
            if first_change_at is not None:
                if step_diff < self.threshold:
                    if calm_since is None:
                        calm_since = now
                    if (now - calm_since) * 1000.0 >= settle_ms:
                        break
                else:
                    calm_since = None
                # Animated page / playing video: don't stall to timeout_ms once response is visible
                if (now - first_change_at) * 1000.0 >= max_moving_ms:
                    break

            prev_thumb = cur_thumb
            if now >= deadline:
                break

            await asyncio.sleep(poll_interval_s)
            cur_thumb = await _poll_thumb()

        changed = first_change_at is not None or (
            baseline_thumb is not None and changed_percent(baseline_thumb, cur_thumb) >= self.threshold
        )
        if latest_frame is None or callable(thumb_fn):
            box = None
            if changed and use_active_window:
                box_fn = getattr(source, "active_window_box", None)
                reg_fn = getattr(source, "grab_region", None)
                if callable(box_fn) and callable(reg_fn):
                    box = await asyncio.to_thread(box_fn)
            if box is not None:
                latest_frame = await asyncio.to_thread(source.grab_region, *box, marker)
            else:
                latest_frame = await asyncio.to_thread(source.grab, marker)
        self.last_pushed_thumb = latest_frame.thumb
        changed = changed or (
            baseline_thumb is not None and changed_percent(baseline_thumb, latest_frame.thumb) >= self.threshold
        )
        return latest_frame, changed, (time.perf_counter() - started) * 1000.0
