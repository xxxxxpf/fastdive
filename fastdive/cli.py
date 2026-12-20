"""Minimal CLI entrypoint for FastDive (voice / probe / usage)."""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import traceback
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path

from .actuator import make_actuator
from .config import Config
from .engine import FastDiveEngine
from .hud import HudController
from .screen import MssScreen
from .speaker import CloudSpeaker, NullSpeaker
from .usage import UsageTracker, format_usage_report
from .wire import AUDIO_CHUNK_BYTES, BLOCK_SAMPLES, RATE, open_wire

LOG_PATH = Path(__file__).resolve().parent.parent / "last_run.log"


class SessionLogger:
    """Tee every CLI line to stdout and fastdive/last_run.log (line-buffered, Ctrl+C safe)."""

    def __init__(self, path: Path = LOG_PATH) -> None:
        self.path = path
        self._fp = path.open("w", encoding="utf-8", buffering=1)

    def __call__(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(msg, flush=True)
        self._fp.write(f"[{ts}] {msg}\n")
        self._fp.flush()

    def close(self) -> None:
        try:
            self._fp.close()
        except Exception:
            pass


def resample_pcm16_mono(raw: bytes, src_rate: int, dst_rate: int = RATE) -> bytes:
    """Linearly resample s16le mono PCM when a Windows mic driver rejects native 16kHz."""
    if src_rate == dst_rate or not raw:
        return raw
    import numpy as np

    samples = np.frombuffer(raw, dtype=np.int16)
    if samples.size == 0:
        return b""
    dst_len = max(1, round(samples.size * dst_rate / src_rate))
    x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, dst_len, endpoint=False)
    out = np.interp(x_new, x_old, samples.astype(np.float32))
    return np.clip(np.rint(out), -32768, 32767).astype(np.int16).tobytes()


class LocalAudioFilter:
    """Zero-dependency 100Hz high-pass + gentle noise-floor gate with hangover (pure numpy).

    Strips low-frequency fan/AC rumble and suppresses faint distant chatter without clipping speech.
    """

    def __init__(self, *, enabled: bool = True, min_rms: float = 110.0, hangover_frames: int = 12) -> None:
        self.enabled = enabled
        self.min_rms = float(min_rms)
        self.hangover_frames = max(1, int(hangover_frames))
        self._prev_x: float = 0.0
        self._prev_y: float = 0.0
        self._hang: int = 0
        self._silence = bytes(AUDIO_CHUNK_BYTES)

    def process(self, pcm: bytes) -> bytes:
        if not self.enabled or not pcm:
            return pcm
        import numpy as np

        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if x.size == 0:
            return pcm
        # 1st-order 100Hz high-pass filter at 16kHz (a = 0.962)
        alpha = 0.962
        y = np.empty_like(x)
        px = self._prev_x
        py = self._prev_y
        for i in range(x.size):
            xi = float(x[i])
            py = alpha * (py + xi - px)
            px = xi
            y[i] = py
        self._prev_x = px
        self._prev_y = py

        rms = float(np.sqrt(np.mean(y * y)))
        if rms >= self.min_rms:
            self._hang = self.hangover_frames
        elif self._hang > 0:
            self._hang -= 1
        else:
            return self._silence if len(pcm) == AUDIO_CHUNK_BYTES else bytes(len(pcm))

        return np.clip(np.rint(y), -32768, 32767).astype(np.int16).tobytes()


async def mic_stream(*, noise_gate: bool = True, min_rms: float = 110.0) -> AsyncIterator[bytes]:
    """Yield 20ms (640B) 16kHz s16le mono PCM chunks from default microphone.

    Applies local 100Hz high-pass + gentle noise gate when enabled, and falls back to
    device default sample rate + linear resampling if 16kHz is unsupported.
    """
    import sounddevice as sd

    loop = asyncio.get_running_loop()
    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
    audio_filter = LocalAudioFilter(enabled=noise_gate, min_rms=min_rms)

    def callback(indata, frames, time_info, status):
        try:
            loop.call_soon_threadsafe(q.put_nowait, bytes(indata))
        except asyncio.QueueFull:
            pass

    capture_rate = RATE
    try:
        sd.check_input_settings(samplerate=RATE, channels=1, dtype="int16")
    except Exception:
        info = sd.query_devices(kind="input")
        capture_rate = int(round(float(info.get("default_samplerate") or 48000)))

    blocksize = max(1, round(capture_rate * BLOCK_SAMPLES / RATE))
    pending = bytearray()

    with sd.RawInputStream(
        samplerate=capture_rate,
        blocksize=blocksize,
        channels=1,
        dtype="int16",
        callback=callback,
    ):
        while True:
            raw = await q.get()
            pcm = raw if capture_rate == RATE else resample_pcm16_mono(raw, capture_rate, RATE)
            pending.extend(pcm)
            while len(pending) >= AUDIO_CHUNK_BYTES:
                chunk = bytes(pending[:AUDIO_CHUNK_BYTES])
                del pending[:AUDIO_CHUNK_BYTES]
                yield audio_filter.process(chunk)


