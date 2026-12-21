"""Minimal CLI entrypoint for WindDive (voice / probe / usage / doctor)."""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import traceback
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .actuator import make_actuator
from .config import Config
from .doctor import format_doctor_report, has_critical_issues, run_preflight_checks, show_doctor_dialog
from .engine import WindDiveEngine
from .hud import HudController
from .prefs import save_prefs
from .screen import NativeScreen
from .speaker import NullSpeaker, make_speaker
from .usage import UsageTracker, format_usage_report
from .wire import AUDIO_CHUNK_BYTES, BLOCK_SAMPLES, RATE, open_wire

LOG_PATH = Path(__file__).resolve().parent.parent / "last_run.log"


class SessionLogger:
    """Tee every CLI line to stdout and last_run.log (line-buffered, Ctrl+C safe)."""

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


def rms_to_level(rms: float) -> float:
    """Map 16-bit PCM RMS energy perceptually to 0.0..1.0 for live HUD waveform visualization."""
    if rms < 25.0:
        return 0.0
    return min(1.0, (float(rms) / 2800.0) ** 0.55)


NOISE_GATE_PRESETS: dict[str, tuple[float, int, int]] = {
    # profile -> (min_rms, attack_frames[20ms each], hangover_frames[20ms each])
    "quiet": (95.0, 2, 14),      # 安静室内：灵敏拾音 + 40ms 防单次敲击误触
    "standard": (140.0, 3, 12),  # 标准环境：60ms 持续语音才开闸，过滤键盘声/咳嗽/单音杂音
    "office": (260.0, 4, 10),    # 嘈杂办公：80ms + 高门限，强效挡掉远处同事闲聊减少云端 ignore
}


