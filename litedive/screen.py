"""Fast screen capture, adaptive JPEG encoding, and 25Hz ChangeGate settle detection.

Replaces blind time.sleep(1.5) and static-frame spam:
- Only pushes live frames when the desktop actually changes (0 FPS when static)
- After an action runs, polls lightweight 96x60 grayscale thumbnails at 25Hz and
  returns the fresh JPEG as soon as UI finishes moving and stays calm for settle_ms.
"""

from __future__ import annotations

import asyncio
import atexit
import ctypes
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
from PIL import Image, ImageDraw, JpegImagePlugin  # noqa: F401 (also ensures PyInstaller bundles Pillow & JPEG codec)

THUMB_SIZE = (640, 400)
_LEGACY_THUMB_SIZE = (96, 60)


def _infer_thumb_shape(buf_len: int) -> tuple[int, int] | None:
    """Return (width, height) for a grayscale thumb buffer (supports current 640x400 and legacy 96x60)."""
    if buf_len == THUMB_SIZE[0] * THUMB_SIZE[1]:
        return THUMB_SIZE
    if buf_len == _LEGACY_THUMB_SIZE[0] * _LEGACY_THUMB_SIZE[1]:
        return _LEGACY_THUMB_SIZE
    return None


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


def local_changed(
    a: bytes | None,
    b: bytes,
    center_xy: tuple[int, int] | None,
    *,
    radius_norm: int = 50,
    pixel_tol: int = 16,
    min_connected_px: int = 6,
) -> bool:
    """Detect fine-grained local UI edits near `center_xy` (e.g. single-digit input, checkbox, focus ring).

    Runs 100% locally on the 640x400 grayscale thumb (~0.18ms) and requires both 4-neighbor connectivity
    and >=2px horizontal+vertical span so 1px blinking text cursors and distant clock ticks are ignored.
    """
    if a is None or center_xy is None or len(a) != len(b):
        return False
    shape = _infer_thumb_shape(len(a))
    if shape is None:
        return False
    tw, th = shape
    cx = max(0, min(tw - 1, round(int(center_xy[0]) * (tw - 1) / 1000.0)))
    cy = max(0, min(th - 1, round(int(center_xy[1]) * (th - 1) / 1000.0)))
    rx = max(4, round(radius_norm * tw / 1000.0))
    ry = max(4, round(radius_norm * th / 1000.0))
    x0, x1 = max(0, cx - rx), min(tw, cx + rx + 1)
    y0, y1 = max(0, cy - ry), min(th, cy + ry + 1)
    if x1 <= x0 + 2 or y1 <= y0 + 2:
        return False
    try:
        import numpy as np

        pa = np.frombuffer(a, dtype=np.uint8).reshape((th, tw))[y0:y1, x0:x1].astype(np.int16)
        pb = np.frombuffer(b, dtype=np.uint8).reshape((th, tw))[y0:y1, x0:x1].astype(np.int16)
        mask = np.abs(pa - pb) > pixel_tol
        if not mask.any():
            return False
        nbr = np.zeros_like(mask, dtype=np.uint8)
        nbr[1:, :] += mask[:-1, :]
        nbr[:-1, :] += mask[1:, :]
        nbr[:, 1:] += mask[:, :-1]
        nbr[:, :-1] += mask[:, 1:]
        clean = mask & (nbr >= 1)
        ys, xs = np.nonzero(clean)
        min_px = max(2, round(min_connected_px * (tw / float(THUMB_SIZE[0]))))
        if xs.size < min_px:
            return False
        span_x = int(xs.max() - xs.min() + 1)
        span_y = int(ys.max() - ys.min() + 1)
        return span_x >= 2 and span_y >= 2
    except ImportError:
        return False


