"""Async SGLang clients for local Qwen4-35B-A3B-NVFP4 (:30000) and Qwen3-ASR-0.6B (:30001).

Key M1-validated optimizations:
- Direct native /generate HTTP Keep-Alive pool (avoids chat-template mismatch on pre-warm)
- /dev/shm zero-Base64 image cache keyed by frame_hash (reuses file:// across prewarm & formal turns)
- Exact rid-based /abort_request cancellation (<5ms GPU release on barge-in / speech.resume)
- In-memory 16kHz PCM -> WAV conversion (zero disk I/O) + context hotword biasing + duration-capped max_new_tokens
- Concurrency-capped slow-brain /v1/chat/completions SSE proxy (default max 2 concurrent slow requests)
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import time
import uuid
import wave
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

SHM_DIR = Path(os.environ.get("LITEDIVE_SHM_DIR", "/dev/shm/litedive_frames"))
ASR_TEXT_TAG = "<asr_text>"


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    """Wrap raw 16kHz s16le mono PCM bytes into an in-memory WAV buffer (zero disk I/O)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class ShmFrameCache:
    """Bounded LRU cache of JPEG frames stored in /dev/shm for zero-Base64 SGLang reads."""

    def __init__(self, max_items: int = 64, base_dir: Path = SHM_DIR) -> None:
        self.max_items = max(8, int(max_items))
        self.base_dir = base_dir
        self._items: OrderedDict[str, Path] = OrderedDict()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def put(self, key: str, jpeg_bytes: bytes) -> str:
        """Store JPEG in /dev/shm and return a file:// URL. Reuses existing file if key matches."""
        safe_key = "".join(c for c in key if c.isalnum() or c in ("_", "-"))[:48] or uuid.uuid4().hex[:16]
        existing = self._items.get(safe_key)
        if existing is not None and existing.is_file():
            self._items.move_to_end(safe_key)
            return f"file://{existing}"

        path = self.base_dir / f"{safe_key}.jpg"
        tmp = self.base_dir / f".{safe_key}.{uuid.uuid4().hex[:6]}.tmp"
        tmp.write_bytes(jpeg_bytes)
        tmp.replace(path)
        self._items[safe_key] = path
        self._items.move_to_end(safe_key)
        while len(self._items) > self.max_items:
            _, old_path = self._items.popitem(last=False)
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass
        return f"file://{path}"

    def get(self, key: str) -> str | None:
        safe_key = "".join(c for c in key if c.isalnum() or c in ("_", "-"))[:48]
        p = self._items.get(safe_key)
        if p is not None and p.is_file():
            self._items.move_to_end(safe_key)
            return f"file://{p}"
        return None

    def cleanup(self) -> None:
        for _, p in list(self._items.items()):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        self._items.clear()


@dataclass
class GenerateDelta:
    delta: str
    full_text: str
    done: bool = False
    ttft_ms: float = 0.0
    total_ms: float = 0.0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    decode_tps: float = 0.0


