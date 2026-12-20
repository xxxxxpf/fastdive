"""Minimal CLI entrypoint for FastDive (text / voice / probe)."""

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


async def mic_stream() -> AsyncIterator[bytes]:
    """Yield 20ms (640B) 16kHz s16le mono PCM chunks from default microphone.

    Falls back to the device's default sample rate + linear resampling if 16kHz is unsupported.
    """
    import sounddevice as sd

    loop = asyncio.get_running_loop()
    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)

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
                yield chunk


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
    cfg = Config.load(
        dry_run=args.dry_run,
        show_grid=not args.no_grid,
        video_compact=args.compact or None,
        vad_type=args.vad or None,
        max_steps=args.max_steps,
    )
    log(f"[Start] mode={args.mode} dry_run={cfg.dry_run} grid={cfg.show_grid} vad={cfg.vad_type} log={log.path}")
    if args.mode == "probe":
        return await run_probe(cfg, log=log)

    screen = MssScreen(max_edge=cfg.max_edge, max_bytes=cfg.max_jpeg_bytes, show_grid=cfg.show_grid)
    actuator = make_actuator(dry_run=cfg.dry_run)
    speak_on = (args.mode == "voice" and not args.no_speak) or args.speak
    speaker = CloudSpeaker(cfg, enabled=True, on_log=log) if speak_on else NullSpeaker()

    loop = asyncio.get_running_loop()
    hud_enabled = args.mode == "voice" and not args.no_hud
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

    if hud_enabled:
        hud = HudController(
            enabled=True,
            on_toggle_mute=_on_toggle_mute,
            on_stop=_on_toggle_pause,
            on_confirm_approve=_on_confirm_approve,
            on_confirm_reject=_on_confirm_reject,
            on_quit=_on_quit,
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

    def _cli_confirm(prompt: str, act) -> bool:
        try:
            ans = input(f"\n[确认闸门] {prompt} ({act.summary()}) [y/N] > ").strip().lower()
            return ans in ("y", "yes", "是", "确认", "ok")
        except EOFError:
            return False

    engine = FastDiveEngine(
        cfg,
        screen,
        actuator,
        speaker=speaker,
        on_log=log,
        on_status=_on_status,
        on_confirm=_cli_confirm if args.mode == "run" else None,
        on_before_pointer=hud.prepare_pointer if hud is not None else None,
    )
    engine_ref.append(engine)

    try:
        if args.mode == "voice":
            if hud_enabled:
                log("[HUD] 灵动岛状态胶囊已启动 | 热键: Ctrl+Shift+M 静音, Ctrl+Shift+X 急停/继续, Ctrl+Shift+Y 确认提交")
            await engine.run_voice_session(mic_stream())
            return 0

        goal = " ".join(args.goal).strip()
        if not goal:
            goal = input("输入任务指令 > ").strip()
        if not goal:
            return 0
        log(f"[Goal] {goal}")

        result = await engine.run_goal(goal)
        log(f"\n=== [{result.status}] {result.message} (总耗时 {result.total_ms:.0f}ms, {len(result.steps)} 步) ===")
        if speak_on:
            await asyncio.to_thread(speaker.wait_idle, 8.0)
        return 0
    finally:
        speaker.close()
        if hud is not None:
            hud.close()


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(prog="fastdive", description="极简超低延迟 Qwen3.8-Omni-Flash-Realtime 桌面操控引擎")
    parser.add_argument("mode", choices=("run", "voice", "probe"), help="run=文本任务, voice=全双工语音, probe=延迟探针")
    parser.add_argument("goal", nargs="*", help="run 模式下的任务指令")
    parser.add_argument("--dry-run", action="store_true", help="只解析不真正操作键鼠")
    parser.add_argument("--no-grid", action="store_true", help="关闭画面 0..1000 视觉坐标刻度网格")
    parser.add_argument("--speak", action="store_true", help="在 run 模式下也开启百炼云端语音播报")
    parser.add_argument("--no-speak", action="store_true", help="在 voice 模式下关闭百炼云端语音播报")
    parser.add_argument("--no-hud", action="store_true", help="关闭 voice 模式顶置悬浮状态胶囊与全局热键")
    parser.add_argument("--compact", choices=("none", "normal"), default="", help="视频紧凑聚合模式")
    parser.add_argument("--vad", choices=("server_vad", "semantic_vad"), default="server_vad", help="语音 VAD 模式")
    parser.add_argument("--max-steps", type=int, default=24, help="单次任务最大步数")
    args = parser.parse_intermixed_args(argv)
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
