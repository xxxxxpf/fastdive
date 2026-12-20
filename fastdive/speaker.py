"""Bailian Qwen3.8-Omni-Flash-Realtime cloud voice speaker (24kHz streaming PCM).

Architecture:
- Main control wire stays text-only (350ms TTFT, never reads DSL tokens like `c 500 500` aloud).
- CloudSpeaker maintains a dedicated lightweight text->audio WebSocket on the exact same
  Bailian endpoint (zero extra API keys/models), streaming 24kHz s16le mono PCM directly into
  a low-latency sounddevice output ring buffer (~500ms first-audio latency).
- Calling `stop()` clears the playback buffer in <1ms and cancels the in-flight cloud response
  so user barge-in feels instantaneous.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import threading
import time
from typing import Any, Protocol

from .config import Config
from .usage import UsageTracker

OUTPUT_RATE = 24000
_SPEAKER_INSTRUCTIONS = (
    "你是极速桌面助手的语音播报声道。用自然清晰、略偏快的语速，"
    "把用户发来的文字原样朗读出来，绝不拖音、不寒暄、不加词、不解释。"
)
_SILENT_LOG = logging.Logger("fastdive.speaker")
_SILENT_LOG.disabled = True

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_SENSITIVE_RE = re.compile(
    r"(?:(?:密码|口令|验证码|密钥|私钥|银行卡号?|身份证号?)\s*(?:是|为|[:：=])\s*\S+"
    r"|\bsk-[a-z0-9_-]{8,}\b"
    r"|\b(?:password|token|secret|api_key)\s*(?:is|[:=])\s*\S+)",
    re.I,
)
_STRIP_RE = re.compile(r"[`*_#<>{}\[\]|~\"'()（）]+")
_NORM_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


def clean_speech_text(text: str, max_chars: int = 24) -> str:
    """Sanitize and shorten AI reply text before sending to cloud TTS."""
    raw = (text or "").strip()
    if not raw or _SENSITIVE_RE.search(raw):
        return ""
    cleaned = _URL_RE.sub("", raw)
    cleaned = _STRIP_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" ·:：，,；;")
    if not any(ch.isalnum() for ch in cleaned):
        return ""
    if max_chars > 0 and len(cleaned) > max_chars:
        excerpt = cleaned[: max_chars - 1]
        cut = max(excerpt.rfind(p) for p in "。！？.!?")
        cleaned = excerpt[: cut + 1] if cut >= 14 else excerpt.rstrip(" ，,、：:") + "。"
    return cleaned


def split_speech_chunks(text: str, *, max_chars: int = 90) -> list[str]:
    """Split a long spoken passage into natural sentence chunks for fast low-TTFA streaming TTS."""
    cleaned = clean_speech_text(text, max_chars=0)
    if not cleaned:
        return []
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?；;])\s*", cleaned) if p.strip()]
    chunks: list[str] = []
    buf = ""
    for part in parts:
        if len(part) > max_chars:
            if buf:
                chunks.append(buf)
                buf = ""
            # Further slice long clause on commas or fixed boundary
            rem = part
            while len(rem) > max_chars:
                cut = max(rem.rfind(c, 20, max_chars) for c in ("，", ",", "、", " "))
                if cut <= 0:
                    cut = max_chars
                else:
                    cut += 1
                chunks.append(rem[:cut].strip())
                rem = rem[cut:].strip()
            if rem:
                buf = rem
            continue
        if not buf:
            buf = part
        elif len(buf) + len(part) <= max_chars:
            buf += part
        else:
            chunks.append(buf)
            buf = part
    if buf:
        chunks.append(buf)
    return chunks


def _resample_pcm16(raw: bytes, src_rate: int, dst_rate: int) -> bytes:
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


class Speaker(Protocol):
    def speak(self, text: str) -> None: ...
    def speak_long(self, text: str, *, append: bool = False) -> None: ...
    def stop(self) -> None: ...
    def is_echo(self, transcript: str) -> bool: ...
    def wait_idle(self, timeout_s: float = 8.0) -> None: ...
    def close(self) -> None: ...


class NullSpeaker:
    def speak(self, text: str) -> None:
        pass

    def speak_long(self, text: str, *, append: bool = False) -> None:
        pass

    def stop(self) -> None:
        pass

    def is_echo(self, transcript: str) -> bool:
        return False

    def wait_idle(self, timeout_s: float = 8.0) -> None:
        pass

    def close(self) -> None:
        pass


class _PCMPlayer:
    """Thread-safe 24kHz low-latency PCM output ring buffer (auto-resamples if device rejects 24kHz)."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stream = None
        self._device_rate = OUTPUT_RATE

    def open(self) -> None:
        if self._stream is not None:
            return
        import sounddevice as sd

        rate = OUTPUT_RATE
        try:
            sd.check_output_settings(samplerate=rate, channels=1, dtype="int16")
        except Exception:
            info = sd.query_devices(kind="output")
            rate = int(round(float(info.get("default_samplerate") or 48000)))
        self._device_rate = rate
        block = max(256, round(rate * 0.02))
        self._stream = sd.RawOutputStream(
            samplerate=rate,
            channels=1,
            dtype="int16",
            blocksize=block,
            latency="low",
            callback=self._callback,
        )
        self._stream.start()

    def _callback(self, outdata, frames, time_info, status) -> None:
        need = frames * 2
        with self._lock:
            chunk = self._buf[:need]
            del self._buf[:need]
        outdata[:] = bytes(chunk).ljust(need, b"\x00")

    def write(self, pcm24k: bytes) -> None:
        if not pcm24k:
            return
        if self._stream is None:
            self.open()
        data = pcm24k if self._device_rate == OUTPUT_RATE else _resample_pcm16(pcm24k, OUTPUT_RATE, self._device_rate)
        with self._lock:
            # Cap backlog to 60s to support smooth multi-sentence reading without runaway memory
            max_bytes = self._device_rate * 2 * 60
            if len(self._buf) + len(data) <= max_bytes:
                self._buf.extend(data)

    def has_audio(self) -> bool:
        with self._lock:
            return len(self._buf) > 0

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    def close(self) -> None:
        self.clear()
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.abort()
                stream.close()
            except Exception:
                pass


