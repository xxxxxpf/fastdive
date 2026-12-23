"""LiteDive Local Protocol v1 WebSocket client (Binary 0x01/0x02/0x03 + JSON Control).

Connects to local/LAN `litedive-gateway` (:8080/ws) with:
- TCP_NODELAY=1 and compression=None (eliminates Nagle / Delayed-ACK stalls)
- Zero Base64 overhead for PCM audio and full/delta JPEG frames
- Zero silence padding / zero 24-frame forced session handoff
- Native asr.partial subtitles, asr.final transcripts, streaming dsl.delta, and instant turn.cancel
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
import struct
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from .config import Config
from .wire import WireError

BIN_PCM = 0x01
BIN_FULL_JPEG = 0x02
BIN_DELTA_JPEG = 0x03

_SILENT_LOG = logging.Logger("litedive.local_wire")
_SILENT_LOG.disabled = True


def frame_hash8(jpeg_bytes: bytes) -> bytes:
    """Fast 8-byte content fingerprint for zero-upload static-frame reuse."""
    return hashlib.blake2b(jpeg_bytes, digest_size=8).digest()


def _enable_nodelay(ws: Any) -> None:
    try:
        transport = getattr(ws, "transport", None)
        sock = transport.get_extra_info("socket") if transport is not None else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


class AuthQuotaError(WireError):
    """Non-retryable authentication or token quota rejection from the gateway."""

    def __init__(self, message: str, *, code: str = "auth_failed", quota: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.quota = quota or {}


class LocalWire:
    """Low-latency async wrapper over LiteDive Local Protocol v1 WebSocket."""

    def __init__(self, ws: Any, cfg: Config, *, session_id: str) -> None:
        self.ws = ws
        self.cfg = cfg
        self.session_id = session_id
        self.writer = asyncio.Lock()
        self.opened_at = time.monotonic()
        self.last_frame_hash: bytes = b""
        self.model_name: str = ""
        self.asr_name: str = ""
        self.key_name: str = ""
        self.quota: dict[str, Any] = {}
        self._turn_seq: int = 0

    def next_turn_id(self) -> int:
        self._turn_seq += 1
        return self._turn_seq

    async def send_json(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        async with self.writer:
            try:
                await self.ws.send(raw)
            except Exception as exc:
                raise WireError(f"本地网关 WebSocket 发送失败: {exc}") from exc

    async def send_binary(self, data: bytes) -> None:
        async with self.writer:
            try:
                await self.ws.send(data)
            except Exception as exc:
                raise WireError(f"本地网关 Binary 发送失败: {exc}") from exc

    async def send_pcm(self, turn_id: int, pcm: bytes) -> None:
        if not pcm:
            return
        await self.send_binary(bytes([BIN_PCM]) + struct.pack(">I", turn_id) + pcm)

    async def send_full_image(self, turn_id: int, jpeg: bytes, h8: bytes | None = None) -> bytes:
        digest = h8 if (h8 and len(h8) == 8) else frame_hash8(jpeg)
        self.last_frame_hash = digest
        await self.send_binary(bytes([BIN_FULL_JPEG]) + struct.pack(">I", turn_id) + digest + jpeg)
        return digest

    async def send_delta_image(
        self,
        turn_id: int,
        roi: tuple[int, int, int, int],
        jpeg: bytes,
    ) -> None:
        x0, y0, x1, y1 = (max(0, min(1000, int(v))) for v in roi)
        header = bytes([BIN_DELTA_JPEG]) + struct.pack(">IHHHH", turn_id, x0, y0, x1, y1)
        await self.send_binary(header + jpeg)

    async def speech_start(
        self,
        turn_id: int,
        *,
        app: str = "",
        title: str = "",
        has_image: bool = True,
        frame_hash_hex: str = "",
        steering: bool = False,
    ) -> None:
        await self.send_json(
            {
                "type": "speech.start",
                "turn_id": turn_id,
                "app": app,
                "title": title,
                "has_image": has_image,
                "frame_hash": frame_hash_hex,
                "steering": steering,
            }
        )

    async def speech_pause(self, turn_id: int) -> None:
        await self.send_json({"type": "speech.pause", "turn_id": turn_id})

    async def speech_resume(self, turn_id: int) -> None:
        await self.send_json({"type": "speech.resume", "turn_id": turn_id})

    async def speech_end(self, turn_id: int) -> None:
        await self.send_json({"type": "speech.end", "turn_id": turn_id})

    async def turn_step(
        self,
        turn_id: int,
        *,
        step: int,
        receipt: str,
        app: str = "",
        title: str = "",
        image_kind: str = "full",
        frame_hash_hex: str = "",
        roi: tuple[int, int, int, int] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "type": "turn.step",
            "turn_id": turn_id,
            "step": step,
            "receipt": receipt,
            "app": app,
            "title": title,
            "image_kind": image_kind,
            "frame_hash": frame_hash_hex,
        }
        if roi is not None:
            payload["roi"] = [int(v) for v in roi]
        await self.send_json(payload)

    async def turn_cancel(self, turn_id: int, reason: str = "barge_in") -> None:
        await self.send_json({"type": "turn.cancel", "turn_id": turn_id, "reason": reason})

    async def session_reset(self) -> None:
        await self.send_json({"type": "session.reset"})

    async def notify_speaker_echo(self, text: str) -> None:
        if text:
            await self.send_json({"type": "speaker.echo", "text": text})

    async def notify_confirm_state(self, pending: bool) -> None:
        await self.send_json({"type": "confirm.state", "pending": bool(pending)})

    async def receive(self) -> dict[str, Any]:
        try:
            raw = await self.ws.recv()
        except Exception as exc:
            raise WireError(f"本地网关 WebSocket 接收中断: {exc}") from exc
        if isinstance(raw, bytes):
            return {"type": "binary", "data": raw}
        return json.loads(raw)


@asynccontextmanager
async def open_local_wire(
    cfg: Config,
    instructions: str,
    *,
    session_id: str = "",
    os_name: str = "",
) -> AsyncIterator[LocalWire]:
    """Open a TCP_NODELAY LiteDive Local Protocol v1 WebSocket and perform session.init handshake."""
    import sys
    import websockets

    url = cfg.local_ws_url
    sid = session_id or f"ld-{uuid.uuid4().hex[:10]}"
    plat = os_name or ("darwin" if sys.platform == "darwin" else "win32")
    headers: dict[str, str] = {}
    if cfg.local_api_key:
        headers["Authorization"] = f"Bearer {cfg.local_api_key}"

    ws = await websockets.connect(
        url,
        additional_headers=headers or None,
        compression=None,
        max_size=4 * 1024 * 1024,
        open_timeout=10,
        close_timeout=5,
        ping_interval=20,
        ping_timeout=20,
        logger=_SILENT_LOG,
    )
    _enable_nodelay(ws)
    wire = LocalWire(ws, cfg, session_id=sid)
    try:
        await wire.send_json(
            {
                "type": "session.init",
                "session_id": sid,
                "os": plat,
                "instructions": instructions,
                "asr_model": cfg.local_asr_model or "1.7b",
                "api_key": cfg.local_api_key,
            }
        )
        ready = await asyncio.wait_for(wire.receive(), timeout=10.0)
        if ready.get("type") == "error":
            code = str(ready.get("code") or "auth_failed")
            msg = str(ready.get("message") or f"网关拒绝连接: {ready}")
            if code in ("auth_failed", "key_disabled", "quota_exceeded", "session_limit"):
                raise AuthQuotaError(msg, code=code, quota=ready.get("quota") if isinstance(ready.get("quota"), dict) else {})
            raise WireError(msg)
        if ready.get("type") != "session.ready":
            raise WireError(f"本地网关握手失败: {ready}")
        wire.model_name = str(ready.get("model") or "")
        wire.asr_name = str(ready.get("asr") or "")
        wire.key_name = str(ready.get("key_name") or "")
        if isinstance(ready.get("quota"), dict):
            wire.quota = dict(ready["quota"])
        yield wire
    finally:
        try:
            await ws.close()
        except Exception:
            pass
