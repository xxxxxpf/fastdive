"""Clean generic OpenAI-compatible Realtime WebSocket wire client.

Protocol guarantees:
- No HTTP redirects (never leaks Authorization header)
- compression=None, max_size=4MB
- 16kHz s16le mono PCM audio (20ms = 640B chunks)
- Supports both buffer-based (`input_image_buffer.append`) and item-based (`conversation.item.create` `input_image`) image delivery
- True streaming delta iteration (text + tool calls) and response.cancel
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from .config import Config

RATE = 16000
BLOCK_SAMPLES = 320  # 20 ms at 16 kHz
AUDIO_CHUNK_BYTES = BLOCK_SAMPLES * 2  # 640 bytes s16le mono
SILENCE_20MS_B64 = base64.b64encode(bytes(AUDIO_CHUNK_BYTES)).decode("ascii")
SILENCE_200MS_B64 = base64.b64encode(bytes(6400)).decode("ascii")

PCM_AUDIO_FORMAT = {
    "input": {
        "format": {
            "type": "pcm",
            "sample_rate": RATE,
            "sample_format": "s16le",
            "channels": 1,
        }
    }
}

_SILENT_LOG = logging.Logger("winddive.wire")
_SILENT_LOG.disabled = True


class WireError(RuntimeError):
    """Protocol, auth, quota, or connection error from Realtime WebSocket endpoint."""


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def build_audio_config(cfg: Config, *, noise_reduction: str | None = None) -> dict[str, Any]:
    """Build session.audio payload with optional server-native noise_reduction."""
    audio_input: dict[str, Any] = {
        "format": {
            "type": "pcm",
            "sample_rate": RATE,
            "sample_format": "s16le",
            "channels": 1,
        }
    }
    nr = (cfg.audio_noise_reduction if noise_reduction is None else noise_reduction or "").strip().lower()
    if nr in ("near_field", "far_field"):
        audio_input["noise_reduction"] = {"type": nr}
    return {"input": audio_input}


def build_vad(
    cfg: Config,
    *,
    vad_type: str | None = None,
    threshold: float | None = None,
) -> dict[str, Any]:
    vtype = (cfg.vad_type if vad_type is None else vad_type).strip().lower()
    if vtype not in ("server_vad", "semantic_vad"):
        vtype = "semantic_vad"
    thr = float(cfg.vad_threshold if threshold is None else threshold)
    return {
        "type": vtype,
        "threshold": round(max(0.0, min(1.0, thr)), 2),
        "silence_duration_ms": cfg.vad_silence_ms,
    }


def build_session_config(
    instructions: str,
    cfg: Config,
    *,
    tools: list[dict[str, Any]] | None = None,
    voice: bool = False,
) -> dict[str, Any]:
    """Build session.update payload matching OpenAI-compatible Realtime schema."""
    payload: dict[str, Any] = {
        "modalities": ["text", "audio"] if cfg.speak_replies else ["text"],
        "audio": build_audio_config(cfg),
        "instructions": instructions,
        "tools": list(tools or ()),
        "turn_detection": build_vad(cfg) if (voice and not cfg.ptt_enabled) else None,
        "input_audio_transcription": (
            {"model": cfg.asr_model} if (voice and cfg.transcript_enabled and cfg.asr_model) else None
        ),
    }
    if cfg.video_compact in ("none", "normal"):
        payload["video"] = {"input": {"representation_compact": cfg.video_compact}}
    return payload


@dataclass(frozen=True)
class StreamEvent:
    """Normalized event yielded while streaming a single response."""

    kind: str  # "text_delta" | "audio_delta" | "tool_call" | "done"
    text: str = ""
    audio_b64: str = ""
    call_id: str = ""
    name: str = ""
    arguments: str = ""
    response: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0


def extract_tool_calls(response: dict[str, Any]) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []
    for item in response.get("output") or ():
        if item.get("type") == "function_call" and item.get("status", "completed") == "completed":
            cid, name, args = item.get("call_id"), item.get("name"), item.get("arguments")
            if all(isinstance(v, str) and v for v in (cid, name, args)):
                calls.append((cid, name, args))
    return calls


def extract_text(response: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in response.get("output") or ():
        if item.get("type") == "message":
            for part in item.get("content") or ():
                if part.get("type") in ("text", "output_text") and isinstance(part.get("text"), str):
                    parts.append(part["text"])
    return "".join(parts)


class RealtimeWire:
    """Low-latency async wrapper over a single OpenAI-compatible Realtime WebSocket."""

    def __init__(self, socket: Any, cfg: Config, *, voice: bool = False):
        self.socket = socket
        self.cfg = cfg
        self.voice = voice
        self.writer = asyncio.Lock()
        self.opened_at = time.monotonic()
        self.images_sent = 0
        self.audio_packets = 0
        self.consumed_calls: set[str] = set()
        self._has_uncommitted_audio = False
        self._vad = build_vad(cfg)
        self._vad_enabled = bool(voice and not cfg.ptt_enabled)

    @property
    def age_seconds(self) -> float:
        return time.monotonic() - self.opened_at

    @property
    def needs_handoff(self) -> bool:
        return (
            self.age_seconds >= self.cfg.handoff_after_seconds
            or self.images_sent >= self.cfg.handoff_after_images
        )

    async def send(self, kind: str, **fields: Any) -> None:
        try:
            await self.socket.send(dumps({"type": kind, **fields}))
        except (OSError, TimeoutError) as exc:
            raise WireError(f"WebSocket 发送中断: {exc}") from exc
        except Exception as exc:
            if exc.__class__.__name__.startswith("ConnectionClosed"):
                raise WireError(f"WebSocket 连接已关闭: {exc}") from exc
            raise

    async def receive(self) -> dict[str, Any]:
        try:
            raw = await self.socket.recv()
        except (OSError, TimeoutError) as exc:
            raise WireError(f"WebSocket 接收中断: {exc}") from exc
        except Exception as exc:
            if exc.__class__.__name__.startswith("ConnectionClosed"):
                raise WireError(f"WebSocket 连接已关闭: {exc}") from exc
            raise
        msg = json.loads(raw)
        if msg.get("type") == "input_audio_buffer.committed":
            self._has_uncommitted_audio = False
        if msg.get("type") == "error":
            err = msg.get("error") or {}
            detail = str(err.get("message", "") if isinstance(err, dict) else err)
            low = detail.lower()
            if any(
                k in low
                for k in (
                    "append image before append audio",
                    "different input origin",
                    "cannot cancel response",
                    "no active response",
                )
            ):
                # Non-fatal race if server VAD auto-committed, overlapped, or L0 canceled before response.created
                return {"type": "winddive.ignored_error", "detail": detail}
            if any(
                k in low
                for k in (
                    "inappropriate content",
                    "data inspection",
                    "content_filter",
                )
            ):
                # Recoverable content moderation false-positive on a frame/utterance: never tear down the WS
                return {"type": "winddive.content_filtered", "detail": detail}
            if any(t in low for t in ("quota", "balance", "arrear", "rate limit", "insufficient")):
                raise WireError(f"API 额度不足或限流: {detail}")
            if "audio buffer" in low:
                raise WireError(f"音视频缓冲区错误: {detail}")
            raise WireError(f"Realtime 服务错误: {detail}")
        return msg

    async def expect(self, kind: str, timeout_s: float = 10.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        for _ in range(256):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise WireError(f"等待 {kind} 超时。")
            try:
                event = await asyncio.wait_for(self.receive(), timeout=rem)
            except asyncio.TimeoutError as exc:
                raise WireError(f"等待 {kind} 超时。") from exc
            if event.get("type") == kind:
                return event
        raise WireError(f"等待 {kind} 超时或事件过多。")

    async def update_turn_detection(
        self,
        *,
        vad_type: str | None = None,
        threshold: float | None = None,
        noise_reduction: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        """Hot-update server-side VAD threshold/type, enable/disable (for PTT), or noise_reduction."""
        if not self.voice:
            return
        cur_type = str(self._vad.get("type") or self.cfg.vad_type)
        cur_thr = float(self._vad.get("threshold", self.cfg.vad_threshold))
        new_vad = build_vad(
            self.cfg,
            vad_type=vad_type if vad_type is not None else cur_type,
            threshold=threshold if threshold is not None else cur_thr,
        )
        new_enabled = self._vad_enabled if enabled is None else bool(enabled)
        session_patch: dict[str, Any] = {"turn_detection": new_vad if new_enabled else None}
        if noise_reduction is not None:
            session_patch["audio"] = build_audio_config(self.cfg, noise_reduction=noise_reduction)
        async with self.writer:
            if self._has_uncommitted_audio:
                await self.send("input_audio_buffer.clear")
                self._has_uncommitted_audio = False
            self._vad = new_vad
            self._vad_enabled = new_enabled
            await self.send("session.update", session=session_patch)

    async def update_instructions(self, instructions: str) -> None:
        """Refresh system instructions on a pre-warmed standby connection right at 0ms cutover."""
        async with self.writer:
            if self._has_uncommitted_audio:
                await self.send("input_audio_buffer.clear")
                self._has_uncommitted_audio = False
            await self.send("session.update", session={"instructions": instructions})

    async def send_text(self, text: str) -> None:
        async with self.writer:
            await self.send(
                "conversation.item.create",
                item={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            )

    async def send_tool_output(self, call_id: str, body: dict[str, Any]) -> None:
        async with self.writer:
            await self.send(
                "conversation.item.create",
                item={
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": dumps(body),
                },
            )

    async def append_audio(self, pcm_bytes: bytes) -> None:
        async with self.writer:
            await self.send(
                "input_audio_buffer.append",
                audio=base64.b64encode(pcm_bytes).decode("ascii"),
            )
            self._has_uncommitted_audio = True
            self.audio_packets += 1

    async def append_image(self, jpeg: bytes) -> None:
        """Append a screen frame using configured Realtime image mode ("buffer" or "item")."""
        b64 = base64.b64encode(jpeg).decode("ascii")
        async with self.writer:
            if self.cfg.realtime_image_mode == "item":
                await self.send(
                    "conversation.item.create",
                    item={
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"}],
                    },
                )
            else:
                await self.send("input_audio_buffer.append", audio=SILENCE_20MS_B64)
                self._has_uncommitted_audio = True
                self.audio_packets += 1
                await self.send("input_image_buffer.append", image=b64)
            self.images_sent += 1

    async def commit_image(self, jpeg: bytes | None) -> None:
        """Commit an image frame according to configured Realtime image mode."""
        if not jpeg:
            return
        b64 = base64.b64encode(jpeg).decode("ascii")
        async with self.writer:
            if self.cfg.realtime_image_mode == "item":
                await self.send(
                    "conversation.item.create",
                    item={
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"}],
                    },
                )
                self.images_sent += 1
                return
            if self._vad_enabled:
                if self._has_uncommitted_audio:
                    await self.send("input_audio_buffer.clear")
                    self._has_uncommitted_audio = False
                await self.send("session.update", session={"turn_detection": None})
            await self.send("input_audio_buffer.append", audio=SILENCE_200MS_B64)
            await self.send("input_image_buffer.append", image=b64)
            self.images_sent += 1
            await self.send("input_audio_buffer.commit")
            self._has_uncommitted_audio = False
            if self._vad_enabled:
                await self.send("session.update", session={"turn_detection": self._vad})

    async def commit_audio_and_request(self) -> bool:
        """Instantly commit buffered PTT speech and trigger response (~500ms faster than trailing silence)."""
        async with self.writer:
            if not self._has_uncommitted_audio:
                return False
            if self._vad_enabled:
                await self.send("session.update", session={"turn_detection": None})
            await self.send("input_audio_buffer.commit")
            self._has_uncommitted_audio = False
            await self.send("response.create")
            if self._vad_enabled:
                await self.send("session.update", session={"turn_detection": self._vad})
            return True

    async def commit_and_request(self, jpeg: bytes | None, text: str) -> None:
        """Atomically commit image + send receipt text + request response under one writer lock.

        Prevents mic PCM chunks or ambient frames from interleaving mid-turn in voice mode.
        """
        async with self.writer:
            if self.cfg.realtime_image_mode == "item":
                content: list[dict[str, Any]] = []
                if jpeg:
                    b64 = base64.b64encode(jpeg).decode("ascii")
                    content.append({"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"})
                    self.images_sent += 1
                content.append({"type": "input_text", "text": text})
                await self.send(
                    "conversation.item.create",
                    item={"type": "message", "role": "user", "content": content},
                )
                await self.send("response.create")
                return
            if self._vad_enabled:
                if self._has_uncommitted_audio:
                    await self.send("input_audio_buffer.clear")
                    self._has_uncommitted_audio = False
                await self.send("session.update", session={"turn_detection": None})
            if jpeg:
                await self.send("input_audio_buffer.append", audio=SILENCE_200MS_B64)
                await self.send(
                    "input_image_buffer.append",
                    image=base64.b64encode(jpeg).decode("ascii"),
                )
                self.images_sent += 1
                await self.send("input_audio_buffer.commit")
                self._has_uncommitted_audio = False
            await self.send(
                "conversation.item.create",
                item={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            )
            await self.send("response.create")
            if self._vad_enabled:
                await self.send("session.update", session={"turn_detection": self._vad})

    async def request_response(self) -> None:
        async with self.writer:
            await self.send("response.create")

    async def cancel_response(self) -> None:
        async with self.writer:
            await self.send("response.cancel")

    async def stream_response(self, timeout_s: float = 15.0) -> AsyncIterator[StreamEvent]:
        """Yield text deltas & tool calls immediately as packets arrive (no waiting for response.done)."""
        started = time.perf_counter()
        response_id: str | None = None
        seen_text_delta = False

        async with asyncio.timeout(timeout_s):
            while True:
                event = await self.receive()
                kind = event.get("type", "")
                elapsed_ms = (time.perf_counter() - started) * 1000.0

                if kind == "response.created":
                    rid = (event.get("response") or {}).get("id")
                    if rid and response_id is None:
                        response_id = rid
                    continue

                if response_id is not None:
                    ev_rid = event.get("response_id") or (event.get("response") or {}).get("id")
                    if ev_rid and ev_rid != response_id:
                        continue

                if kind in ("response.text.delta", "response.output_text.delta"):
                    delta = event.get("delta")
                    if isinstance(delta, str) and delta:
                        seen_text_delta = True
                        yield StreamEvent(kind="text_delta", text=delta, elapsed_ms=elapsed_ms)
                    continue

                if kind in ("response.audio.delta", "response.output_audio.delta"):
                    delta = event.get("delta")
                    if isinstance(delta, str) and delta:
                        yield StreamEvent(kind="audio_delta", audio_b64=delta, elapsed_ms=elapsed_ms)
                    continue

                if kind == "response.done":
                    resp = event.get("response") or {}
                    status = resp.get("status", "completed")
                    if status == "cancelled":
                        yield StreamEvent(kind="done", response=resp, elapsed_ms=elapsed_ms)
                        return
                    if status != "completed":
                        raise WireError(f"Realtime 响应未完整结束: status={status}")
                    # Fallback: if server sent no streaming deltas, emit full text once.
                    if not seen_text_delta:
                        full_text = extract_text(resp)
                        if full_text:
                            yield StreamEvent(kind="text_delta", text=full_text, elapsed_ms=elapsed_ms)
                    for cid, name, args in extract_tool_calls(resp):
                        if cid not in self.consumed_calls:
                            self.consumed_calls.add(cid)
                            yield StreamEvent(
                                kind="tool_call",
                                call_id=cid,
                                name=name,
                                arguments=args,
                                elapsed_ms=elapsed_ms,
                            )
                    yield StreamEvent(kind="done", response=resp, elapsed_ms=elapsed_ms)
                    return


@asynccontextmanager
async def open_wire(
    cfg: Config,
    instructions: str,
    *,
    tools: list[dict[str, Any]] | None = None,
    voice: bool = False,
) -> AsyncIterator[RealtimeWire]:
    """Open a verified OpenAI-compatible Realtime WebSocket (no redirects, no compression)."""
    cfg.validate()
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus, WebSocketException

    class _NoRedirectConnect(connect):
        def process_redirect(self, exc: Any) -> Any:
            return exc

    session_cfg = build_session_config(instructions, cfg, tools=tools, voice=voice)
    try:
        async with _NoRedirectConnect(
            cfg.endpoint,
            additional_headers=cfg.realtime_ws_headers,
            logger=_SILENT_LOG,
            open_timeout=9,
            close_timeout=0.5,
            compression=None,
            max_size=4 * 1024 * 1024,
        ) as ws:
            wire = RealtimeWire(ws, cfg, voice=voice)
            await wire.expect("session.created")
            await wire.send("session.update", session=session_cfg)
            await wire.expect("session.updated")
            yield wire
    except InvalidStatus as exc:
        raise WireError(f"Realtime 握手失败 HTTP {exc.response.status_code}，请核对地址/密钥/权限。") from None
    except (WebSocketException, OSError, TimeoutError) as exc:
        raise WireError(f"Realtime 连接异常: {exc}") from None