class _Interrupted(Exception):
    """Raised internally when a newer utterance or barge-in cancels playback."""


class CloudSpeaker:
    """Persistent Bailian Qwen3.8-Omni-Flash-Realtime cloud voice channel with <1ms barge-in."""

    def __init__(
        self,
        cfg: Config,
        *,
        enabled: bool = True,
        echo_window_s: float = 1.0,
        on_log=lambda _m: None,
        usage_tracker: UsageTracker | None = None,
    ) -> None:
        self.cfg = cfg
        self.enabled = enabled
        self.echo_window_s = echo_window_s
        self.on_log = on_log
        self._usage = usage_tracker

        self._player = _PCMPlayer()
        self._state_lock = threading.Lock()
        self._generation = 0
        self._last_spoken_norm = ""
        self._spoken_until = 0.0
        self._busy = False
        self._closed = False

        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[tuple[int, str] | None] | None = None
        self._cancel_ev: asyncio.Event | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

        if self.enabled:
            self._thread = threading.Thread(target=self._run_thread, name="fastdive-cloud-tts", daemon=True)
            self._thread.start()
            self._ready.wait(timeout=2.0)

    @staticmethod
    def _norm(text: str) -> str:
        return _NORM_RE.sub("", (text or "").lower())

    def speak(self, text: str) -> None:
        if not self.enabled or self._closed:
            return
        msg = clean_speech_text(text)
        if not msg:
            return
        with self._state_lock:
            self._generation += 1
            gen = self._generation
            self._last_spoken_norm = self._norm(msg)
            est_sec = max(0.8, len(msg) / 5.0)
            self._spoken_until = time.monotonic() + est_sec + self.echo_window_s
            self._busy = True
        self._player.clear()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._enqueue_on_loop, gen, msg, True)

    def speak_long(self, text: str, *, append: bool = False) -> None:
        """Read a longer explanation/summary aloud in smooth sentence chunks.

        When append=False, interrupts any prior playback and starts a new reading generation.
        When append=True, queues additional chunks onto the current reading generation without cutting off audio.
        """
        if not self.enabled or self._closed:
            return
        chunks = split_speech_chunks(text, max_chars=90)
        if not chunks:
            return
        with self._state_lock:
            if not append:
                self._generation += 1
            gen = self._generation
            joined = "".join(chunks)
            self._last_spoken_norm = self._norm(joined[-60:])
            est_sec = max(1.0, len(joined) / 4.8)
            self._spoken_until = max(self._spoken_until, time.monotonic() + est_sec + self.echo_window_s)
            self._busy = True
        if not append:
            self._player.clear()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            for idx, chunk in enumerate(chunks):
                loop.call_soon_threadsafe(self._enqueue_on_loop, gen, chunk, (not append and idx == 0))

    def stop(self) -> None:
        with self._state_lock:
            self._generation += 1
            self._busy = False
        self._player.clear()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._signal_cancel_on_loop)

    def is_echo(self, transcript: str) -> bool:
        """Return True if transcript looks like speaker loopback from our own recent cloud TTS."""
        q = self._norm(transcript)
        if not q or len(q) < 2:
            return False
        with self._state_lock:
            ref = self._last_spoken_norm
            until = self._spoken_until
        if not ref:
            return False
        if not self._player.has_audio() and time.monotonic() > until:
            return False
        if q in ref or ref in q:
            return True
        common = sum(1 for ch in set(q) if ch in ref)
        return (common / max(1, len(set(q)))) >= 0.72 and len(q) <= len(ref) + 4

    def wait_idle(self, timeout_s: float = 8.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._state_lock:
                busy = self._busy
            if not busy and not self._player.has_audio():
                return
            time.sleep(0.05)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.stop()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._shutdown_on_loop)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._player.close()

    def _enqueue_on_loop(self, gen: int, msg: str, interrupt: bool = True) -> None:
        if interrupt:
            if self._cancel_ev is not None:
                self._cancel_ev.set()
            if self._queue is not None:
                while not self._queue.empty():
                    try:
                        self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
        if self._queue is not None:
            self._queue.put_nowait((gen, msg))

    def _signal_cancel_on_loop(self) -> None:
        if self._cancel_ev is not None:
            self._cancel_ev.set()
        if self._queue is not None:
            while not self._queue.empty():
                try:
                    self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

    def _shutdown_on_loop(self) -> None:
        self._signal_cancel_on_loop()
        if self._queue is not None:
            self._queue.put_nowait(None)

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._queue = asyncio.Queue()
        self._cancel_ev = asyncio.Event()
        self._ready.set()
        try:
            loop.run_until_complete(self._worker())
        except Exception as exc:
            self.on_log(f"[TTS:warn] 云端播报线程已退出: {exc}")
        finally:
            loop.close()

    async def _open_tts_ws(self):
        from websockets.asyncio.client import connect

        class _NoRedirectConnect(connect):
            def process_redirect(self, exc: Any) -> Any:
                return exc

        ws = await _NoRedirectConnect(
            self.cfg.endpoint,
            additional_headers={"Authorization": f"Bearer {self.cfg.api_key}"},
            logger=_SILENT_LOG,
            open_timeout=9,
            close_timeout=0.5,
            compression=None,
            max_size=4 * 1024 * 1024,
        )
        # Wait session.created
        await self._expect_ws(ws, "session.created")
        session_cfg: dict[str, Any] = {
            "modalities": ["text", "audio"],
            "instructions": _SPEAKER_INSTRUCTIONS,
            "turn_detection": None,
        }
        if self.cfg.tts_voice:
            session_cfg["voice"] = self.cfg.tts_voice
        await ws.send(json.dumps({"type": "session.update", "session": session_cfg}, ensure_ascii=False))
        await self._expect_ws(ws, "session.updated")
        return ws

    @staticmethod
    async def _expect_ws(ws, target_type: str, timeout_s: float = 8.0) -> None:
        deadline = time.monotonic() + timeout_s
        for _ in range(64):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError(f"TTS 等待 {target_type} 超时")
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=rem))
            if msg.get("type") == target_type:
                return
            if msg.get("type") == "error":
                raise RuntimeError(str(msg.get("error")))

    async def _worker(self) -> None:
        ws = None
        turns = 0
        assert self._queue is not None and self._cancel_ev is not None
        # Background pre-warm so the very first utterance skips the ~150-350ms handshake.
        try:
            ws = await self._open_tts_ws()
        except Exception:
            ws = None
        try:
            while not self._closed:
                item = await self._queue.get()
                if item is None:
                    break
                gen, text = item
                with self._state_lock:
                    if gen != self._generation:
                        continue
                self._cancel_ev.clear()

                # Rotate TTS session every 12 utterances so history never drifts or bloats.
                if ws is not None and turns >= 12:
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    ws = None
                    turns = 0

                for attempt in range(2):
                    try:
                        if ws is None:
                            ws = await self._open_tts_ws()
                            turns = 0
                        await self._speak_once(ws, gen, text)
                        turns += 1
                        break
                    except _Interrupted:
                        if ws is not None:
                            try:
                                await ws.close()
                            except Exception:
                                pass
                            ws = None
                        break
                    except Exception as exc:
                        if ws is not None:
                            try:
                                await ws.close()
                            except Exception:
                                pass
                            ws = None
                        if attempt == 1:
                            self.on_log(f"[TTS:warn] 云端播报失败: {exc}")
                with self._state_lock:
                    if gen == self._generation:
                        self._busy = False
        finally:
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass

    async def _speak_once(self, ws, gen: int, text: str) -> None:
        assert self._cancel_ev is not None
        await ws.send(
            json.dumps(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                    },
                },
                ensure_ascii=False,
            )
        )
        await ws.send(json.dumps({"type": "response.create"}))

        deadline = time.monotonic() + 45.0
        while True:
            with self._state_lock:
                stale = gen != self._generation
            if stale or self._cancel_ev.is_set() or self._closed:
                try:
                    await ws.send(json.dumps({"type": "response.cancel"}))
                except Exception:
                    pass
                raise _Interrupted()

            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError("云端播报超时")
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=min(0.15, rem))
            except asyncio.TimeoutError:
                continue

            msg = json.loads(raw)
            kind = msg.get("type", "")
            if kind in ("response.audio.delta", "response.output_audio.delta"):
                delta = msg.get("delta") or ""
                if delta:
                    with self._state_lock:
                        if gen == self._generation:
                            pcm = base64.b64decode(delta)
                            self._player.write(pcm)
                            # Keep echo window fresh as real audio bytes stream in
                            self._spoken_until = max(
                                self._spoken_until,
                                time.monotonic() + len(pcm) / (OUTPUT_RATE * 2) + self.echo_window_s,
                            )
            elif kind == "response.done":
                if self._usage is not None:
                    resp_usage = (msg.get("response") or {}).get("usage")
                    if isinstance(resp_usage, dict):
                        self._usage.record("tts", self.cfg.model, resp_usage)
                return
            elif kind == "error":
                raise RuntimeError(str(msg.get("error")))