class LocalAudioFilter:
    """Zero-dependency 100Hz high-pass + onset-debounced noise-floor gate (pure numpy).

    Strips low-frequency fan/AC rumble, rejects brief impulsive clicks/knocks (< attack_frames*20ms),
    and suppresses distant chatter before it reaches cloud VAD and triggers costly `ignore` turns.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        min_rms: float = 140.0,
        attack_frames: int = 3,
        hangover_frames: int = 12,
        profile: str | None = None,
    ) -> None:
        self.enabled = enabled
        self.profile = "standard" if enabled else "off"
        self.min_rms = float(min_rms)
        self.attack_frames = max(1, int(attack_frames))
        self.hangover_frames = max(1, int(hangover_frames))
        if profile is not None:
            self.set_profile(profile)
        self._prev_x: float = 0.0
        self._prev_y: float = 0.0
        self._attack: int = 0
        self._hang: int = 0
        self._silence = bytes(AUDIO_CHUNK_BYTES)
        self.last_rms: float = 0.0

    def set_profile(self, profile: str) -> str:
        p = (profile or "standard").strip().lower()
        if p == "off":
            self.enabled = False
            self.profile = "off"
            self._attack = 0
            self._hang = 0
            return "off"
        if p not in NOISE_GATE_PRESETS:
            p = "standard"
        min_rms, atk, hang = NOISE_GATE_PRESETS[p]
        self.enabled = True
        self.profile = p
        self.min_rms = min_rms
        self.attack_frames = atk
        self.hangover_frames = hang
        self._attack = 0
        self._hang = 0
        return p

    def process(self, pcm: bytes) -> bytes:
        if not pcm:
            self.last_rms = 0.0
            return pcm
        import numpy as np

        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if x.size == 0:
            self.last_rms = 0.0
            return pcm
        if not self.enabled:
            self.last_rms = float(np.sqrt(np.mean(x * x)))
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
        if self._hang > 0:
            if rms >= self.min_rms * 0.72:
                self._hang = self.hangover_frames
            else:
                self._hang -= 1
                if self._hang == 0:
                    self._attack = 0
                    self.last_rms = 0.0
                    return self._silence if len(pcm) == AUDIO_CHUNK_BYTES else bytes(len(pcm))
        else:
            if rms >= self.min_rms:
                self._attack += 1
                if self._attack >= self.attack_frames:
                    self._hang = self.hangover_frames
                else:
                    self.last_rms = 0.0
                    return self._silence if len(pcm) == AUDIO_CHUNK_BYTES else bytes(len(pcm))
            else:
                self._attack = 0
                self.last_rms = 0.0
                return self._silence if len(pcm) == AUDIO_CHUNK_BYTES else bytes(len(pcm))

        self.last_rms = rms
        return np.clip(np.rint(y), -32768, 32767).astype(np.int16).tobytes()


async def mic_stream(
    *,
    noise_gate: bool = True,
    min_rms: float = 110.0,
    audio_filter: LocalAudioFilter | None = None,
    on_audio_level: Callable[[float], None] | None = None,
) -> AsyncIterator[bytes]:
    """Yield 20ms (640B) 16kHz s16le mono PCM chunks from default microphone.

    Applies local 100Hz high-pass + gentle noise gate when enabled, emits real audio energy
    levels (0.0..1.0) to `on_audio_level`, and falls back to device default sample rate +
    linear resampling if 16kHz is unsupported.
    """
    import sounddevice as sd

    loop = asyncio.get_running_loop()
    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
    flt = audio_filter if audio_filter is not None else LocalAudioFilter(enabled=noise_gate, min_rms=min_rms)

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
                out = flt.process(chunk)
                if on_audio_level is not None:
                    on_audio_level(rms_to_level(flt.last_rms))
                yield out


async def run_probe(cfg: Config, log=print) -> int:
    """Measure real handshake + image commit + TTFT latency against configured Realtime endpoint."""
    screen = NativeScreen(max_edge=cfg.max_edge, max_bytes=cfg.max_jpeg_bytes, show_grid=cfg.show_grid)
    try:
        t0 = time.perf_counter()
        frame = screen.grab()
        grab_ms = (time.perf_counter() - t0) * 1000
        log(f"[Probe] endpoint={cfg.endpoint} screen={screen.backend_name}")
        log(f"[Probe] grab+jpeg={grab_ms:.1f}ms size={len(frame.jpeg)}B ({frame.width}x{frame.height})")
    finally:
        screen.close()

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

    def _build_cfg() -> Config:
        return Config.load(
            dry_run=args.dry_run,
            show_grid=not args.no_grid,
            video_compact=args.compact or None,
            vad_type=args.vad or None,
            audio_noise_reduction=args.noise_reduction or None,
            tts_backend="off" if args.no_speak else (args.tts or None),
            llm_enabled=False if args.no_llm else None,
            transcript_enabled=True if args.transcript else None,
            ptt_enabled=True if args.ptt else None,
            noise_gate_enabled=False if args.no_noise_gate else None,
            noise_gate_profile="off" if args.no_noise_gate else (args.noise_profile or None),
            mouse_takeover_enabled=False if args.no_mouse_takeover else None,
            privacy_shield_enabled=False if args.no_privacy_shield else None,
            idle_sleep_seconds=args.idle_sleep if args.idle_sleep is not None else None,
            auto_follow_monitor=False if args.monitor is not None else None,
        )

    cfg = _build_cfg()
    if args.mode == "voice" and not args.skip_doctor and not args.dry_run:
        checks = run_preflight_checks(cfg)
        if has_critical_issues(checks):
            log(format_doctor_report(checks))
            if not args.no_hud:
                proceed = show_doctor_dialog(allow_continue=True)
                if not proceed:
                    log("[Doctor] 用户取消启动。")
                    return 0
                cfg = _build_cfg()

    llm_tag = cfg.llm_model if cfg.llm_config.is_configured else "off"
    tts_tag = "off" if args.no_speak else cfg.tts_backend
    log(
        f"[Start] mode={args.mode} dry_run={cfg.dry_run} grid={cfg.show_grid} "
        f"vad={cfg.vad_type}({cfg.vad_threshold:.2f}) nr={cfg.audio_noise_reduction} tts={tts_tag} llm={llm_tag} "
        f"ptt={cfg.ptt_enabled} transcript={cfg.transcript_enabled} "
        f"noise_gate={cfg.noise_gate_profile} takeover={cfg.mouse_takeover_enabled} privacy={cfg.privacy_shield_enabled} "
        f"idle_sleep={cfg.idle_sleep_seconds:.0f}s log={log.path}"
    )
    if args.mode == "probe":
        return await run_probe(cfg, log=log)

    screen = NativeScreen(
        monitor_index=args.monitor if args.monitor is not None else 1,
        max_edge=cfg.max_edge,
        max_bytes=cfg.max_jpeg_bytes,
        show_grid=cfg.show_grid,
    )
    mon_cnt = screen.monitor_count()
    if mon_cnt > 1:
        log(f"[Screen] 检测到 {mon_cnt} 块显示器（自动跟屏={'开' if cfg.auto_follow_monitor else '关'}，当前 {screen.monitor_index} 号屏）")
    usage_tracker = UsageTracker()
    actuator = make_actuator(dry_run=cfg.dry_run, takeover_px=cfg.mouse_takeover_px)
    speaker_box: list[object] = [make_speaker(cfg, enabled=not args.no_speak, on_log=log, usage_tracker=usage_tracker)]
    audio_filter = LocalAudioFilter(
        enabled=cfg.noise_gate_enabled,
        min_rms=cfg.noise_gate_rms,
        profile=cfg.noise_gate_profile if cfg.noise_gate_enabled else "off",
    )

    loop = asyncio.get_running_loop()
    hud_enabled = not args.no_hud
    hud: HudController | None = None
    engine_ref: list[WindDiveEngine] = []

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

    def _on_toggle_sleep() -> None:
        if engine_ref:
            loop.call_soon_threadsafe(engine_ref[0].toggle_sleep)

    def _apply_setting(key: str, val: object) -> None:
        if not engine_ref:
            return
        eng = engine_ref[0]
        if key == "noise_profile":
            prof = audio_filter.set_profile(str(val or "standard"))
            save_prefs({"noise_profile": prof})
            vad_note = eng.set_runtime_option("noise_profile", prof)
            log(f"[Setting] 降噪防误触已切换为 {prof} (rms>={audio_filter.min_rms:.0f}, atk={audio_filter.attack_frames * 20}ms, {vad_note})")
            return
        if key == "noise_gate":
            prof = audio_filter.set_profile("standard" if bool(val) else "off")
            save_prefs({"noise_profile": prof})
            vad_note = eng.set_runtime_option("noise_profile", prof)
            log(f"[Setting] 本地降噪门控={prof} ({vad_note})")
            return
        if key == "privacy_keywords":
            note = eng.set_runtime_option(key, val)
            save_prefs({"privacy_keywords": list(eng._privacy_keywords)})
            log(f"[Setting] {note}")
            return
        if key == "tts":
            mode = str(val or "local").strip().lower()
            if mode not in ("local", "cloud", "off"):
                mode = "local"
            old_sp = speaker_box[0]
            try:
                old_sp.close()  # type: ignore[attr-defined]
            except Exception:
                pass
            if mode == "off":
                new_sp = NullSpeaker()
            else:
                new_cfg = replace(cfg, tts_backend=mode)
                new_sp = make_speaker(new_cfg, enabled=True, on_log=log, usage_tracker=usage_tracker)
            speaker_box[0] = new_sp
            eng.speaker = new_sp  # type: ignore[assignment]
            save_prefs({"tts": mode})
            log(f"[Setting] 语音播报已切换为 {mode}")
            return
        note = eng.set_runtime_option(key, val)
        if key in ("ptt", "privacy_shield", "mouse_takeover", "confirm_enabled"):
            save_prefs({key: bool(val)})
        log(f"[Setting] {note}")

    def _on_setting(key: str, val: object) -> None:
        loop.call_soon_threadsafe(_apply_setting, key, val)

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
            on_toggle_sleep=_on_toggle_sleep,
            on_setting=_on_setting,
            on_quit=_on_quit,
            on_ptt_change=_on_ptt_change,
        )
        hud.start()
        if hud_enabled:
            hud.update_settings(
                {
                    "ptt": cfg.ptt_enabled,
                    "tts": tts_tag,
                    "noise_profile": audio_filter.profile,
                    "privacy_shield": cfg.privacy_shield_enabled,
                    "privacy_keywords": list(cfg.privacy_keywords),
                    "mouse_takeover": cfg.mouse_takeover_enabled,
                    "confirm_enabled": cfg.confirm_enabled,
                    "monitor_count": mon_cnt,
                    "monitor_mode": "auto" if cfg.auto_follow_monitor else str(screen.monitor_index),
                    "sleeping": False,
                }
            )

    def _on_status(state: str, detail: str) -> None:
        if hud is not None:
            eng = engine_ref[0] if engine_ref else None
            c_timeout, halo_xy = eng.confirm_visuals if (eng is not None and state == "confirm") else (None, None)
            hud.update(
                state,
                detail,
                muted=(eng.is_muted if eng else False),
                paused=(eng.is_paused if eng else False),
                confirm_timeout_s=c_timeout,
                halo_xy=halo_xy,
            )

    engine = WindDiveEngine(
        cfg,
        screen,
        actuator,
        speaker=speaker_box[0],  # type: ignore[arg-type]
        on_log=log,
        on_status=_on_status,
        on_before_pointer=hud.prepare_pointer if hud is not None else None,
        on_click_visual=hud.flash_ripple if hud is not None else None,
        usage_tracker=usage_tracker,
    )
    engine_ref.append(engine)

    try:
        if hud_enabled:
            ptt_tip = " | 按键说话: 按住右Option/右Alt或Ctrl+Shift+Space" if cfg.ptt_enabled else ""
            log(
                "[HUD] 灵动岛状态胶囊已启动（右键打开快捷控制台）| 热键: Ctrl+Shift+M 静音, Ctrl+Shift+X 急停/继续, Ctrl+Shift+Y 确认提交"
                f"{ptt_tip}"
            )

        def _on_audio_level(level: float) -> None:
            if hud is None:
                return
            eng = engine_ref[0] if engine_ref else None
            if eng is not None and (eng.is_muted or eng.is_paused or eng.is_privacy_paused or eng.is_sleeping):
                hud.update_level(0.0)
            else:
                hud.update_level(level)

        await engine.run_voice_session(
            mic_stream(
                noise_gate=cfg.noise_gate_enabled,
                min_rms=cfg.noise_gate_rms,
                audio_filter=audio_filter,
                on_audio_level=_on_audio_level if hud is not None else None,
            )
        )
        return 0
    finally:
        try:
            speaker_box[0].close()  # type: ignore[attr-defined]
        except Exception:
            pass
        try:
            screen.close()
        except Exception:
            pass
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
    parser = argparse.ArgumentParser(prog="winddive", description="WindDive — 跨平台语音桌面操控助手")
    parser.add_argument(
        "mode",
        nargs="?",
        default="voice",
        choices=("voice", "probe", "usage", "doctor"),
        help="voice=语音操控(默认), probe=延迟探针, usage=查看本地 Token 用量与费用估算, doctor=启动环境体检",
    )
    parser.add_argument("--dry-run", action="store_true", help="只解析不真正操作键鼠")
    parser.add_argument("--no-grid", action="store_true", help="关闭画面 0..1000 视觉坐标刻度网格")
    parser.add_argument("--tts", choices=("local", "cloud"), default=None, help="语音播报后端（local=系统本地零费用[默认], cloud=Realtime 云端语音）")
    parser.add_argument("--no-speak", action="store_true", help="关闭语音播报")
    parser.add_argument("--no-hud", action="store_true", help="关闭顶置悬浮状态胶囊与全局热键")
    parser.add_argument("--no-llm", action="store_true", help="关闭独立 LLM 流式写作/写代码协处理器")
    parser.add_argument("--ptt", action="store_true", help="开启按键说话（按住右 Option / 右 Alt 或 Ctrl+Shift+Space 说话）")
    parser.add_argument("--transcript", action="store_true", help="开启旁路 ASR 字幕日志（需配置 WINDDIVE_ASR_MODEL，默认关闭）")
    parser.add_argument("--no-noise-gate", action="store_true", help="关闭本地 100Hz 高通滤波与噪底门控")
    parser.add_argument("--noise-profile", choices=("off", "quiet", "standard", "office"), default="", help="本地降噪防误触档位（默认 standard）")
    parser.add_argument("--no-mouse-takeover", action="store_true", help="关闭抢鼠标自动让权机制")
    parser.add_argument("--no-privacy-shield", action="store_true", help="关闭敏感窗口隐私护盾自动避让")
    parser.add_argument("--idle-sleep", type=float, default=None, help="连续无指令自动休眠秒数（默认 300s，设为 0 关闭）")
    parser.add_argument("--skip-doctor", action="store_true", help="跳过启动前环境体检弹窗")
    parser.add_argument("--monitor", type=int, default=None, help="锁定指定显示器编号（1=主屏, 2=副屏；默认自动跟随光标）")
    parser.add_argument("--compact", choices=("none", "normal"), default="", help="视频紧凑聚合模式")
    parser.add_argument("--vad", choices=("semantic_vad", "server_vad"), default=None, help="语音 VAD 模式（默认 semantic_vad）")
    parser.add_argument("--noise-reduction", choices=("near_field", "far_field", "none"), default=None, help="Realtime 服务端音频降噪模式（默认 near_field）")
    parser.add_argument("--days", type=int, default=7, help="usage 模式下展示最近天数（默认 7）")
    args = parser.parse_intermixed_args(argv)
    if args.mode == "usage":
        print(format_usage_report(days=args.days))
        return 0
    if args.mode == "doctor":
        checks = run_preflight_checks(Config.load())
        print(format_doctor_report(checks))
        if not args.no_hud:
            show_doctor_dialog(allow_continue=False)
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