async def run_probe(cfg: Config, log=print) -> int:
    """Measure real handshake + image commit + TTFT latency against Bailian Realtime."""
    screen = MssScreen(max_edge=cfg.max_edge, max_bytes=cfg.max_jpeg_bytes, show_grid=cfg.show_grid)
    t0 = time.perf_counter()
    frame = screen.grab()
    grab_ms = (time.perf_counter() - t0) * 1000
    log(f"[Probe] endpoint={cfg.endpoint}")
    log(f"[Probe] grab+jpeg={grab_ms:.1f}ms size={len(frame.jpeg)}B ({frame.width}x{frame.height})")

    t1 = time.perf_counter()
    async with open_wire(cfg, "只回复一个字：好。", voice=False) as wire:
        connect_ms = (time.perf_counter() - t1) * 1000
        log(f"[Probe] handshake+session.update={connect_ms:.1f}ms")

        t2 = time.perf_counter()
        await wire.commit_image(frame.jpeg)
        await wire.send_text("你看到屏幕了吗？只回复一个字。")
        await wire.request_response()
        ttft = 0.0
        chunks: list[str] = []
        async for ev in wire.stream_response():
            if ev.kind == "text_delta":
                if ttft == 0.0:
                    ttft = ev.elapsed_ms
                chunks.append(ev.text)
        total_ms = (time.perf_counter() - t2) * 1000
        log(f"[Probe] ttft={ttft:.1f}ms total={total_ms:.1f}ms reply={''.join(chunks).strip()!r}")
    return 0