def changed_region_box(
    a: bytes | None,
    b: bytes,
    *,
    click_xy: tuple[int, int] | None = None,
    pixel_tol: int = 14,
    min_box_area: float = 0.02,
    max_box_area: float = 0.45,
    min_fill_ratio: float = 0.25,
    max_click_dist: int = 160,
    pad: int = 35,
) -> tuple[int, int, int, int] | None:
    """Return padded normalized (x0, y0, x1, y1) if a click opened a compact local popup/dropdown/menu.

    Runs locally in <0.5ms on grayscale thumbs; returns None for full-page navigations, tiny single-cell
    changes (handled by Micro-Change Auto-Zoom), or scattered noise.
    """
    if a is None or len(a) != len(b):
        return None
    shape = _infer_thumb_shape(len(a))
    if shape is None:
        return None
    tw, th = shape
    try:
        import numpy as np

        arr_a = np.frombuffer(a, dtype=np.uint8).reshape((th, tw)).astype(np.int16)
        arr_b = np.frombuffer(b, dtype=np.uint8).reshape((th, tw)).astype(np.int16)
        mask = np.abs(arr_a - arr_b) > pixel_tol
        if not mask.any():
            return None
        # Strip isolated 1px flicker (blinking cursor / clock tick) by requiring >=1 changed 4-neighbor
        nbr = np.zeros_like(mask, dtype=np.uint8)
        nbr[1:, :] += mask[:-1, :]
        nbr[:-1, :] += mask[1:, :]
        nbr[:, 1:] += mask[:, :-1]
        nbr[:, :-1] += mask[:, 1:]
        clean = mask & (nbr >= 1)
        ys, xs = np.nonzero(clean)
        min_px = max(16, int(16 * (tw * th) / 5760))
        if xs.size < min_px:
            return None

        x0 = int(xs.min() * 1000 // tw)
        x1 = min(1000, int((xs.max() + 1) * 1000 // tw))
        y0 = int(ys.min() * 1000 // th)
        y1 = min(1000, int((ys.max() + 1) * 1000 // th))
        bw, bh = x1 - x0, y1 - y0
        if bw < 90 or bh < 90:
            return None
        box_area = (bw * bh) / 1_000_000.0
        if not (min_box_area <= box_area <= max_box_area):
            return None
        changed_frac = float(clean.mean())
        if (changed_frac / max(1e-6, box_area)) < min_fill_ratio:
            return None

        if click_xy is not None:
            cx, cy = int(click_xy[0]), int(click_xy[1])
            dx = max(0, x0 - cx, cx - x1)
            dy = max(0, y0 - cy, cy - y1)
            if dx > max_click_dist or dy > max_click_dist:
                return None

        px0, py0 = max(0, x0 - pad), max(0, y0 - pad)
        px1, py1 = min(1000, x1 + pad), min(1000, y1 + pad)
        # Keep minimum span >= 260 so narrow menus aren't over-stretched
        if (px1 - px0) < 260:
            mid = (px0 + px1) // 2
            px0 = max(0, min(740, mid - 130))
            px1 = px0 + 260
        if (py1 - py0) < 260:
            mid = (py0 + py1) // 2
            py0 = max(0, min(740, mid - 130))
            py1 = py0 + 260
        if ((px1 - px0) * (py1 - py0)) / 1_000_000.0 > 0.56:
            return None
        return (px0, py0, px1, py1)
    except ImportError:
        return None


class ScreenSource(Protocol):
    def grab_thumb(self) -> bytes: ...
    def grab(self, marker: tuple[int, int] | None = None) -> CapturedFrame: ...
    def grab_zoom(
        self, cx_norm: int, cy_norm: int, marker: tuple[int, int] | None = None
    ) -> CapturedFrame: ...


class _CaptureBackend(Protocol):
    name: str
    def list_monitors(self) -> list[dict[str, Any]]: ...
    def grab_bgr(self, monitor_index: int) -> tuple[Any, dict[str, Any], int]: ...
    def close(self) -> None: ...


_MAC_SCK_HANDLER_CLS: Any = None


def _get_mac_sck_handler_cls() -> Any:
    """Create and cache the PyObjC SCStreamOutput + SCStreamDelegate handler class once per process.

    Zero-copy callback: stores only the latest CMSampleBuffer reference (<0.02ms, 0% CPU while idle
    or playing video) and defers pixel lock + resize/color conversion until grab/grab_thumb is called.
    """
    global _MAC_SCK_HANDLER_CLS
    if _MAC_SCK_HANDLER_CLS is not None:
        return _MAC_SCK_HANDLER_CLS

    import CoreMedia
    import objc
    from Foundation import NSObject
    from ScreenCaptureKit import SCStreamOutputTypeScreen

    SCStreamOutput = objc.protocolNamed("SCStreamOutput")
    SCStreamDelegate = objc.protocolNamed("SCStreamDelegate")

    class _LiteDiveSCKHandler(NSObject, protocols=[SCStreamOutput, SCStreamDelegate]):
        def init(self):
            self = objc.super(_LiteDiveSCKHandler, self).init()
            if self is None:
                return None
            self.lock = threading.Lock()
            self.latest_sample = None
            self.latest_bgr = None
            self.latest_bgr_seq = -1
            self.seq = 0
            self.stopped = False
            self.last_error = None
            self.first_ev = threading.Event()
            return self

        def stream_didOutputSampleBuffer_ofType_(self, _stream, sample_buf, sample_type):
            if sample_type != SCStreamOutputTypeScreen:
                return
            with objc.autorelease_pool():
                if not CoreMedia.CMSampleBufferDataIsReady(sample_buf):
                    return
                if CoreMedia.CMSampleBufferGetImageBuffer(sample_buf) is None:
                    return
                with self.lock:
                    self.latest_sample = sample_buf
                    self.seq += 1
                self.first_ev.set()

        def stream_didStopWithError_(self, _stream, error):
            with self.lock:
                self.stopped = True
                self.last_error = str(error) if error is not None else "stream stopped"

    _MAC_SCK_HANDLER_CLS = _LiteDiveSCKHandler
    return _MAC_SCK_HANDLER_CLS


class _MacSCKBackend:
    """macOS native GPU capture via ScreenCaptureKit (lazy zero-copy decode, 0% CPU when idle)."""

    name = "ScreenCaptureKit"

    def __init__(self, target_fps: int = 30):
        self._target_fps = max(10, min(60, int(target_fps)))
        self._lock = threading.Lock()
        self._displays: list[tuple[dict[str, Any], Any]] = []
        self._displays_ts: float = 0.0
        self._active_display_id: int | None = None
        self._stream: Any = None
        self._handler: Any = None
        self._filter: Any = None
        self._config: Any = None
        self._closed = False

    def _refresh_displays(self, *, force: bool = False) -> list[tuple[dict[str, Any], Any]]:
        now = time.monotonic()
        if not force and self._displays and (now - self._displays_ts) < 2.0:
            return self._displays

        import objc
        from ScreenCaptureKit import SCShareableContent

        with objc.autorelease_pool():
            ev = threading.Event()
            box: dict[str, Any] = {}

            def _on_content(content, error):
                box["content"] = content
                box["error"] = error
                ev.set()

            SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                False, True, _on_content
            )
            if not ev.wait(5.0):
                raise RuntimeError("ScreenCaptureKit 获取显示器列表超时，请检查屏幕录制权限。")
            if box.get("error") is not None:
                raise RuntimeError(f"ScreenCaptureKit 初始化失败: {box['error']}")
            content = box.get("content")
            raw_displays = list(content.displays()) if content is not None else []
            if not raw_displays:
                raise RuntimeError("ScreenCaptureKit 未检测到可用显示器。")

            parsed: list[tuple[dict[str, Any], Any]] = []
            for d in raw_displays:
                fr = d.frame()
                left = int(round(float(fr.origin.x)))
                top = int(round(float(fr.origin.y)))
                w = int(round(float(fr.size.width))) or int(d.width())
                h = int(round(float(fr.size.height))) or int(d.height())
                did = int(d.displayID())
                parsed.append(
                    (
                        {
                            "left": left,
                            "top": top,
                            "width": w,
                            "height": h,
                            "display_id": did,
                            "is_primary": (left == 0 and top == 0),
                        },
                        d,
                    )
                )

            parsed.sort(key=lambda item: (0 if item[0]["is_primary"] else 1, item[0]["left"], item[0]["top"], item[0]["display_id"]))
            for idx, (meta, _disp) in enumerate(parsed, start=1):
                meta["index"] = idx
            self._displays = parsed
            self._displays_ts = now
            return self._displays

    def list_monitors(self) -> list[dict[str, Any]]:
        with self._lock:
            items = self._refresh_displays()
            return [
                {
                    "index": int(m["index"]),
                    "left": int(m["left"]),
                    "top": int(m["top"]),
                    "width": int(m["width"]),
                    "height": int(m["height"]),
                }
                for m, _ in items
            ]

    def _stop_stream_locked(self) -> None:
        stream = self._stream
        handler = self._handler
        self._stream = None
        self._handler = None
        self._filter = None
        self._config = None
        self._active_display_id = None
        if handler is not None:
            try:
                with handler.lock:
                    handler.latest_sample = None
                    handler.latest_bgr = None
            except Exception:
                pass
        if stream is None:
            return
        try:
            import objc

            with objc.autorelease_pool():
                ev = threading.Event()

                def _on_stop(_err):
                    ev.set()

                stream.stopCaptureWithCompletionHandler_(_on_stop)
                ev.wait(2.0)
        except Exception:
            pass

    def _ensure_stream_locked(self, meta: dict[str, Any], disp: Any) -> Any:
        did = int(meta["display_id"])
        if (
            self._stream is not None
            and self._handler is not None
            and self._active_display_id == did
            and not self._handler.stopped
        ):
            return self._handler

        self._stop_stream_locked()

        import CoreMedia
        import objc
        import Quartz
        from ScreenCaptureKit import (
            SCContentFilter,
            SCStream,
            SCStreamConfiguration,
            SCStreamOutputTypeScreen,
        )

        with objc.autorelease_pool():
            handler_cls = _get_mac_sck_handler_cls()
            handler = handler_cls.alloc().init()
            flt = SCContentFilter.alloc().initWithDisplay_excludingWindows_(disp, [])
            cfg = SCStreamConfiguration.alloc().init()
            cfg.setWidth_(max(1, int(meta["width"])))
            cfg.setHeight_(max(1, int(meta["height"])))
            cfg.setMinimumFrameInterval_(CoreMedia.CMTimeMake(1, self._target_fps))
            cfg.setPixelFormat_(Quartz.kCVPixelFormatType_32BGRA)
            cfg.setQueueDepth_(5)
            cfg.setShowsCursor_(False)

            stream = SCStream.alloc().initWithFilter_configuration_delegate_(flt, cfg, handler)
            ok, err = stream.addStreamOutput_type_sampleHandlerQueue_error_(
                handler, SCStreamOutputTypeScreen, None, None
            )
            if not ok:
                raise RuntimeError(f"ScreenCaptureKit 注册输出失败: {err}")

            start_ev = threading.Event()
            start_err: list[Any] = []

            def _on_start(error):
                if error is not None:
                    start_err.append(error)
                start_ev.set()

            stream.startCaptureWithCompletionHandler_(_on_start)
            if not start_ev.wait(5.0):
                raise RuntimeError("ScreenCaptureKit 启动采流超时，请确认已开启屏幕录制权限。")
            if start_err:
                raise RuntimeError(f"ScreenCaptureKit 启动采流失败: {start_err[0]}")

            self._stream = stream
            self._handler = handler
            self._filter = flt
            self._config = cfg
            self._active_display_id = did
            return handler

    def _acquire_handler_and_meta(self, monitor_index: int) -> tuple[Any, dict[str, Any]]:
        with self._lock:
            if self._closed:
                raise RuntimeError("ScreenCaptureKit 采集后端已关闭。")
            items = self._refresh_displays()
            idx = monitor_index if 1 <= monitor_index <= len(items) else 1
            meta, disp = items[idx - 1]
            handler = self._ensure_stream_locked(meta, disp)

        if not handler.first_ev.wait(3.0):
            # Retry once with a fresh display query (e.g. display woke from sleep)
            with self._lock:
                self._stop_stream_locked()
                items = self._refresh_displays(force=True)
                idx = monitor_index if 1 <= monitor_index <= len(items) else 1
                meta, disp = items[idx - 1]
                handler = self._ensure_stream_locked(meta, disp)
            if not handler.first_ev.wait(3.0):
                raise RuntimeError("ScreenCaptureKit 未收到屏幕帧，请检查屏幕录制权限。")
        return handler, dict(meta)

    def latest_seq_hint(self, monitor_index: int) -> tuple[int, int] | None:
        """Fast O(1) sequence check without locking the GPU pixel buffer."""
        with self._lock:
            if self._closed or self._handler is None or self._handler.stopped or not self._displays:
                return None
            idx = monitor_index if 1 <= monitor_index <= len(self._displays) else 1
            meta, _disp = self._displays[idx - 1]
            if int(meta["display_id"]) != self._active_display_id:
                return None
            handler = self._handler
        with handler.lock:
            if handler.latest_sample is None:
                return None
            return int(meta["index"]), int(handler.seq)

    def with_latest_bgra(self, monitor_index: int, fn: Any) -> Any:
        """Lock latest GPU CVPixelBuffer once and run `fn(bgra_view, meta, seq)` with zero full-frame copy."""
        import CoreMedia
        import numpy as np
        import objc
        import Quartz

        handler, meta = self._acquire_handler_and_meta(monitor_index)
        with objc.autorelease_pool():
            with handler.lock:
                sample_buf = handler.latest_sample
                seq = int(handler.seq)
            if sample_buf is None:
                raise RuntimeError("ScreenCaptureKit 缓冲为空。")
            pb = CoreMedia.CMSampleBufferGetImageBuffer(sample_buf)
            if pb is None:
                raise RuntimeError("ScreenCaptureKit 帧图像为空。")
            Quartz.CVPixelBufferLockBaseAddress(pb, Quartz.kCVPixelBufferLock_ReadOnly)
            try:
                addr = Quartz.CVPixelBufferGetBaseAddress(pb)
                w = int(Quartz.CVPixelBufferGetWidth(pb))
                h = int(Quartz.CVPixelBufferGetHeight(pb))
                bpr = int(Quartz.CVPixelBufferGetBytesPerRow(pb))
                if not addr or w <= 0 or h <= 0 or bpr < w * 4:
                    raise RuntimeError("ScreenCaptureKit 像素缓冲无效。")
                if hasattr(addr, "as_buffer"):
                    buf = addr.as_buffer(h * bpr)
                else:
                    buf = (ctypes.c_char * (h * bpr)).from_address(int(addr))
                bgra = np.frombuffer(buf, dtype=np.uint8).reshape((h, bpr // 4, 4))[:, :w, :]
                return fn(bgra, meta, seq)
            finally:
                Quartz.CVPixelBufferUnlockBaseAddress(pb, Quartz.kCVPixelBufferLock_ReadOnly)

    def grab_bgr(self, monitor_index: int) -> tuple[Any, dict[str, Any], int]:
        handler, meta = self._acquire_handler_and_meta(monitor_index)
        with handler.lock:
            if handler.latest_bgr is not None and handler.latest_bgr_seq == handler.seq:
                return handler.latest_bgr, meta, int(handler.seq)

        def _convert(bgra, m, seq):
            bgr = np.ascontiguousarray(bgra[:, :, :3])
            with handler.lock:
                handler.latest_bgr = bgr
                handler.latest_bgr_seq = seq
            return bgr, m, seq

        return self.with_latest_bgra(monitor_index, _convert)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop_stream_locked()


class _WinDXGIBackend:
    """Windows native GPU capture via DXGI Desktop Duplication (dxcam, 1-4ms changed / <0.5ms static)."""

    name = "DXGI/dxcam"

    def __init__(self):
        self._lock = threading.Lock()
        self._dpi_ready = False
        self._monitors: list[dict[str, Any]] = []
        self._monitors_ts: float = 0.0
        self._cameras: dict[int, Any] = {}
        self._latest: dict[int, tuple[Any, int]] = {}
        self._closed = False

    def _ensure_dpi_aware(self) -> None:
        if self._dpi_ready:
            return
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
        self._dpi_ready = True

    def _refresh_monitors(self, *, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force and self._monitors and (now - self._monitors_ts) < 2.0:
            return self._monitors

        self._ensure_dpi_aware()
        from ctypes import wintypes

        class _MONITORINFOEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

        user32 = ctypes.windll.user32
        found: list[dict[str, Any]] = []
        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _cb(hmon, _hdc, _lprect, _lparam):
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                rc = info.rcMonitor
                found.append(
                    {
                        "left": int(rc.left),
                        "top": int(rc.top),
                        "width": int(rc.right - rc.left),
                        "height": int(rc.bottom - rc.top),
                        "is_primary": bool(info.dwFlags & 1),
                        "device_name": str(info.szDevice),
                    }
                )
            return True

        user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
        if not found:
            w = int(user32.GetSystemMetrics(0)) or 1920
            h = int(user32.GetSystemMetrics(1)) or 1080
            found.append(
                {"left": 0, "top": 0, "width": w, "height": h, "is_primary": True, "device_name": r"\\.\DISPLAY1"}
            )

        found.sort(key=lambda m: (0 if m["is_primary"] else 1, m["left"], m["top"], m["device_name"]))
        for idx, m in enumerate(found, start=1):
            m["index"] = idx
        self._monitors = found
        self._monitors_ts = now
        return self._monitors

    def list_monitors(self) -> list[dict[str, Any]]:
        with self._lock:
            items = self._refresh_monitors()
            return [
                {
                    "index": int(m["index"]),
                    "left": int(m["left"]),
                    "top": int(m["top"]),
                    "width": int(m["width"]),
                    "height": int(m["height"]),
                }
                for m in items
            ]

    @staticmethod
    def _resolve_dxcam_pair(dxcam_mod: Any, mon: dict[str, Any]) -> tuple[int, int]:
        """Match Win32 monitor geometry/device name to dxcam (device_idx, output_idx)."""
        dev_name = str(mon.get("device_name") or "").lower()
        target_box = (
            int(mon["left"]),
            int(mon["top"]),
            int(mon["left"]) + int(mon["width"]),
            int(mon["top"]) + int(mon["height"]),
        )
        factory = getattr(dxcam_mod, "_factory", None)
        outputs_by_dev = getattr(factory, "outputs", None)
        if isinstance(outputs_by_dev, (list, tuple)):
            # Pass 1: exact device name match (e.g. \\.\DISPLAY1)
            for d_idx, outputs in enumerate(outputs_by_dev):
                for o_idx, out in enumerate(outputs):
                    name = str(getattr(out, "devicename", "") or "").lower()
                    if dev_name and name == dev_name:
                        return d_idx, o_idx
            # Pass 2: exact desktop rectangle match
            for d_idx, outputs in enumerate(outputs_by_dev):
                for o_idx, out in enumerate(outputs):
                    desc = getattr(out, "desc", None)
                    coords = getattr(desc, "DesktopCoordinates", None)
                    if coords is not None:
                        box = (int(coords.left), int(coords.top), int(coords.right), int(coords.bottom))
                        if box == target_box:
                            return d_idx, o_idx
        return 0, max(0, int(mon.get("index", 1)) - 1)

    def _create_camera_locked(self, mon: dict[str, Any]) -> Any:
        import dxcam

        idx = int(mon["index"])
        old = self._cameras.pop(idx, None)
        if old is not None:
            try:
                old.release()
            except Exception:
                pass
        dev_idx, out_idx = self._resolve_dxcam_pair(dxcam, mon)
        cam = dxcam.create(device_idx=dev_idx, output_idx=out_idx, output_color="BGR")
        if cam is None:
            raise RuntimeError(f"DXGI (dxcam) 无法创建显示器 {idx} 的采集实例。")
        self._cameras[idx] = cam
        return cam

    def grab_bgr(self, monitor_index: int) -> tuple[Any, dict[str, Any], int]:
        with self._lock:
            if self._closed:
                raise RuntimeError("DXGI 采集后端已关闭。")
            mons = self._refresh_monitors()
            idx = monitor_index if 1 <= monitor_index <= len(mons) else 1
            mon = mons[idx - 1]
            cam = self._cameras.get(idx)
            if cam is None:
                cam = self._create_camera_locked(mon)

            frame = None
            for attempt in range(2):
                try:
                    frame = cam.grab()
                    break
                except Exception:
                    if attempt == 1:
                        raise
                    # Self-heal after UAC / lock screen / display mode change (DXGI_ERROR_ACCESS_LOST)
                    cam = self._create_camera_locked(mon)

            if frame is not None:
                prev_seq = self._latest[idx][1] if idx in self._latest else 0
                seq = prev_seq + 1
                self._latest[idx] = (frame, seq)
                return frame, dict(mon), seq

            if idx in self._latest:
                cached_bgr, cached_seq = self._latest[idx]
                return cached_bgr, dict(mon), cached_seq

            # Very first grab on a 100% frozen static desktop: retry briefly then force one frame
            for _ in range(8):
                time.sleep(0.005)
                frame = cam.grab()
                if frame is not None:
                    self._latest[idx] = (frame, 1)
                    return frame, dict(mon), 1

            try:
                cam.start(target_fps=60, video_mode=True)
                frame = cam.get_latest_frame()
            finally:
                try:
                    cam.stop()
                except Exception:
                    pass
            if frame is None:
                raise RuntimeError("DXGI (dxcam) 未能获取首帧画面。")
            self._latest[idx] = (frame, 1)
            return frame, dict(mon), 1

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for cam in list(self._cameras.values()):
                try:
                    cam.stop()
                except Exception:
                    pass
                try:
                    cam.release()
                except Exception:
                    pass
            self._cameras.clear()
            self._latest.clear()


def _make_native_backend() -> _CaptureBackend:
    if sys.platform == "darwin":
        return _MacSCKBackend()
    if sys.platform == "win32":
        return _WinDXGIBackend()
    raise RuntimeError(f"当前平台 {sys.platform} 暂不支持原生 GPU 截屏后端（仅支持 macOS ScreenCaptureKit 与 Windows DXGI）。")


class NativeScreen:
    """Cross-platform native GPU screen capture (macOS ScreenCaptureKit / Windows DXGI dxcam)."""

    def __init__(
        self,
        monitor_index: int = 1,
        max_edge: int = 1024,
        max_bytes: int = 100_000,
        show_grid: bool = True,
        backend: _CaptureBackend | None = None,
    ):
        self.monitor_index = monitor_index
        self.max_edge = max_edge
        self.max_bytes = max_bytes
        self.show_grid = show_grid
        self._backend: _CaptureBackend = backend if backend is not None else _make_native_backend()
        self._thumb_lock = threading.Lock()
        self._thumb_cache: bytes | None = None
        self._thumb_seq: int = -1
        self._thumb_mon: int = -1
        atexit.register(self.close)

    @property
    def backend_name(self) -> str:
        return getattr(self._backend, "name", type(self._backend).__name__)

    def close(self) -> None:
        try:
            self._backend.close()
        except Exception:
            pass

    def _active_monitor(self) -> dict[str, Any]:
        mons = self.list_monitors()
        if not mons:
            return {"index": 1, "left": 0, "top": 0, "width": 1920, "height": 1080}
        if not (1 <= self.monitor_index <= len(mons)):
            self.monitor_index = 1
        return mons[self.monitor_index - 1]

    def list_monitors(self) -> list[dict[str, int]]:
        """Return 1-indexed monitor bounds (primary monitor first)."""
        return [
            {
                "index": int(m["index"]),
                "left": int(m["left"]),
                "top": int(m["top"]),
                "width": int(m["width"]),
                "height": int(m["height"]),
            }
            for m in self._backend.list_monitors()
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

    def _compute_or_get_thumb(self, img: Any, mon_idx: int, seq: int, *, is_bgra: bool = False) -> bytes:
        with self._thumb_lock:
            if self._thumb_cache is not None and self._thumb_seq == seq and self._thumb_mon == mon_idx:
                return self._thumb_cache
        # Pure-NumPy strided subsample (~0.1ms on Retina 3024x1964 without copying full frame)
        h, w = img.shape[:2]
        ys = np.linspace(0, max(0, h - 1), THUMB_SIZE[1], dtype=np.intp)
        xs = np.linspace(0, max(0, w - 1), THUMB_SIZE[0], dtype=np.intp)
        patch = img[np.ix_(ys, xs)]
        # Rec.601 luma from BGR/BGRA channels: (29*B + 150*G + 77*R) >> 8
        gray = (
            (
                patch[:, :, 0].astype(np.uint16) * 29
                + patch[:, :, 1].astype(np.uint16) * 150
                + patch[:, :, 2].astype(np.uint16) * 77
            )
            >> 8
        ).astype(np.uint8)
        thumb = gray.tobytes()
        with self._thumb_lock:
            self._thumb_cache = thumb
            self._thumb_seq = seq
            self._thumb_mon = mon_idx
        return thumb

    @staticmethod
    def _array_to_resized_rgb_pil(
        arr: Any,
        tw: int,
        th: int,
        *,
        is_bgra: bool = False,
        upscale: bool = False,
    ) -> Any:
        """Convert BGR/BGRA numpy buffer to resized RGB PIL.Image with fast pre-striding."""
        from PIL import Image

        h, w = arr.shape[:2]
        src = arr
        # Fast 2x integer pre-stride on HiDPI/Retina displays when downscaling >=2x
        if not upscale and w >= tw * 2 and h >= th * 2:
            src = src[::2, ::2, :]
            h, w = src.shape[:2]

        if is_bgra:
            if src.ndim == 3 and src.shape[2] == 4 and src.flags["C_CONTIGUOUS"]:
                img = Image.frombuffer("RGB", (w, h), src, "raw", "BGRX", 0, 1)
            else:
                rgb_arr = np.ascontiguousarray(src[:, :, 2::-1])
                img = Image.fromarray(rgb_arr, mode="RGB")
        else:
            if src.ndim == 3 and src.shape[2] == 3 and src.flags["C_CONTIGUOUS"]:
                img = Image.frombuffer("RGB", (w, h), src, "raw", "BGR", 0, 1)
            else:
                rgb_arr = np.ascontiguousarray(src[:, :, ::-1])
                img = Image.fromarray(rgb_arr, mode="RGB")

        if w == tw and h == th:
            return img.copy()
        if upscale:
            return img.resize((tw, th), resample=Image.Resampling.BICUBIC)
        return img.resize((tw, th), resample=Image.Resampling.BILINEAR, reducing_gap=2.0)

    @staticmethod
    def _overlay_ruler_pil(
        rgb_img: Any,
        x0_norm: int = 0,
        y0_norm: int = 0,
        x1_norm: int = 1000,
        y1_norm: int = 1000,
        step_norm: int = 100,
    ) -> Any:
        """Draw a subtle global 0..1000 coordinate ruler (works for both full-screen and 3x zoom)."""
        from PIL import Image, ImageDraw

        w, h = rgb_img.size
        span_x = max(1, x1_norm - x0_norm)
        span_y = max(1, y1_norm - y0_norm)
        overlay = rgb_img.copy()
        draw_ov = ImageDraw.Draw(overlay)
        line_color = (255, 220, 0)  # RGB yellow-cyan highlight matching original BGR (0,220,255)

        first_x = ((x0_norm // step_norm) + 1) * step_norm
        first_y = ((y0_norm // step_norm) + 1) * step_norm
        for gx in range(first_x, x1_norm, step_norm):
            x = round(w * (gx - x0_norm) / span_x)
            draw_ov.line([(x, 0), (x, h)], fill=line_color, width=1)
        for gy in range(first_y, y1_norm, step_norm):
            y = round(h * (gy - y0_norm) / span_y)
            draw_ov.line([(0, y), (w, y)], fill=line_color, width=1)
        blended = Image.blend(rgb_img, overlay, alpha=0.16)

        draw = ImageDraw.Draw(blended)
        text_color = (255, 240, 0)
        for gx in range(first_x, x1_norm, step_norm):
            x = round(w * (gx - x0_norm) / span_x)
            draw.text((x + 2, 2), str(gx), fill=text_color, stroke_width=1, stroke_fill=(0, 0, 0))
        for gy in range(first_y, y1_norm, step_norm):
            y = round(h * (gy - y0_norm) / span_y)
            label = str(gy)
            bbox = draw.textbbox((0, 0), label)
            tw = max(12, bbox[2] - bbox[0])
            lx = max(2, w - tw - 4)
            draw.text((lx, max(0, y - 12)), label, fill=text_color, stroke_width=1, stroke_fill=(0, 0, 0))
        return blended

    @staticmethod
    def _overlay_marker_pil(
        rgb_img: Any,
        marker: tuple[int, int] | None,
        x0_norm: int = 0,
        y0_norm: int = 0,
        x1_norm: int = 1000,
        y1_norm: int = 1000,
    ) -> None:
        """Draw a crisp ring-free 2px small red crosshair (17x17px, survives JPEG 4:2:0 & 32px ViT patches)."""
        if marker is None:
            return
        mx, my = marker
        if not (x0_norm <= mx <= x1_norm and y0_norm <= my <= y1_norm):
            return
        from PIL import ImageDraw

        w, h = rgb_img.size
        px = round(w * (mx - x0_norm) / max(1, x1_norm - x0_norm))
        py = round(h * (my - y0_norm) / max(1, y1_norm - y0_norm))
        arm = 8
        col = (255, 0, 0)
        draw = ImageDraw.Draw(rgb_img)
        draw.line([(px - arm, py), (px + arm, py)], fill=col, width=2)
        draw.line([(px, py - arm), (px, py + arm)], fill=col, width=2)

    @staticmethod
    def _align32(val: int, min_val: int = 32) -> int:
        """Align pixel dimension to nearest multiple of 32 for Qwen4 32x32 visual patch merge."""
        return max(min_val, int(round(val / 32.0)) * 32)

    def _encode_pil(self, rgb_img: Any) -> bytes:
        import io

        buf = io.BytesIO()
        rgb_img.save(buf, format="JPEG", quality=68)
        jpeg = buf.getvalue()
        if len(jpeg) <= self.max_bytes:
            return jpeg
        buf2 = io.BytesIO()
        rgb_img.save(buf2, format="JPEG", quality=48)
        return buf2.getvalue() or jpeg

    def grab_thumb(self) -> bytes:
        """Ultra-fast grayscale thumbnail (seq-cached: ~0.002ms when static, lazy GPU read when changed)."""
        hint_fn = getattr(self._backend, "latest_seq_hint", None)
        if callable(hint_fn):
            hint = hint_fn(self.monitor_index)
            if hint is not None:
                h_mon, h_seq = hint
                with self._thumb_lock:
                    if self._thumb_cache is not None and self._thumb_seq == h_seq and self._thumb_mon == h_mon:
                        return self._thumb_cache
        with_bgra = getattr(self._backend, "with_latest_bgra", None)
        if callable(with_bgra):
            return with_bgra(
                self.monitor_index,
                lambda bgra, mon, seq: self._compute_or_get_thumb(
                    bgra, int(mon.get("index", self.monitor_index)), seq, is_bgra=True
                ),
            )
        bgr, mon, seq = self._backend.grab_bgr(self.monitor_index)
        return self._compute_or_get_thumb(bgr, int(mon.get("index", self.monitor_index)), seq)

    def grab(self, marker: tuple[int, int] | None = None) -> CapturedFrame:
        with_bgra = getattr(self._backend, "with_latest_bgra", None)
        if callable(with_bgra):
            def _grab_from_bgra(raw_bgra, mon, seq):
                thumb = self._compute_or_get_thumb(
                    raw_bgra, int(mon.get("index", self.monitor_index)), seq, is_bgra=True
                )
                h, w = raw_bgra.shape[:2]
                long_edge = max(w, h)
                if long_edge > self.max_edge:
                    scale = self.max_edge / long_edge
                    tw = self._align32(round(w * scale))
                    th = self._align32(round(h * scale))
                else:
                    tw, th = self._align32(w), self._align32(h)
                rgb_img = self._array_to_resized_rgb_pil(raw_bgra, tw, th, is_bgra=True, upscale=False)
                return rgb_img, mon, thumb

            rgb_img, mon, thumb = with_bgra(self.monitor_index, _grab_from_bgra)
        else:
            raw_bgr, mon, seq = self._backend.grab_bgr(self.monitor_index)
            thumb = self._compute_or_get_thumb(raw_bgr, int(mon.get("index", self.monitor_index)), seq)

            h, w = raw_bgr.shape[:2]
            long_edge = max(w, h)
            if long_edge > self.max_edge:
                scale = self.max_edge / long_edge
                tw = self._align32(round(w * scale))
                th = self._align32(round(h * scale))
            else:
                tw, th = self._align32(w), self._align32(h)
            rgb_img = self._array_to_resized_rgb_pil(raw_bgr, tw, th, is_bgra=False, upscale=False)

        if self.show_grid:
            rgb_img = self._overlay_ruler_pil(rgb_img)
        self._overlay_marker_pil(rgb_img, marker)

        jpeg = self._encode_pil(rgb_img)
        out_w, out_h = rgb_img.size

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
        *,
        max_edge_override: int | None = None,
    ) -> CapturedFrame:
        """Crop normalized [x0..x1, y0..y1] from native screen and resize (32px-aligned) with local 0..1000 coords."""
        x0, x1 = max(0, min(999, int(x0))), max(1, min(1000, int(x1)))
        y0, y1 = max(0, min(999, int(y0))), max(1, min(1000, int(y1)))
        if x1 <= x0 + 20 or y1 <= y0 + 20:
            return self.grab(marker=marker)

        target_edge = int(max_edge_override) if max_edge_override else min(self.max_edge, 640)
        with_bgra = getattr(self._backend, "with_latest_bgra", None)
        if callable(with_bgra):
            def _grab_roi_from_bgra(raw_bgra, mon, seq):
                thumb = self._compute_or_get_thumb(
                    raw_bgra, int(mon.get("index", self.monitor_index)), seq, is_bgra=True
                )
                h, w = raw_bgra.shape[:2]
                px0, px1 = round(w * x0 / 1000), max(1, round(w * x1 / 1000))
                py0, py1 = round(h * y0 / 1000), max(1, round(h * y1 / 1000))
                crop_bgra = raw_bgra[py0:py1, px0:px1]
                ch, cw = crop_bgra.shape[:2]
                scale = target_edge / max(1, max(cw, ch))
                tw = self._align32(round(cw * scale))
                th = self._align32(round(ch * scale))
                rgb_img = self._array_to_resized_rgb_pil(
                    crop_bgra, tw, th, is_bgra=True, upscale=(scale > 1.0)
                )
                return rgb_img, mon, thumb

            rgb_img, mon, thumb = with_bgra(self.monitor_index, _grab_roi_from_bgra)
        else:
            raw_bgr, mon, seq = self._backend.grab_bgr(self.monitor_index)
            thumb = self._compute_or_get_thumb(raw_bgr, int(mon.get("index", self.monitor_index)), seq)

            h, w = raw_bgr.shape[:2]
            px0, px1 = round(w * x0 / 1000), max(1, round(w * x1 / 1000))
            py0, py1 = round(h * y0 / 1000), max(1, round(h * y1 / 1000))
            crop = raw_bgr[py0:py1, px0:px1]
            ch, cw = crop.shape[:2]
            scale = target_edge / max(1, max(cw, ch))
            tw = self._align32(round(cw * scale))
            th = self._align32(round(ch * scale))
            rgb_img = self._array_to_resized_rgb_pil(crop, tw, th, is_bgra=False, upscale=(scale > 1.0))

        # Draw standard image-local 0..1000 ruler so VLM grounding stays 100% aligned with its
        # native 0..1000 coordinate head; actuator projects local coords back via frame.roi.
        if self.show_grid:
            rgb_img = self._overlay_ruler_pil(rgb_img, 0, 0, 1000, 1000, step_norm=100)
        self._overlay_marker_pil(rgb_img, marker, x0, y0, x1, y1)
        jpeg = self._encode_pil(rgb_img)
        out_w, out_h = rgb_img.size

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
        """3x local zoom centered at (cx_norm, cy_norm) with 640px 32px-aligned crop."""
        half = 170
        x0 = max(0, min(1000 - 2 * half, cx_norm - half))
        y0 = max(0, min(1000 - 2 * half, cy_norm - half))
        return self.grab_region(x0, y0, x0 + 2 * half, y0 + 2 * half, marker=marker, max_edge_override=640)

    def grab_delta_region(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        marker: tuple[int, int] | None = None,
    ) -> CapturedFrame:
        """Foveated Delta crop capped at 384x384 (144 Qwen4 visual tokens) for fast same-window steps."""
        return self.grab_region(x0, y0, x1, y1, marker=marker, max_edge_override=384)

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
        mon = self._active_monitor()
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

    def privacy_shield_reason(self, extra_keywords: tuple[str, ...] = ()) -> str | None:
        """Return matched privacy label if the foreground window is sensitive (password/banking/private)."""
        app_name, window_title = _frontmost_window_identity()
        return match_privacy_shield(app_name, window_title, extra_keywords=extra_keywords)


_PRIVACY_APP_EXACT: dict[str, str] = {
    "passwords": "密码",
    "密码": "密码",
    "keychain access": "钥匙串访问",
    "钥匙串访问": "钥匙串访问",
    "securityagent": "系统密码验证",
    "coreautha": "系统身份验证",
    "coreauthui": "系统身份验证",
    "credentialuibroker": "系统凭据验证",
    "consent": "UAC 权限确认",
}

_PRIVACY_APP_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("1password", "1Password"),
    ("bitwarden", "Bitwarden"),
    ("keepass", "KeePass"),
    ("lastpass", "LastPass"),
    ("dashlane", "Dashlane"),
    ("enpass", "Enpass"),
    ("roboform", "RoboForm"),
    ("nordpass", "NordPass"),
    ("proton pass", "Proton Pass"),
    ("keychain", "钥匙串"),
    ("钥匙串", "钥匙串"),
    ("credential manager", "凭据管理器"),
    ("凭据管理器", "凭据管理器"),
    ("metamask", "MetaMask"),
    ("ledger live", "Ledger Live"),
    ("trezor", "Trezor"),
    ("exodus", "Exodus"),
    ("electrum", "Electrum"),
    ("authy", "Authy"),
)

_PRIVACY_TITLE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("无痕", "无痕窗口"),
    ("隐私浏览", "隐私浏览"),
    ("私密浏览", "私密浏览"),
    ("隐身", "隐身窗口"),
    ("incognito", "无痕窗口"),
    ("inprivate", "隐私窗口"),
    ("private browsing", "隐私浏览"),
    ("网银", "网上银行"),
    ("网上银行", "网上银行"),
    ("手机银行", "手机银行"),
    ("支付宝收银台", "支付收银台"),
    ("收银台", "支付收银台"),
    ("付款码", "付款页面"),
    ("确认支付", "支付页面"),
    ("安全支付", "支付页面"),
    ("输入密码", "密码输入"),
    ("修改密码", "密码设置"),
    ("重置密码", "密码重置"),
    ("密钥管理", "密钥管理"),
    ("online banking", "网银页面"),
    ("internet banking", "网银页面"),
    ("credit card", "银行卡支付"),
    ("1password", "1Password"),
    ("bitwarden", "Bitwarden"),
    ("keepass", "KeePass"),
    ("keychain", "钥匙串"),
    ("钥匙串", "钥匙串"),
)

_MAC_IGNORED_OWNERS: frozenset[str] = frozenset({
    "",
    "window server",
    "dock",
    "control center",
    "notification center",
    "systemuiserver",
    "spotlight",
    "python",
    "python3",
})


def match_privacy_shield(
    app_name: str,
    window_title: str,
    extra_keywords: tuple[str, ...] = (),
) -> str | None:
    """Return a concise privacy reason if app_name or window_title matches a sensitive window."""
    app_raw = (app_name or "").strip()
    title_raw = (window_title or "").strip()
    app_low = app_raw.lower()
    title_low = title_raw.lower()
    if app_low.endswith(".exe"):
        app_low = app_low[:-4]

    if app_low in _PRIVACY_APP_EXACT:
        return _PRIVACY_APP_EXACT[app_low]
    for kw, label in _PRIVACY_APP_KEYWORDS:
        if kw in app_low:
            return label
    for kw, label in _PRIVACY_TITLE_KEYWORDS:
        if kw in title_low:
            return label
    for raw_kw in extra_keywords:
        kw = raw_kw.strip().lower()
        if kw and (kw in app_low or kw in title_low):
            return raw_kw.strip()
    return None


def _frontmost_window_identity() -> tuple[str, str]:
    """Return live (app_name, window_title) of the active foreground window (zero subprocess, pure ctypes)."""
    if sys.platform == "darwin":
        try:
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
            cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
            cf.CFStringGetCString.restype = ctypes.c_bool
            cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            cf.CFNumberGetValue.restype = ctypes.c_bool
            cf.CFRelease.argtypes = [ctypes.c_void_p]

            k_owner = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerName", 0x08000100)
            k_name = cf.CFStringCreateWithCString(None, b"kCGWindowName", 0x08000100)
            k_layer = cf.CFStringCreateWithCString(None, b"kCGWindowLayer", 0x08000100)
            k_pid = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerPID", 0x08000100)
            arr = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
            buf = ctypes.create_string_buffer(512)
            try:
                n = cf.CFArrayGetCount(arr) if arr else 0
                front_pid = 0
                front_owner = ""
                front_title = ""
                for i in range(n):
                    d = cf.CFArrayGetValueAtIndex(arr, i)
                    vl = cf.CFDictionaryGetValue(d, k_layer)
                    vo = cf.CFDictionaryGetValue(d, k_owner)
                    if not vl or not vo:
                        continue
                    wlayer = ctypes.c_int(0)
                    cf.CFNumberGetValue(vl, 3, ctypes.byref(wlayer))
                    owner = buf.value.decode("utf-8", "ignore") if cf.CFStringGetCString(vo, buf, 512, 0x08000100) else ""
                    owner_low = owner.strip().lower()
                    # Immediately catch macOS system password / TouchID overlay prompts (layer > 0)
                    if wlayer.value > 0 and owner_low in ("securityagent", "coreautha", "coreauthui"):
                        vn = cf.CFDictionaryGetValue(d, k_name)
                        title = buf.value.decode("utf-8", "ignore") if (vn and cf.CFStringGetCString(vn, buf, 512, 0x08000100)) else ""
                        return owner, title
                    if wlayer.value != 0 or owner_low in _MAC_IGNORED_OWNERS:
                        continue
                    vp = cf.CFDictionaryGetValue(d, k_pid)
                    wpid = ctypes.c_int(0)
                    if vp:
                        cf.CFNumberGetValue(vp, 3, ctypes.byref(wpid))
                    vn = cf.CFDictionaryGetValue(d, k_name)
                    title = buf.value.decode("utf-8", "ignore") if (vn and cf.CFStringGetCString(vn, buf, 512, 0x08000100)) else ""
                    if front_pid == 0:
                        front_pid = wpid.value
                        front_owner = owner
                        front_title = title
                        if front_title:
                            break
                    elif wpid.value == front_pid:
                        if title:
                            front_title = title
                            break
                    else:
                        break
                return front_owner, front_title
            finally:
                if arr:
                    cf.CFRelease(arr)
                cf.CFRelease(k_owner)
                cf.CFRelease(k_name)
                cf.CFRelease(k_layer)
                cf.CFRelease(k_pid)
        except Exception:
            return "", ""
    elif sys.platform == "win32":
        try:
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return "", ""
            tlen = user32.GetWindowTextLengthW(hwnd)
            title = ""
            if tlen > 0:
                tbuf = ctypes.create_unicode_buffer(tlen + 1)
                user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
                title = tbuf.value
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            app_name = ""
            if pid.value:
                hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
                if hproc:
                    try:
                        pbuf = ctypes.create_unicode_buffer(512)
                        plen = wintypes.DWORD(512)
                        if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(plen)):
                            full = pbuf.value
                            app_name = full.rsplit("\\", 1)[-1]
                    finally:
                        kernel32.CloseHandle(hproc)
            return app_name, title
        except Exception:
            return "", ""
    return "", ""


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
    """Return (x, y, w, h) of the frontmost active window/dialog in logical screen coordinates (zero subprocess)."""
    if sys.platform == "darwin":
        try:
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
            cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
            cf.CFStringGetCString.restype = ctypes.c_bool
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

            k_owner = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerName", 0x08000100)
            k_pid = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerPID", 0x08000100)
            k_layer = cf.CFStringCreateWithCString(None, b"kCGWindowLayer", 0x08000100)
            k_bounds = cf.CFStringCreateWithCString(None, b"kCGWindowBounds", 0x08000100)
            arr = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
            buf = ctypes.create_string_buffer(256)
            try:
                n = cf.CFArrayGetCount(arr) if arr else 0
                front_pid = 0
                for i in range(n):
                    d = cf.CFArrayGetValueAtIndex(arr, i)
                    v_layer = cf.CFDictionaryGetValue(d, k_layer)
                    v_owner = cf.CFDictionaryGetValue(d, k_owner)
                    if not v_layer or not v_owner:
                        continue
                    wlayer = ctypes.c_int(0)
                    cf.CFNumberGetValue(v_layer, 3, ctypes.byref(wlayer))
                    if not (0 <= wlayer.value <= 10):
                        continue
                    owner = buf.value.decode("utf-8", "ignore") if cf.CFStringGetCString(v_owner, buf, 256, 0x08000100) else ""
                    if owner.strip().lower() in _MAC_IGNORED_OWNERS:
                        continue
                    v_pid = cf.CFDictionaryGetValue(d, k_pid)
                    wpid = ctypes.c_int(0)
                    if v_pid:
                        cf.CFNumberGetValue(v_pid, 3, ctypes.byref(wpid))
                    if wpid.value <= 0:
                        continue
                    if front_pid == 0:
                        if wlayer.value != 0:
                            continue
                        front_pid = wpid.value
                    elif wpid.value != front_pid:
                        break
                    v_b = cf.CFDictionaryGetValue(d, k_bounds)
                    rect = _CGRect()
                    if v_b and cg.CGRectMakeWithDictionaryRepresentation(v_b, ctypes.byref(rect)):
                        # Skip thin chrome/toolbar auxiliary strips (e.g. Safari/VS Code 1470x124 top bar)
                        if rect.w >= 200 and rect.h >= 180 and (rect.w / max(1.0, rect.h)) <= 4.2:
                            return (float(rect.x), float(rect.y), float(rect.w), float(rect.h))
            finally:
                if arr:
                    cf.CFRelease(arr)
                cf.CFRelease(k_owner)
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

        def _is_changed(ref: bytes | None, cur: bytes) -> bool:
            if ref is None:
                return False
            if changed_percent(ref, cur) >= self.threshold:
                return True
            return marker is not None and local_changed(ref, cur, marker)

        prev_thumb = baseline_thumb
        first_change_at: float | None = None
        calm_since: float | None = None
        deadline = started + timeout_ms / 1000.0
        cur_thumb = await _poll_thumb()

        while True:
            now = time.perf_counter()
            if first_change_at is None and _is_changed(baseline_thumb, cur_thumb):
                first_change_at = now

            step_moving = _is_changed(prev_thumb, cur_thumb)
            if first_change_at is not None:
                if not step_moving:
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

        changed = first_change_at is not None or _is_changed(baseline_thumb, cur_thumb)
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
        changed = changed or _is_changed(baseline_thumb, latest_frame.thumb)
        return latest_frame, changed, (time.perf_counter() - started) * 1000.0
