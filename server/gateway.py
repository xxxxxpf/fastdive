"""LiteDive Local Gateway Server (single port :8080).

Serves both:
  1. WS   /ws                  — LiteDive Local Protocol v1 (Binary 0x01/0x02/0x03 + JSON Control)
  2. POST /v1/chat/completions — Slow-Brain SSE proxy to SGLang Qwen4 (enable_thinking=True, concurrency-capped)
  3. GET  /health              — Live status of Gateway, Qwen4 (:30000), Qwen3-ASR (:30001)

Features from plan.md:
- TCP_NODELAY=1 on accepted WebSocket sockets
- Speech-start image pre-push -> immediate SGLang /generate max_tokens=1 RadixCache pre-warm
- Dual-threshold VAD speculative pre-inference: speech.pause computes ASR+DSL buffered, speech.end flushes in 0ms, speech.resume aborts immediately
- Long-utterance (>=2.0s) live asr.partial subtitles for client HUD
- <0.2ms deterministic Fast-Path bypass & <0.5ms ASR noise/TTS-echo filtering
- O(1) single-image + pure-text prefix tree per session + Soft Steering + Turn Epoch cancellation
- System prompt warm-pin every 60s against LRU eviction
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import socket
import struct
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from .admin_store import AdminStore, load_or_create_admin_token
from .admin_ui import render_admin_html
from .fast_path import is_ignorable_transcript, is_stop_utterance, match_fast_path
from .session import DEFAULT_LOCAL_INSTRUCTIONS, SessionState, TurnBuffer
from .sglang_client import SGLangASRClient, SGLangQwen4Client

logging.basicConfig(
    level=os.environ.get("LITEDIVE_LOG_LEVEL", "INFO").upper(),
    format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("litedive.gateway")

# Binary frame headers (plan.md §4.1)
BIN_PCM = 0x01
BIN_FULL_JPEG = 0x02
BIN_DELTA_JPEG = 0x03

QWEN4_URL = os.environ.get("SGLANG_QWEN4_URL", "http://127.0.0.1:30000")
QWEN4_MODEL = os.environ.get("SGLANG_QWEN4_MODEL", "qwen4-35b-a3b")
ASR_URL = os.environ.get("SGLANG_ASR_URL", "http://127.0.0.1:30001")
ASR_MODEL = os.environ.get("SGLANG_ASR_MODEL", "qwen3-asr-1.7b")
SLOW_CONCURRENCY = int(os.environ.get("LITEDIVE_SLOW_CONCURRENCY", "2"))
WARM_PIN_INTERVAL_S = float(os.environ.get("LITEDIVE_WARM_PIN_SECONDS", "60"))
REQUIRE_AUTH = os.environ.get("LITEDIVE_REQUIRE_AUTH", "1").strip().lower() not in ("0", "false", "no", "off")

qwen4_client: SGLangQwen4Client | None = None
asr_client: SGLangASRClient | None = None
admin_store: AdminStore | None = None
admin_token: str = ""
sessions: dict[str, SessionState] = {}
active_handlers: dict[str, "_WSConnectionHandler"] = {}
_warm_pin_task: asyncio.Task | None = None


def _extract_bearer_or_key(headers: Any, query_params: Any = None) -> str:
    auth = str(headers.get("authorization") or headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    xkey = str(headers.get("x-api-key") or headers.get("X-API-Key") or "").strip()
    if xkey:
        return xkey
    if query_params is not None:
        qk = str(query_params.get("api_key") or "").strip()
        if qk:
            return qk
    return ""


def _check_admin_auth(request: Request) -> bool:
    if not admin_token:
        return False
    tok = str(request.headers.get("x-admin-token") or "").strip()
    if not tok:
        auth = str(request.headers.get("authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
    if not tok:
        tok = str(request.query_params.get("token") or "").strip()
    return bool(tok) and secrets.compare_digest(tok, admin_token)


def _live_sessions_snapshot() -> list[dict[str, Any]]:
    now = time.time()
    out: list[dict[str, Any]] = []
    for sid, h in list(active_handlers.items()):
        out.append(
            {
                "session_id": sid,
                "key_id": h.key_id,
                "key_name": h.key_name,
                "os": h.session.os_name,
                "connected_at": h.connected_at,
                "uptime_s": round(max(0.0, now - h.connected_at), 1),
                "turns": h.session_turns,
                "session_tokens": h.session_tokens,
                "last_app": h.session.last_app,
                "state": "inferring" if (h._gen_task is not None and not h._gen_task.done()) else "idle",
            }
        )
    out.sort(key=lambda x: x["connected_at"], reverse=True)
    return out


def _enable_tcp_nodelay(ws: WebSocket) -> None:
    """Best-effort TCP_NODELAY=1 on underlying asyncio transport to eliminate 40-200ms Nagle delays."""
    try:
        transport = getattr(ws, "_transport", None)
        if transport is None:
            scope_ext = ws.scope.get("transport") if isinstance(ws.scope, dict) else None
            transport = scope_ext
        sock = transport.get_extra_info("socket") if transport is not None else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


async def _warm_pin_loop() -> None:
    while True:
        await asyncio.sleep(WARM_PIN_INTERVAL_S)
        if qwen4_client is not None:
            # Pin default instructions + any active session's custom instructions
            pinned = {DEFAULT_LOCAL_INSTRUCTIONS}
            for sess in list(sessions.values()):
                pinned.add(sess.instructions)
            for inst in list(pinned)[:4]:
                await qwen4_client.warm_pin_system(inst)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global qwen4_client, asr_client, admin_store, admin_token, _warm_pin_task
    admin_store = AdminStore()
    admin_token = load_or_create_admin_token()
    default_key = admin_store.ensure_default_key()
    if default_key:
        log.info(
            "Bootstrapped default owner API key: name=%s id=%s limit=%d",
            default_key["name"],
            default_key["id"],
            default_key["token_limit"],
        )
    qwen4_client = SGLangQwen4Client(
        base_url=QWEN4_URL,
        model_name=QWEN4_MODEL,
        max_slow_concurrency=SLOW_CONCURRENCY,
    )
    asr_client = SGLangASRClient(base_url=ASR_URL, model_name=ASR_MODEL)
    log.info(
        "Gateway starting: Qwen4=%s ASR=%s slow_cap=%d auth=%s db=%s",
        QWEN4_URL,
        ASR_URL,
        SLOW_CONCURRENCY,
        "REQUIRED" if REQUIRE_AUTH else "OPEN",
        admin_store.db_path,
    )
    # Non-blocking warmup
    asyncio.create_task(asr_client.warmup())
    _warm_pin_task = asyncio.create_task(_warm_pin_loop())
    try:
        yield
    finally:
        if _warm_pin_task is not None:
            _warm_pin_task.cancel()
        if qwen4_client is not None:
            await qwen4_client.close()
        if asr_client is not None:
            await asr_client.close()
        if admin_store is not None:
            admin_store.close()


app = FastAPI(title="LiteDive Local Gateway", version="1.0.0", lifespan=lifespan)


@app.get("/health")
async def health() -> JSONResponse:
    assert qwen4_client is not None and asr_client is not None
    q4_h, asr_h = await asyncio.gather(qwen4_client.health(), asr_client.health())
    ok = bool(q4_h.get("ok") and asr_h.get("ok"))
    return JSONResponse(
        status_code=200 if ok else 503,
        content={
            "ok": ok,
            "qwen4": q4_h,
            "asr": asr_h,
            "active_sessions": len(sessions),
            "slow_inflight": qwen4_client.slow_inflight,
        },
    )


@app.post("/v1/chat/completions")
async def slow_brain_chat(request: Request):
    """Slow-brain OpenAI-compatible Chat Completions endpoint on the same :6006 port."""
    assert qwen4_client is not None and admin_store is not None
    raw_key = _extract_bearer_or_key(request.headers, request.query_params)
    key_id = "anonymous"
    key_name = "匿名用户"
    if REQUIRE_AUTH:
        ok, code, err_msg, krow = admin_store.authenticate(raw_key)
        if not ok:
            status_code = 429 if code == "quota_exceeded" else (403 if code == "key_disabled" else 401)
            return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": err_msg}})
        assert krow is not None
        key_id = str(krow["id"])
        key_name = str(krow["name"])
    elif raw_key:
        krow = admin_store.get_key_by_secret(raw_key)
        if krow is not None:
            key_id = str(krow["id"])
            key_name = str(krow["name"])

    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body"})

    # Optional shared-context injection from the active voice session
    sess_id = request.headers.get("X-LiteDive-Session", "").strip()
    os_name = ""
    if sess_id and sess_id in sessions:
        os_name = sessions[sess_id].os_name
        ctx = sessions[sess_id].recent_context_for_slow_brain()
        msgs = body.get("messages")
        if ctx and isinstance(msgs, list) and msgs:
            if msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
                msgs[0] = {
                    **msgs[0],
                    "content": msgs[0]["content"] + f"\n\n[近期操控上下文]\n{ctx}",
                }

    def _record_slow_usage(usage: dict[str, Any], ttft_ms: float, total_ms: float) -> None:
        if admin_store is None:
            return
        p_tok = int(usage.get("prompt_tokens") or 0)
        c_tok = int(usage.get("completion_tokens") or 0)
        det = usage.get("prompt_tokens_details") or {}
        ca_tok = int(det.get("cached_tokens") or 0) if isinstance(det, dict) else 0
        tps = round(c_tok / max(0.01, (total_ms - ttft_ms) / 1000.0), 1) if (c_tok > 0 and total_ms > ttft_ms) else 0.0
        admin_store.record_usage(
            key_id=key_id,
            key_name=key_name,
            session_id=sess_id,
            os_name=os_name,
            kind="slow",
            model=QWEN4_MODEL,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cached_tokens=ca_tok,
            ttft_ms=ttft_ms,
            total_ms=total_ms,
            tps=tps,
            status="completed",
        )
        if sess_id and sess_id in active_handlers:
            active_handlers[sess_id].session_tokens += (p_tok + c_tok)

    if body.get("stream", True):
        return StreamingResponse(
            qwen4_client.proxy_slow_chat_stream(body, on_complete=_record_slow_usage),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    t0 = time.perf_counter()
    data = await qwen4_client.proxy_slow_chat_once(body)
    total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    if isinstance(data, dict) and isinstance(data.get("usage"), dict):
        _record_slow_usage(data["usage"], total_ms, total_ms)
    return JSONResponse(content=data)


# ── Admin Visual Dashboard & API Key Management ──────────────────────────────


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard_page() -> HTMLResponse:
    return HTMLResponse(content=render_admin_html())


@app.post("/admin/api/login")
async def admin_login(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        body = {}
    tok = str((body or {}).get("token") or "").strip()
    if not tok or not admin_token or not secrets.compare_digest(tok, admin_token):
        return JSONResponse(status_code=401, content={"ok": False, "error": "管理密码错误"})
    return JSONResponse(content={"ok": True})


@app.get("/admin/api/overview")
async def admin_overview(request: Request) -> JSONResponse:
    if not _check_admin_auth(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    assert admin_store is not None and qwen4_client is not None and asr_client is not None
    range_key = str(request.query_params.get("range") or "24h")
    filter_key_id = str(request.query_params.get("key_id") or "").strip()
    q4_h, asr_h = await asyncio.gather(qwen4_client.health(), asr_client.health())
    data = admin_store.get_dashboard_data(
        range_key=range_key,
        filter_key_id=filter_key_id,
        live_sessions=_live_sessions_snapshot(),
        slow_inflight=qwen4_client.slow_inflight,
        backend_health={"qwen4": q4_h, "asr": asr_h, "gateway_ok": True, "auth_required": REQUIRE_AUTH},
    )
    return JSONResponse(content=data)


@app.get("/admin/api/keys")
async def admin_list_keys(request: Request) -> JSONResponse:
    if not _check_admin_auth(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    assert admin_store is not None
    data = admin_store.get_dashboard_data(live_sessions=_live_sessions_snapshot())
    return JSONResponse(content={"keys": data["keys"]})


@app.post("/admin/api/keys")
async def admin_create_key(request: Request) -> JSONResponse:
    if not _check_admin_auth(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    assert admin_store is not None
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "Invalid JSON"})
    try:
        key_obj = admin_store.create_key(
            name=str(body.get("name") or "新用户"),
            note=str(body.get("note") or ""),
            token_limit=int(body.get("token_limit") if body.get("token_limit") is not None else 1_000_000),
            max_sessions=int(body.get("max_sessions") if body.get("max_sessions") is not None else 3),
        )
        return JSONResponse(status_code=201, content={"ok": True, "key": key_obj})
    except Exception as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})


@app.patch("/admin/api/keys/{key_id}")
async def admin_update_key(key_id: str, request: Request) -> JSONResponse:
    if not _check_admin_auth(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    assert admin_store is not None
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "Invalid JSON"})
    updated = admin_store.update_key(
        key_id,
        name=str(body["name"]) if "name" in body and body["name"] is not None else None,
        note=str(body["note"]) if "note" in body and body["note"] is not None else None,
        token_limit=int(body["token_limit"]) if "token_limit" in body and body["token_limit"] is not None else None,
        add_tokens=int(body["add_tokens"]) if "add_tokens" in body and body["add_tokens"] is not None else None,
        max_sessions=int(body["max_sessions"]) if "max_sessions" in body and body["max_sessions"] is not None else None,
        enabled=bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else None,
        reset_used=bool(body.get("reset_used", False)),
    )
    if updated is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Key not found"})
    # If key was disabled, proactively notify & kick active sessions using this key
    if not updated["enabled"]:
        for sid, h in list(active_handlers.items()):
            if h.key_id == key_id:
                asyncio.create_task(h.kick("API Key 已被管理员禁用"))
    return JSONResponse(content={"ok": True, "key": updated})


@app.delete("/admin/api/keys/{key_id}")
async def admin_delete_key(key_id: str, request: Request) -> JSONResponse:
    if not _check_admin_auth(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    assert admin_store is not None
    ok = admin_store.delete_key(key_id)
    if not ok:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Key not found"})
    for sid, h in list(active_handlers.items()):
        if h.key_id == key_id:
            asyncio.create_task(h.kick("API Key 已被管理员删除"))
    return JSONResponse(content={"ok": True})


@app.get("/admin/api/keys/{key_id}/history")
async def admin_key_history(key_id: str, request: Request) -> JSONResponse:
    if not _check_admin_auth(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    assert admin_store is not None
    qp = request.query_params
    try:
        limit = int(qp.get("limit") or 50)
        offset = int(qp.get("offset") or 0)
        days = int(qp.get("days") or 0)
    except ValueError:
        limit, offset, days = 50, 0, 0
    kind = str(qp.get("kind") or "").strip()
    data = admin_store.get_key_history(key_id, limit=limit, offset=offset, kind=kind, days=days)
    if data is None:
        return JSONResponse(status_code=404, content={"error": "Key not found"})
    return JSONResponse(content=data)


@app.post("/admin/api/sessions/{session_id}/kick")
async def admin_kick_session(session_id: str, request: Request) -> JSONResponse:
    if not _check_admin_auth(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    h = active_handlers.get(session_id)
    if h is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Session not found"})
    await h.kick("会话已被管理员断开")
    return JSONResponse(content={"ok": True})


class _WSConnectionHandler:
    """Manages one LiteDive client WebSocket session."""

    def __init__(self, ws: WebSocket, *, handshake_api_key: str = "") -> None:
        self.ws = ws
        self.send_lock = asyncio.Lock()
        self.session: SessionState = SessionState(session_id=f"anon-{uuid.uuid4().hex[:8]}")
        self.handshake_api_key: str = handshake_api_key
        self.authenticated: bool = not REQUIRE_AUTH
        self.key_id: str = "anonymous"
        self.key_name: str = "匿名用户"
        self.connected_at: float = time.time()
        self.session_turns: int = 0
        self.session_tokens: int = 0
        self._prewarm_task: asyncio.Task | None = None
        self._spec_task: asyncio.Task | None = None
        self._gen_task: asyncio.Task | None = None
        self._partial_task: asyncio.Task | None = None
        self._closed = False

    async def kick(self, reason: str = "会话已被管理员断开") -> None:
        await self.send_json({"type": "error", "code": "session_kicked", "message": reason})
        self._closed = True
        try:
            await self.ws.close(code=4403, reason=reason[:120])
        except Exception:
            pass

    def _check_live_quota(self) -> tuple[bool, str, str, dict[str, Any]]:
        if not REQUIRE_AUTH or not self.key_id or self.key_id == "anonymous" or admin_store is None:
            return True, "", "", {}
        return admin_store.check_quota(self.key_id)

    def _record_turn_usage(
        self,
        *,
        kind: str,
        metrics: dict[str, Any],
        status: str = "completed",
    ) -> dict[str, Any]:
        if admin_store is None:
            return {}
        p_tok = int(metrics.get("prompt_tokens") or 0)
        c_tok = int(metrics.get("completion_tokens") or 0)
        ca_tok = int(metrics.get("cached_tokens") or 0)
        snap = admin_store.record_usage(
            key_id=self.key_id,
            key_name=self.key_name,
            session_id=self.session.session_id,
            os_name=self.session.os_name,
            kind=kind,
            model=QWEN4_MODEL,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cached_tokens=ca_tok,
            asr_ms=float(metrics.get("asr_ms") or 0.0),
            ttft_ms=float(metrics.get("ttft_ms") or 0.0),
            total_ms=float(metrics.get("total_ms") or 0.0),
            tps=float(metrics.get("decode_tps") or 0.0),
            status=status,
        )
        self.session_turns += 1
        self.session_tokens += (p_tok + c_tok)
        return snap

    async def send_json(self, obj: dict[str, Any]) -> None:
        if self._closed:
            return
        async with self.send_lock:
            try:
                await self.ws.send_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
            except Exception:
                self._closed = True

    async def _abort_task_and_rid(self, task: asyncio.Task | None, rid: str) -> None:
        assert qwen4_client is not None
        if rid:
            asyncio.create_task(qwen4_client.abort(rid))
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _cancel_inflight(self, *, keep_prewarm: bool = False) -> None:
        turn = self.session.active_turn
        if not keep_prewarm:
            pre_rid = turn.prewarm_rid if turn else ""
            await self._abort_task_and_rid(self._prewarm_task, pre_rid)
            self._prewarm_task = None
        spec_rid = turn.spec_rid if turn else ""
        await self._abort_task_and_rid(self._spec_task, spec_rid)
        self._spec_task = None
        await self._abort_task_and_rid(self._gen_task, self.session.active_gen_rid)
        self._gen_task = None
        self.session.active_gen_rid = ""
        if self._partial_task is not None and not self._partial_task.done():
            self._partial_task.cancel()
            self._partial_task = None

    async def _run_prewarm(self, turn: TurnBuffer) -> None:
        assert qwen4_client is not None
        try:
            # Wait briefly (up to 60ms) if Binary image frame is arriving right behind speech.start
            if turn.image_url is None and turn.image_kind != "reuse":
                for _ in range(12):
                    if turn.image_url is not None:
                        break
                    await asyncio.sleep(0.005)
            prefix, imgs = self.session.build_voice_prompts(
                app=turn.app,
                title=turn.title,
                image_url=turn.image_url,
                image_kind=turn.image_kind,
                roi=turn.roi,
            )
            turn.prewarm_prompt = prefix
            turn.prewarm_image_urls = imgs
            rid = f"pw-{self.session.session_id[:8]}-{turn.turn_id}-{uuid.uuid4().hex[:6]}"
            turn.prewarm_rid = rid
            res = await qwen4_client.prewarm(prefix, image_urls=imgs, rid=rid)
            turn.prewarm_rid = ""
            turn.prewarm_done = True
            log.debug(
                "[%s] prewarm turn=%d done in %.1fms (cached=%d/%d)",
                self.session.session_id,
                turn.turn_id,
                res["ms"],
                res["cached_tokens"],
                res["prompt_tokens"],
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("[%s] prewarm turn=%d error: %s", self.session.session_id, turn.turn_id, exc)

    async def _maybe_trigger_partial_asr(self, turn: TurnBuffer) -> None:
        """For long utterances >= 2.0s, emit live asr.partial subtitles every ~1.2s of audio."""
        assert asr_client is not None
        # 16kHz * 2B = 32000 B/s -> 2.0s = 64000B, step 1.2s = 38400B (avoids tail queuing on release)
        cur_len = len(turn.pcm_chunks)
        if cur_len < 64000 or (cur_len - turn.last_partial_pcm_len) < 38400:
            return
        if self._partial_task is not None and not self._partial_task.done():
            return
        turn.last_partial_pcm_len = cur_len
        snapshot = bytes(turn.pcm_chunks)

        async def _do_partial() -> None:
            try:
                hw = self.session.build_asr_hotwords(turn.app, turn.title)
                txt, _ = await asr_client.transcribe_pcm(snapshot, hotwords=hw)
                if txt and txt != turn.last_partial_text and self.session.active_turn is turn:
                    turn.last_partial_text = txt
                    await self.send_json({"type": "asr.partial", "turn_id": turn.turn_id, "text": txt})
            except Exception:
                pass

        self._partial_task = asyncio.create_task(_do_partial())

    async def _run_speculative_inference(self, turn: TurnBuffer) -> None:
        """Triggered on 130ms speech.pause: run ASR + Qwen4 and buffer deltas without emitting."""
        assert qwen4_client is not None and asr_client is not None
        try:
            pcm_snap = bytes(turn.pcm_chunks)
            if len(pcm_snap) < 1600:
                return
            hw = self.session.build_asr_hotwords(turn.app, turn.title)
            transcript, asr_ms = await asr_client.transcribe_pcm(pcm_snap, hotwords=hw)
            turn.spec_transcript = transcript
            turn.spec_asr_ms = asr_ms

            ignore, _ = is_ignorable_transcript(
                transcript,
                recent_tts_text=self.session.recent_tts_if_fresh(),
            )
            if ignore:
                turn.spec_done = True
                return

            # Fast-Path check
            fp = match_fast_path(
                transcript,
                os_name=self.session.os_name,
                allow_fast_path=not self.session.pending_confirm,
            )
            if fp is not None:
                turn.spec_deltas = [fp.dsl]
                turn.spec_metrics = {"asr_ms": asr_ms, "ttft_ms": 0.2, "fast_path": True, "rule": fp.rule}
                turn.spec_done = True
                return

            # Wait briefly if prewarm is almost done so we hit its RadixCache entry
            if self._prewarm_task is not None and not self._prewarm_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self._prewarm_task), timeout=0.18)
                except (asyncio.TimeoutError, Exception):
                    pass

            if turn.prewarm_prompt:
                prefix, imgs = turn.prewarm_prompt, turn.prewarm_image_urls
            else:
                prefix, imgs = self.session.build_voice_prompts(
                    app=turn.app,
                    title=turn.title,
                    image_url=turn.image_url,
                    image_kind=turn.image_kind,
                    roi=turn.roi,
                )

            prompt = self.session.finish_user_prompt(prefix, transcript, steering=turn.steering)
            rid = f"sp-{self.session.session_id[:8]}-{turn.turn_id}-{uuid.uuid4().hex[:6]}"
            turn.spec_rid = rid
            async for ev in qwen4_client.stream_generate(prompt, image_urls=imgs, rid=rid, max_new_tokens=96):
                if ev.delta:
                    turn.spec_deltas.append(ev.delta)
                if ev.done:
                    turn.spec_metrics = {
                        "asr_ms": asr_ms,
                        "ttft_ms": ev.ttft_ms,
                        "total_ms": ev.total_ms,
                        "cached_tokens": ev.cached_tokens,
                        "prompt_tokens": ev.prompt_tokens,
                        "completion_tokens": ev.completion_tokens,
                        "decode_tps": ev.decode_tps,
                        "speculative": True,
                    }
                    turn.spec_done = True
                    turn.spec_rid = ""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("[%s] speculative turn=%d error: %s", self.session.session_id, turn.turn_id, exc)

    async def _finalize_voice_turn(self, turn: TurnBuffer) -> None:
        """Executed on speech.end (250ms hard silence or PTT release)."""
        assert qwen4_client is not None and asr_client is not None
        turn_id = turn.turn_id
        try:
            q_ok, q_code, q_msg, q_snap = self._check_live_quota()
            if not q_ok:
                await self.send_json(
                    {"type": "error", "turn_id": turn_id, "code": q_code, "message": q_msg, "quota": q_snap}
                )
                await self.send_json(
                    {
                        "type": "turn.done",
                        "turn_id": turn_id,
                        "status": q_code,
                        "metrics": {"quota": q_snap},
                    }
                )
                return

            # 1. Check if speculative pre-inference from speech.pause already has results!
            if self._spec_task is not None and (turn.spec_deltas or turn.spec_done):
                if not turn.spec_done:
                    # Emit ASR final right away if ready, then stream remaining speculative output
                    pass
                # Wait briefly if spec task hasn't finished ASR yet
                if not turn.spec_transcript and not self._spec_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(self._spec_task), timeout=0.25)
                    except asyncio.TimeoutError:
                        pass

                if turn.spec_transcript or turn.spec_done:
                    transcript = turn.spec_transcript
                    asr_ms = turn.spec_asr_ms
                    ignore, reason = is_ignorable_transcript(
                        transcript,
                        recent_tts_text=self.session.recent_tts_if_fresh(),
                    )
                    if ignore:
                        await self.send_json(
                            {
                                "type": "turn.done",
                                "turn_id": turn_id,
                                "status": "ignored",
                                "reason": reason,
                                "metrics": {"asr_ms": asr_ms},
                            }
                        )
                        return

                    is_fp = bool(turn.spec_metrics.get("fast_path"))
                    await self.send_json(
                        {
                            "type": "asr.final",
                            "turn_id": turn_id,
                            "text": transcript,
                            "asr_ms": asr_ms,
                            "fast_path": is_fp,
                        }
                    )
                    # Flush already-buffered speculative deltas in 0ms!
                    sent_idx = 0
                    while sent_idx < len(turn.spec_deltas):
                        await self.send_json(
                            {"type": "dsl.delta", "turn_id": turn_id, "delta": turn.spec_deltas[sent_idx]}
                        )
                        sent_idx += 1
                    # Wait for any remaining tail tokens from spec_task
                    while not turn.spec_done and self._spec_task is not None and not self._spec_task.done():
                        await asyncio.sleep(0.004)
                        while sent_idx < len(turn.spec_deltas):
                            await self.send_json(
                                {"type": "dsl.delta", "turn_id": turn_id, "delta": turn.spec_deltas[sent_idx]}
                            )
                            sent_idx += 1
                    full_dsl = "".join(turn.spec_deltas)
                    if is_stop_utterance(transcript):
                        self.session.reset()
                    else:
                        self.session.commit_turn(transcript, full_dsl)
                    m_out = dict(turn.spec_metrics)
                    q_snap = self._record_turn_usage(
                        kind="fast_path" if is_fp else "vision",
                        metrics=m_out,
                    )
                    if q_snap:
                        m_out["quota"] = q_snap
                    await self.send_json(
                        {
                            "type": "turn.done",
                            "turn_id": turn_id,
                            "status": "completed",
                            "metrics": m_out,
                        }
                    )
                    return

            # 2. Normal path (PTT release or no speech.pause): run ASR now
            pcm_bytes = bytes(turn.pcm_chunks)
            hw = self.session.build_asr_hotwords(turn.app, turn.title)
            transcript, asr_ms = await asr_client.transcribe_pcm(pcm_bytes, hotwords=hw)

            ignore, reason = is_ignorable_transcript(
                transcript,
                recent_tts_text=self.session.recent_tts_if_fresh(),
            )
            if ignore:
                await self.send_json(
                    {
                        "type": "turn.done",
                        "turn_id": turn_id,
                        "status": "ignored",
                        "reason": reason,
                        "metrics": {"asr_ms": asr_ms},
                    }
                )
                return

            # 3. <0.2ms deterministic Fast-Path check
            fp = match_fast_path(
                transcript,
                os_name=self.session.os_name,
                allow_fast_path=not self.session.pending_confirm,
            )
            if fp is not None:
                await self.send_json(
                    {
                        "type": "asr.final",
                        "turn_id": turn_id,
                        "text": transcript,
                        "asr_ms": asr_ms,
                        "fast_path": True,
                    }
                )
                await self.send_json({"type": "dsl.delta", "turn_id": turn_id, "delta": fp.dsl})
                if fp.is_stop:
                    self.session.reset()
                else:
                    self.session.commit_turn(transcript, fp.dsl)
                fp_metrics: dict[str, Any] = {
                    "asr_ms": asr_ms,
                    "ttft_ms": 0.2,
                    "fast_path": True,
                    "rule": fp.rule,
                }
                q_snap = self._record_turn_usage(kind="fast_path", metrics=fp_metrics)
                if q_snap:
                    fp_metrics["quota"] = q_snap
                await self.send_json(
                    {
                        "type": "turn.done",
                        "turn_id": turn_id,
                        "status": "completed",
                        "metrics": fp_metrics,
                    }
                )
                return

            await self.send_json(
                {
                    "type": "asr.final",
                    "turn_id": turn_id,
                    "text": transcript,
                    "asr_ms": asr_ms,
                    "fast_path": False,
                }
            )

            # 4. Wait briefly if prewarm is finishing so we maximize RadixCache hit
            if self._prewarm_task is not None and not self._prewarm_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self._prewarm_task), timeout=0.18)
                except (asyncio.TimeoutError, Exception):
                    pass

            if turn.prewarm_prompt:
                prefix, imgs = turn.prewarm_prompt, turn.prewarm_image_urls
            else:
                prefix, imgs = self.session.build_voice_prompts(
                    app=turn.app,
                    title=turn.title,
                    image_url=turn.image_url,
                    image_kind=turn.image_kind,
                    roi=turn.roi,
                )

            prompt = self.session.finish_user_prompt(prefix, transcript, steering=turn.steering)
            rid = f"gen-{self.session.session_id[:8]}-{turn_id}-{uuid.uuid4().hex[:6]}"
            self.session.active_gen_rid = rid

            chunks: list[str] = []
            metrics: dict[str, Any] = {"asr_ms": asr_ms}
            async for ev in qwen4_client.stream_generate(prompt, image_urls=imgs, rid=rid, max_new_tokens=96):
                if ev.delta:
                    chunks.append(ev.delta)
                    await self.send_json({"type": "dsl.delta", "turn_id": turn_id, "delta": ev.delta})
                if ev.done:
                    metrics.update(
                        {
                            "ttft_ms": ev.ttft_ms,
                            "total_ms": ev.total_ms,
                            "cached_tokens": ev.cached_tokens,
                            "prompt_tokens": ev.prompt_tokens,
                            "completion_tokens": ev.completion_tokens,
                            "decode_tps": ev.decode_tps,
                            "fast_path": False,
                        }
                    )
            full_dsl = "".join(chunks)
            self.session.active_gen_rid = ""
            self.session.commit_turn(transcript, full_dsl)
            q_snap = self._record_turn_usage(kind="vision", metrics=metrics)
            if q_snap:
                metrics["quota"] = q_snap
            await self.send_json(
                {"type": "turn.done", "turn_id": turn_id, "status": "completed", "metrics": metrics}
            )
        except asyncio.CancelledError:
            await self.send_json({"type": "turn.done", "turn_id": turn_id, "status": "cancelled", "metrics": {}})
            raise
        except Exception as exc:
            log.exception("[%s] turn=%d failed", self.session.session_id, turn_id)
            await self.send_json({"type": "error", "turn_id": turn_id, "message": str(exc)})
            await self.send_json({"type": "turn.done", "turn_id": turn_id, "status": "error", "metrics": {}})

    async def _run_step_turn(self, msg: dict[str, Any]) -> None:
        """Multi-step continuation (`turn.step`) after client executes an action & grabs post-action frame."""
        assert qwen4_client is not None
        turn_id = int(msg.get("turn_id") or 0)
        step = int(msg.get("step") or 2)
        receipt = str(msg.get("receipt") or "")
        app = str(msg.get("app") or self.session.last_app)
        title = str(msg.get("title") or self.session.last_title)
        image_kind = str(msg.get("image_kind") or "full")
        frame_hash = str(msg.get("frame_hash") or "")
        raw_roi = msg.get("roi")
        roi = tuple(int(v) for v in raw_roi[:4]) if isinstance(raw_roi, list) and len(raw_roi) >= 4 else None

        self.session.update_window_context(app, title)
        self.session.append_receipt_to_last(receipt)

        try:
            q_ok, q_code, q_msg, q_snap = self._check_live_quota()
            if not q_ok:
                await self.send_json(
                    {"type": "error", "turn_id": turn_id, "code": q_code, "message": q_msg, "quota": q_snap}
                )
                await self.send_json(
                    {
                        "type": "turn.done",
                        "turn_id": turn_id,
                        "step": step,
                        "status": q_code,
                        "metrics": {"quota": q_snap},
                    }
                )
                return

            # Resolve image URL from active_turn or /dev/shm frame_hash cache
            image_url: str | None = None
            if image_kind == "reuse":
                image_url = (
                    qwen4_client.shm.get(f"full_{frame_hash}") if frame_hash else None
                ) or self.session.last_full_image_url
            else:
                turn = self.session.active_turn
                if turn is not None and turn.turn_id == turn_id and turn.image_url:
                    image_url = turn.image_url
                elif frame_hash:
                    image_url = qwen4_client.shm.get(f"full_{frame_hash}")
                if image_url is None:
                    # Wait briefly if Binary frame is in flight right after JSON
                    for _ in range(10):
                        turn = self.session.active_turn
                        if turn is not None and turn.turn_id == turn_id and turn.image_url:
                            image_url = turn.image_url
                            break
                        await asyncio.sleep(0.005)

            prompt, imgs = self.session.build_step_prompt(
                step=step,
                receipt=receipt,
                app=app,
                title=title,
                image_url=image_url,
                image_kind=image_kind,
                roi=roi,
            )
            rid = f"step-{self.session.session_id[:8]}-{turn_id}-s{step}-{uuid.uuid4().hex[:6]}"
            self.session.active_gen_rid = rid

            chunks: list[str] = []
            metrics: dict[str, Any] = {"step": step}
            async for ev in qwen4_client.stream_generate(prompt, image_urls=imgs, rid=rid, max_new_tokens=96):
                if ev.delta:
                    chunks.append(ev.delta)
                    await self.send_json({"type": "dsl.delta", "turn_id": turn_id, "step": step, "delta": ev.delta})
                if ev.done:
                    metrics.update(
                        {
                            "ttft_ms": ev.ttft_ms,
                            "total_ms": ev.total_ms,
                            "cached_tokens": ev.cached_tokens,
                            "prompt_tokens": ev.prompt_tokens,
                            "completion_tokens": ev.completion_tokens,
                            "decode_tps": ev.decode_tps,
                        }
                    )
            full_dsl = "".join(chunks)
            self.session.active_gen_rid = ""
            self.session.commit_turn(f"[步骤{step}] {receipt}", full_dsl)
            q_snap = self._record_turn_usage(kind="step", metrics=metrics)
            if q_snap:
                metrics["quota"] = q_snap
            await self.send_json(
                {"type": "turn.done", "turn_id": turn_id, "step": step, "status": "completed", "metrics": metrics}
            )
        except asyncio.CancelledError:
            await self.send_json(
                {"type": "turn.done", "turn_id": turn_id, "step": step, "status": "cancelled", "metrics": {}}
            )
            raise
        except Exception as exc:
            log.exception("[%s] turn.step turn=%d step=%d failed", self.session.session_id, turn_id, step)
            await self.send_json({"type": "error", "turn_id": turn_id, "message": str(exc)})
            await self.send_json(
                {"type": "turn.done", "turn_id": turn_id, "step": step, "status": "error", "metrics": {}}
            )

    async def handle_binary(self, data: bytes) -> None:
        assert qwen4_client is not None
        if not self.authenticated:
            return
        if len(data) < 5:
            return
        header = data[0]
        turn_id = struct.unpack(">I", data[1:5])[0]
        self.session.touch()

        if header == BIN_PCM:
            pcm = data[5:]
            turn = self.session.active_turn
            if turn is None or turn.turn_id != turn_id:
                turn = TurnBuffer(turn_id=turn_id, app=self.session.last_app, title=self.session.last_title)
                self.session.active_turn = turn
            turn.pcm_chunks.extend(pcm)
            await self._maybe_trigger_partial_asr(turn)
            return

        if header == BIN_FULL_JPEG:
            if len(data) < 13:
                return
            frame_hash = data[5:13].hex()
            jpeg = data[13:]
            url = qwen4_client.shm.put(f"full_{frame_hash}", jpeg)
            self.session.last_full_frame_hash = frame_hash
            self.session.last_full_image_url = url
            turn = self.session.active_turn
            if turn is None or turn.turn_id != turn_id:
                turn = TurnBuffer(turn_id=turn_id, app=self.session.last_app, title=self.session.last_title)
                self.session.active_turn = turn
            turn.image_kind = "full"
            turn.frame_hash = frame_hash
            turn.roi = None
            turn.image_url = url
            return

        if header == BIN_DELTA_JPEG:
            if len(data) < 13:
                return
            x0, y0, x1, y1 = struct.unpack(">HHHH", data[5:13])
            jpeg = data[13:]
            url = qwen4_client.shm.put(f"delta_{turn_id}_{uuid.uuid4().hex[:8]}", jpeg)
            turn = self.session.active_turn
            if turn is None or turn.turn_id != turn_id:
                turn = TurnBuffer(turn_id=turn_id, app=self.session.last_app, title=self.session.last_title)
                self.session.active_turn = turn
            turn.image_kind = "delta"
            turn.roi = (x0, y0, x1, y1)
            turn.image_url = url

    async def handle_json(self, msg: dict[str, Any]) -> None:
        assert qwen4_client is not None
        mtype = str(msg.get("type") or "")
        self.session.touch()

        if mtype == "ping":
            await self.send_json({"type": "pong", "ts": msg.get("ts")})
            return

        if mtype == "session.init":
            assert admin_store is not None
            raw_key = str(msg.get("api_key") or "").strip() or self.handshake_api_key
            quota_snap: dict[str, Any] = {}
            if REQUIRE_AUTH:
                ok, code, err_msg, krow = admin_store.authenticate(raw_key)
                if not ok:
                    snap = admin_store.quota_snapshot(str(krow["id"])) if krow else {}
                    await self.send_json({"type": "error", "code": code, "message": err_msg, "quota": snap})
                    self._closed = True
                    try:
                        await self.ws.close(code=4402 if code == "quota_exceeded" else 4401, reason=code)
                    except Exception:
                        pass
                    return
                assert krow is not None
                max_sess = int(krow.get("max_sessions") or 0)
                if max_sess > 0:
                    cur_cnt = sum(
                        1 for h in active_handlers.values() if h is not self and h.key_id == str(krow["id"])
                    )
                    if cur_cnt >= max_sess:
                        msg_lim = f"该 API Key ({krow['name']}) 已达最大并发会话数 ({max_sess})"
                        await self.send_json(
                            {"type": "error", "code": "session_limit", "message": msg_lim}
                        )
                        self._closed = True
                        try:
                            await self.ws.close(code=4403, reason="session_limit")
                        except Exception:
                            pass
                        return
                self.authenticated = True
                self.key_id = str(krow["id"])
                self.key_name = str(krow["name"])
                quota_snap = admin_store.quota_snapshot(self.key_id)
            elif raw_key:
                krow = admin_store.get_key_by_secret(raw_key)
                if krow is not None:
                    self.key_id = str(krow["id"])
                    self.key_name = str(krow["name"])
                    quota_snap = admin_store.quota_snapshot(self.key_id)

            old_id = self.session.session_id
            sessions.pop(old_id, None)
            active_handlers.pop(old_id, None)
            sid = str(msg.get("session_id") or f"sess-{uuid.uuid4().hex[:8]}")
            self.session = SessionState(
                session_id=sid,
                os_name=str(msg.get("os") or "darwin"),
                instructions=str(msg.get("instructions") or ""),
                asr_model=str(msg.get("asr_model") or "1.7b"),
            )
            sessions[sid] = self.session
            active_handlers[sid] = self
            await self.send_json(
                {
                    "type": "session.ready",
                    "session_id": sid,
                    "model": QWEN4_MODEL,
                    "asr": ASR_MODEL,
                    "key_name": self.key_name,
                    "quota": quota_snap,
                }
            )
            log.info(
                "[%s] session initialized (os=%s user=%s key=%s)",
                sid,
                self.session.os_name,
                self.key_name,
                self.key_id,
            )
            return

        if not self.authenticated:
            await self.send_json(
                {"type": "error", "code": "auth_failed", "message": "会话未鉴权，请先发送包含有效 api_key 的 session.init"}
            )
            return

        if mtype == "session.reset":
            await self._cancel_inflight()
            self.session.reset()
            await self.send_json({"type": "session.reset.ok"})
            return

        if mtype == "speaker.echo":
            self.session.record_tts_echo(str(msg.get("text") or ""))
            return

        if mtype == "confirm.state":
            self.session.pending_confirm = bool(msg.get("pending", False))
            return

        if mtype == "speech.start":
            turn_id = int(msg.get("turn_id") or 0)
            app_name = str(msg.get("app") or "")
            title = str(msg.get("title") or "")
            has_image = bool(msg.get("has_image", True))
            frame_hash = str(msg.get("frame_hash") or "")
            steering = bool(msg.get("steering", False))

            await self._cancel_inflight()
            self.session.update_window_context(app_name, title)

            # Reuse already-arrived binary frame if Binary arrived slightly before speech.start JSON
            existing = self.session.active_turn
            if existing is not None and existing.turn_id == turn_id:
                turn = existing
                turn.app = app_name
                turn.title = title
                turn.steering = steering
            else:
                turn = TurnBuffer(
                    turn_id=turn_id,
                    app=app_name,
                    title=title,
                    steering=steering,
                )
                self.session.active_turn = turn

            if not has_image:
                turn.image_kind = "reuse"
                turn.frame_hash = frame_hash
                if frame_hash:
                    cached_url = qwen4_client.shm.get(f"full_{frame_hash}")
                    if cached_url:
                        turn.image_url = cached_url
                if turn.image_url is None:
                    turn.image_url = self.session.last_full_image_url

            # Immediately launch RadixCache pre-warm in background during human speech!
            self._prewarm_task = asyncio.create_task(self._run_prewarm(turn))
            return

        if mtype == "speech.pause":
            turn_id = int(msg.get("turn_id") or 0)
            turn = self.session.active_turn
            if turn is not None and turn.turn_id == turn_id:
                if self._spec_task is not None and not self._spec_task.done():
                    await self._abort_task_and_rid(self._spec_task, turn.spec_rid)
                turn.spec_deltas.clear()
                turn.spec_done = False
                turn.spec_transcript = ""
                self._spec_task = asyncio.create_task(self._run_speculative_inference(turn))
            return

        if mtype == "speech.resume":
            turn_id = int(msg.get("turn_id") or 0)
            turn = self.session.active_turn
            if turn is not None and turn.turn_id == turn_id:
                await self._abort_task_and_rid(self._spec_task, turn.spec_rid)
                self._spec_task = None
                turn.spec_rid = ""
                turn.spec_deltas.clear()
                turn.spec_done = False
                turn.spec_transcript = ""
            return

        if mtype == "speech.end":
            turn_id = int(msg.get("turn_id") or 0)
            turn = self.session.active_turn
            if turn is None or turn.turn_id != turn_id:
                await self.send_json({"type": "turn.done", "turn_id": turn_id, "status": "ignored", "metrics": {}})
                return
            if self._partial_task is not None and not self._partial_task.done():
                self._partial_task.cancel()
                self._partial_task = None
            self._gen_task = asyncio.create_task(self._finalize_voice_turn(turn))
            return

        if mtype == "turn.step":
            await self._cancel_inflight()
            self._gen_task = asyncio.create_task(self._run_step_turn(msg))
            return

        if mtype == "turn.cancel":
            await self._cancel_inflight()
            await self.send_json(
                {
                    "type": "turn.done",
                    "turn_id": int(msg.get("turn_id") or 0),
                    "status": "cancelled",
                    "metrics": {},
                }
            )
            return

    async def cleanup(self) -> None:
        self._closed = True
        await self._cancel_inflight()
        sessions.pop(self.session.session_id, None)
        active_handlers.pop(self.session.session_id, None)


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    _enable_tcp_nodelay(ws)
    handshake_key = _extract_bearer_or_key(ws.headers, ws.query_params)
    handler = _WSConnectionHandler(ws, handshake_api_key=handshake_key)
    try:
        while True:
            packet = await ws.receive()
            if packet.get("type") == "websocket.disconnect":
                break
            bdata = packet.get("bytes")
            if bdata is not None:
                await handler.handle_binary(bdata)
                continue
            tdata = packet.get("text")
            if tdata is not None:
                try:
                    msg = json.loads(tdata)
                except json.JSONDecodeError:
                    await handler.send_json({"type": "error", "message": "Invalid JSON control frame"})
                    continue
                if isinstance(msg, dict):
                    await handler.handle_json(msg)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.warning("[%s] WS loop ended with error: %s", handler.session.session_id, exc)
    finally:
        await handler.cleanup()