class SGLangQwen4Client:
    """Async client for local SGLang Qwen4-35B-A3B-NVFP4 server (:30000)."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:30000",
        model_name: str = "qwen4-35b-a3b",
        *,
        max_slow_concurrency: int = 2,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        self.shm = ShmFrameCache(max_items=64)
        self._slow_sem = asyncio.Semaphore(max(1, int(max_slow_concurrency)))
        self._slow_inflight = 0
        self._client = httpx.AsyncClient(
            trust_env=False,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            timeout=httpx.Timeout(connect=5.0, read=120.0, write=30.0, pool=10.0),
        )

    @property
    def slow_inflight(self) -> int:
        return self._slow_inflight

    async def close(self) -> None:
        await self._client.aclose()
        self.shm.cleanup()

    async def health(self) -> dict[str, Any]:
        try:
            r = await self._client.get(f"{self.base_url}/v1/models", timeout=3.0)
            r.raise_for_status()
            data = r.json()
            models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]
            return {"ok": True, "url": self.base_url, "models": models}
        except Exception as exc:
            return {"ok": False, "url": self.base_url, "error": str(exc)}

    async def prewarm(
        self,
        prompt_prefix: str,
        *,
        image_urls: list[str] | None = None,
        rid: str | None = None,
    ) -> dict[str, Any]:
        """Fire a max_new_tokens=1 prefill to commit [System + history + <image>] into Hybrid RadixCache."""
        payload: dict[str, Any] = {
            "text": prompt_prefix,
            "sampling_params": {"max_new_tokens": 1, "temperature": 0.0},
            "stream": False,
        }
        if image_urls:
            payload["image_data"] = image_urls
        if rid:
            payload["rid"] = rid
        t0 = time.perf_counter()
        resp = await self._client.post(f"{self.base_url}/generate", json=payload, timeout=30.0)
        resp.raise_for_status()
        obj = resp.json()
        meta = obj.get("meta_info") or {}
        return {
            "ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "prompt_tokens": int(meta.get("prompt_tokens") or 0),
            "cached_tokens": int(meta.get("cached_tokens") or 0),
        }

    async def stream_generate(
        self,
        prompt: str,
        *,
        image_urls: list[str] | None = None,
        rid: str | None = None,
        max_new_tokens: int = 96,
        temperature: float = 0.0,
        stop: list[str] | None = None,
    ) -> AsyncIterator[GenerateDelta]:
        """Stream incremental DSL text deltas from SGLang /generate with exact metrics."""
        payload: dict[str, Any] = {
            "text": prompt,
            "sampling_params": {
                "max_new_tokens": max_new_tokens,
                "temperature": temperature,
                "stop": stop or ["<|im_end|>", "<|endoftext|>"],
            },
            "stream": True,
        }
        if image_urls:
            payload["image_data"] = image_urls
        if rid:
            payload["rid"] = rid

        t0 = time.perf_counter()
        ttft_ms = 0.0
        prev_text = ""
        last_meta: dict[str, Any] = {}

        async with self._client.stream("POST", f"{self.base_url}/generate", json=payload, timeout=90.0) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                raw = line[6:].strip()
                if raw == "[DONE]":
                    break
                obj = json.loads(raw)
                if "meta_info" in obj and isinstance(obj["meta_info"], dict):
                    last_meta = obj["meta_info"]
                full_text = str(obj.get("text") or "")
                if len(full_text) > len(prev_text):
                    delta = full_text[len(prev_text) :]
                    prev_text = full_text
                    now_ms = (time.perf_counter() - t0) * 1000.0
                    if ttft_ms == 0.0:
                        ttft_ms = now_ms
                    yield GenerateDelta(
                        delta=delta,
                        full_text=full_text,
                        done=False,
                        ttft_ms=ttft_ms,
                    )

        total_ms = (time.perf_counter() - t0) * 1000.0
        if ttft_ms == 0.0:
            ttft_ms = total_ms
        comp_tok = int(last_meta.get("completion_tokens") or 0)
        decode_s = max(1e-6, (total_ms - ttft_ms) / 1000.0)
        decode_tps = max(0, comp_tok - 1) / decode_s if comp_tok > 1 else 0.0
        yield GenerateDelta(
            delta="",
            full_text=prev_text,
            done=True,
            ttft_ms=round(ttft_ms, 1),
            total_ms=round(total_ms, 1),
            prompt_tokens=int(last_meta.get("prompt_tokens") or 0),
            cached_tokens=int(last_meta.get("cached_tokens") or 0),
            completion_tokens=comp_tok,
            decode_tps=round(decode_tps, 1),
        )

    async def abort(self, rid: str) -> None:
        """Immediately cancel an in-flight SGLang request to release GPU compute."""
        if not rid:
            return
        try:
            await self._client.post(
                f"{self.base_url}/abort_request",
                json={"rid": rid},
                timeout=2.0,
            )
        except Exception:
            pass

    async def warm_pin_system(self, system_prompt: str) -> None:
        """Keep the frozen system prompt pinned at RadixCache root against LRU eviction."""
        prompt = f"<|im_start|>system\n{system_prompt}<|im_end|>\n<|im_start|>user\nping<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
        try:
            await self.prewarm(prompt, rid=f"warmpin-{uuid.uuid4().hex[:8]}")
        except Exception:
            pass

    async def proxy_slow_chat_stream(
        self,
        body: dict[str, Any],
        *,
        on_complete: Any = None,
    ) -> AsyncIterator[bytes]:
        """Concurrency-capped SSE proxy to /v1/chat/completions for slow-brain drafting."""
        req_body = dict(body)
        req_body["model"] = self.model_name
        req_body["stream"] = True
        so = dict(req_body.get("stream_options") or {})
        so.setdefault("include_usage", True)
        req_body["stream_options"] = so
        # Respect caller's enable_thinking (scheme B: client sets True for code/think, False for text/screen;
        # default False if omitted so plain writing never stalls in unintended thinking).
        ctk = dict(req_body.get("chat_template_kwargs") or {})
        if "enable_thinking" not in ctk:
            if "enable_thinking" in req_body:
                ctk["enable_thinking"] = bool(req_body.pop("enable_thinking"))
            else:
                ctk["enable_thinking"] = False
        req_body["chat_template_kwargs"] = ctk

        t0 = time.perf_counter()
        ttft_ms = 0.0
        captured_usage: dict[str, Any] = {}
        async with self._slow_sem:
            self._slow_inflight += 1
            try:
                async with self._client.stream(
                    "POST",
                    f"{self.base_url}/v1/chat/completions",
                    json=req_body,
                    timeout=180.0,
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if line.startswith("data:") and line != "data: [DONE]":
                            raw_j = line[5:].strip()
                            if raw_j:
                                try:
                                    obj = json.loads(raw_j)
                                    if ttft_ms == 0.0 and obj.get("choices"):
                                        delta = (obj["choices"][0] or {}).get("delta") or {}
                                        if delta.get("content") or delta.get("reasoning_content"):
                                            ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                                    if isinstance(obj.get("usage"), dict) and obj["usage"]:
                                        captured_usage = obj["usage"]
                                except Exception:
                                    pass
                        yield (line + "\n").encode("utf-8")
            finally:
                self._slow_inflight -= 1
                total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                if callable(on_complete):
                    try:
                        on_complete(captured_usage, ttft_ms, total_ms)
                    except Exception:
                        pass

    async def proxy_slow_chat_once(self, body: dict[str, Any]) -> dict[str, Any]:
        req_body = dict(body)
        req_body["model"] = self.model_name
        req_body["stream"] = False
        ctk = dict(req_body.get("chat_template_kwargs") or {})
        if "enable_thinking" not in ctk:
            ctk["enable_thinking"] = bool(req_body.pop("enable_thinking", False))
        req_body["chat_template_kwargs"] = ctk

        async with self._slow_sem:
            self._slow_inflight += 1
            try:
                resp = await self._client.post(
                    f"{self.base_url}/v1/chat/completions",
                    json=req_body,
                    timeout=180.0,
                )
                resp.raise_for_status()
                return resp.json()
            finally:
                self._slow_inflight -= 1


class SGLangASRClient:
    """Async client for local SGLang Qwen3-ASR-0.6B server (:30001)."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:30001",
        model_name: str = "qwen3-asr-0.6b",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        self._client = httpx.AsyncClient(
            trust_env=False,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=15.0, pool=10.0),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def health(self) -> dict[str, Any]:
        try:
            r = await self._client.get(f"{self.base_url}/v1/models", timeout=3.0)
            r.raise_for_status()
            data = r.json()
            models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict)]
            return {"ok": True, "url": self.base_url, "models": models}
        except Exception as exc:
            return {"ok": False, "url": self.base_url, "error": str(exc)}

    async def transcribe_pcm(
        self,
        pcm_bytes: bytes,
        *,
        sample_rate: int = 16000,
        hotwords: str = "",
        language: str = "",
    ) -> tuple[str, float]:
        """Transcribe 16kHz s16le mono PCM in memory -> (clean_text, latency_ms)."""
        if not pcm_bytes or len(pcm_bytes) < 640:
            return "", 0.0
        duration_s = len(pcm_bytes) / float(sample_rate * 2)
        # Dynamic max_new_tokens cap proportional to audio duration prevents noise hallucination loops
        max_new_tokens = max(16, min(160, int(duration_s * 14) + 16))
        wav_bytes = pcm16_to_wav_bytes(pcm_bytes, sample_rate=sample_rate)
        b64_uri = "data:audio/wav;base64," + base64.b64encode(wav_bytes).decode("ascii")

        sys_text = hotwords.strip()
        prompt = (
            f"<|im_start|>system\n{sys_text}<|im_end|>\n"
            f"<|im_start|>user\n<|audio_start|><|audio_pad|><|audio_end|><|im_end|>\n"
            f"<|im_start|>assistant\n"
        )
        if language:
            prompt += f"language {language}{ASR_TEXT_TAG}"

        t0 = time.perf_counter()
        resp = await self._client.post(
            f"{self.base_url}/generate",
            json={
                "text": prompt,
                "audio_data": [b64_uri],
                "sampling_params": {
                    "max_new_tokens": max_new_tokens,
                    "temperature": 0.0,
                },
            },
            timeout=25.0,
        )
        resp.raise_for_status()
        ms = (time.perf_counter() - t0) * 1000.0
        raw_text = str(resp.json().get("text") or "").strip()
        if ASR_TEXT_TAG in raw_text:
            raw_text = raw_text.split(ASR_TEXT_TAG, 1)[-1]
        # Strip trailing special tokens if any
        for tok in ("<|im_end|>", "<|endoftext|>"):
            raw_text = raw_text.replace(tok, "")
        return raw_text.strip(), round(ms, 1)

    async def warmup(self) -> None:
        """Warm up 1s and 2s audio kernels on startup to eliminate first-turn jitter."""
        for dur in (1.0, 2.0):
            try:
                await self.transcribe_pcm(bytes(int(16000 * 2 * dur)))
            except Exception:
                break