async def _async_main(args: argparse.Namespace, log: SessionLogger) -> int:
    if args.mode == "usage":
        print(format_usage_report(days=args.days))
        return 0

    cfg = Config.load(
        dry_run=args.dry_run,
        show_grid=not args.no_grid,
        video_compact=args.compact or None,
        vad_type=args.vad or None,
        llm_enabled=False if args.no_llm else None,
        transcript_enabled=True if args.transcript else None,
        ptt_enabled=True if args.ptt else None,
        noise_gate_enabled=False if args.no_noise_gate else None,
        auto_follow_monitor=False if args.monitor is not None else None,
    )
    llm_tag = cfg.llm_model if cfg.llm_enabled else "off"
    log(
        f"[Start] mode={args.mode} dry_run={cfg.dry_run} grid={cfg.show_grid} "
        f"vad={cfg.vad_type} llm={llm_tag} ptt={cfg.ptt_enabled} transcript={cfg.transcript_enabled} "
        f"noise_gate={cfg.noise_gate_enabled} log={log.path}"
    )
    if args.mode == "probe":
        return await run_probe(cfg, log=log)

    screen = MssScreen(
        monitor_index=args.monitor if args.monitor is not None else 1,
        max_edge=cfg.max_edge,
        max_bytes=cfg.max_jpeg_bytes,
        show_grid=cfg.show_grid,
    )
    mon_cnt = screen.monitor_count()
    if mon_cnt > 1:
        log(f"[Screen] 检测到 {mon_cnt} 块显示器（自动跟屏={'开' if cfg.auto_follow_monitor else '关'}，当前 {screen.monitor_index} 号屏）")
    usage_tracker = UsageTracker()
    actuator = make_actuator(dry_run=cfg.dry_run)
    speaker = CloudSpeaker(cfg, enabled=True, on_log=log, usage_tracker=usage_tracker) if not args.no_speak else NullSpeaker()

    loop = asyncio.get_running_loop()
    hud_enabled = not args.no_hud
    hud: HudController | None = None
    engine_ref: list[FastDiveEngine] = []

    def _on_toggle_mute() -> None:
        if engine_ref:
            loop.call_soon_threadsafe(engine_ref[0].toggle_mute)

    def _on_toggle_pause() -> None:
        if engine_ref:
            eng = engine_ref[0]
            if eng.has_pending_confirm:
                loop.call_soon_threadsafe(eng.reject_confirm, "热键取消")
            else:
                loop.call_soon_threadsafe(eng.toggle_pause)

    def _on_confirm_approve() -> None:
        if engine_ref:
            loop.call_soon_threadsafe(engine_ref[0].approve_confirm)

    def _on_confirm_reject() -> None:
        if engine_ref:
            loop.call_soon_threadsafe(engine_ref[0].reject_confirm, "点击取消")

    def _on_quit() -> None:
        if engine_ref:
            loop.call_soon_threadsafe(engine_ref[0].cancel)

    def _on_ptt_change(active: bool) -> None:
        if engine_ref:
            loop.call_soon_threadsafe(engine_ref[0].set_ptt_active, active)

    if hud_enabled or cfg.ptt_enabled:
        hud = HudController(
            enabled=hud_enabled,
            on_toggle_mute=_on_toggle_mute,
            on_stop=_on_toggle_pause,
            on_confirm_approve=_on_confirm_approve,
            on_confirm_reject=_on_confirm_reject,
            on_quit=_on_quit,
            on_ptt_change=_on_ptt_change if cfg.ptt_enabled else None,
        )
        hud.start()

    def _on_status(state: str, detail: str) -> None:
        if hud is not None:
            eng = engine_ref[0] if engine_ref else None
            hud.update(
                state,
                detail,
                muted=(eng.is_muted if eng else False),
                paused=(eng.is_paused if eng else False),
            )

    engine = FastDiveEngine(
        cfg,
        screen,
        actuator,
        speaker=speaker,
        on_log=log,
        on_status=_on_status,
        on_before_pointer=hud.prepare_pointer if hud is not None else None,
        usage_tracker=usage_tracker,
    )
    engine_ref.append(engine)

    try:
        if hud_enabled:
            ptt_tip = " | 按键说话: 按住右Option/右Alt或Ctrl+Shift+Space" if cfg.ptt_enabled else ""
            log(
                "[HUD] 灵动岛状态胶囊已启动 | 热键: Ctrl+Shift+M 静音, Ctrl+Shift+X 急停/继续, Ctrl+Shift+Y 确认提交"
                f"{ptt_tip}"
            )
        await engine.run_voice_session(
            mic_stream(noise_gate=cfg.noise_gate_enabled, min_rms=cfg.noise_gate_rms)
        )
        return 0
    finally:
        speaker.close()
        if hud is not None:
            hud.close()
        if usage_tracker.session_snapshot():
            log(usage_tracker.session_summary())


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(prog="fastdive", description="极简超低延迟 Qwen3.8-Omni-Flash-Realtime 全双工语音桌面操控引擎")
    parser.add_argument(
        "mode",
        nargs="?",
        default="voice",
        choices=("voice", "probe", "usage"),
        help="voice=全双工语音(默认), probe=延迟探针, usage=查看本地 Token 用量统计",
    )
    parser.add_argument("--dry-run", action="store_true", help="只解析不真正操作键鼠")
    parser.add_argument("--no-grid", action="store_true", help="关闭画面 0..1000 视觉坐标刻度网格")
    parser.add_argument("--no-speak", action="store_true", help="关闭百炼云端语音播报")
    parser.add_argument("--no-hud", action="store_true", help="关闭顶置悬浮状态胶囊与全局热键")
    parser.add_argument("--no-llm", action="store_true", help="关闭 DeepSeek 流式写作/写代码协处理器")
    parser.add_argument("--ptt", action="store_true", help="开启按键说话（按住右 Option / 右 Alt 或 Ctrl+Shift+Space 说话）")
    parser.add_argument("--transcript", action="store_true", help="开启旁路云端 ASR 字幕日志（默认关闭，仅调试/排错时按需开启）")
    parser.add_argument("--no-noise-gate", action="store_true", help="关闭本地 100Hz 高通滤波与噪底门控")
    parser.add_argument("--monitor", type=int, default=None, help="锁定指定显示器编号（1=主屏, 2=副屏；默认自动跟随光标）")
    parser.add_argument("--compact", choices=("none", "normal"), default="", help="视频紧凑聚合模式")
    parser.add_argument("--vad", choices=("server_vad", "semantic_vad"), default="server_vad", help="语音 VAD 模式")
    parser.add_argument("--days", type=int, default=7, help="usage 模式下展示最近天数（默认 7）")
    args = parser.parse_intermixed_args(argv)
    if args.mode == "usage":
        print(format_usage_report(days=args.days))
        return 0
    log = SessionLogger()
    try:
        return asyncio.run(_async_main(args, log))
    except KeyboardInterrupt:
        log("已停止 (KeyboardInterrupt)。")
        return 130
    except Exception:
        log(traceback.format_exc().rstrip())
        raise
    finally:
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())
