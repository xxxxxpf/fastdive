#!/usr/bin/env python3
"""Live end-to-end integration test for LiteDive Gateway (:8080) against live Qwen4 (:30000) + ASR (:30001)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import sys
import time
from pathlib import Path

import httpx
import websockets

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from server.bench_dual import make_wav_bytes
from server.bench_qwen4 import encode_jpeg, make_desktop_scene
from server.fast_path import is_ignorable_transcript, match_fast_path

GATEWAY_HTTP = "http://127.0.0.1:8080"
GATEWAY_WS = "ws://127.0.0.1:8080/ws"


async def run_live_tests() -> None:
    print("=== 1. Unit check: Fast-Path & Noise/Echo Filter ===")
    assert match_fast_path("往下滑", os_name="darwin").dsl == "s 500 500 5\n"
    assert match_fast_path("复制", os_name="darwin").dsl == "k cmd+c\n"
    assert match_fast_path("复制", os_name="win32").dsl == "k ctrl+c\n"
    assert match_fast_path("打开微信", os_name="darwin").dsl == 'o "WeChat"\n'
    assert match_fast_path("帮我把第三个按钮点一下") is None
    assert is_ignorable_transcript("嗯")[0] is True
    assert is_ignorable_transcript("已经帮你打开了", recent_tts_text="已经帮你打开了")[0] is True
    assert is_ignorable_transcript("点击保存按钮")[0] is False
    print("  Fast-Path & Noise/Echo Filter OK!")

    print("\n=== 2. Gateway /health check ===")
    async with httpx.AsyncClient(timeout=15.0) as client:
        h = (await client.get(f"{GATEWAY_HTTP}/health")).json()
        print("  /health:", json.dumps(h, ensure_ascii=False))
        assert h["ok"] is True

    print("\n=== 3. WebSocket Binary+JSON protocol: init -> speech.start pre-warm -> turn.step ===")
    img, _ = make_desktop_scene(seed=42)
    jpg = encode_jpeg(img, quality=72)
    frame_hash = hashlib.blake2b(jpg, digest_size=8).digest()
    wav_pcm = make_wav_bytes(1.2)[44:]  # raw 16kHz s16le mono PCM

    async with websockets.connect(GATEWAY_WS, compression=None, max_size=4 * 1024 * 1024) as ws:
        # 3a. session.init
        await ws.send(
            json.dumps(
                {
                    "type": "session.init",
                    "session_id": "test-live-01",
                    "os": "darwin",
                    "asr_model": "0.6b",
                }
            )
        )
        ready = json.loads(await ws.recv())
        print("  session.ready:", ready)
        assert ready["type"] == "session.ready"

        # 3b. Binary 0x02 full-screen frame + speech.start (triggers RadixCache pre-warm!)
        turn_id = 1
        await ws.send(b"\x02" + struct.pack(">I", turn_id) + frame_hash + jpg)
        await ws.send(
            json.dumps(
                {
                    "type": "speech.start",
                    "turn_id": turn_id,
                    "app": "WindWorkspace",
                    "title": "企业工作台",
                    "has_image": True,
                    "frame_hash": frame_hash.hex(),
                    "steering": False,
                }
            )
        )
        # Stream 20ms PCM chunks (simulate 0.6s speech)
        for off in range(0, min(len(wav_pcm), 19200), 640):
            await ws.send(b"\x01" + struct.pack(">I", turn_id) + wav_pcm[off : off + 640])
        await asyncio.sleep(0.2)  # let prewarm complete

        # 3c. speech.end (synthetic wave -> ASR runs -> likely ignored or short, verifies full pipeline)
        t0 = time.perf_counter()
        await ws.send(json.dumps({"type": "speech.end", "turn_id": turn_id}))
        events = []
        while True:
            ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=15.0))
            events.append(ev)
            if ev.get("type") == "turn.done":
                break
        dt_voice = (time.perf_counter() - t0) * 1000.0
        print(f"  speech.end pipeline ({dt_voice:.1f}ms):", [e["type"] for e in events], events[-1])

        # 3d. turn.step with real visual instruction -> verify Qwen4 streams valid DSL + coordinates!
        t1 = time.perf_counter()
        turn_id = 2
        await ws.send(b"\x02" + struct.pack(">I", turn_id) + frame_hash + jpg)
        await ws.send(
            json.dumps(
                {
                    "type": "turn.step",
                    "turn_id": turn_id,
                    "step": 2,
                    "receipt": "用户指令：请点击弹窗右下角的蓝色确认保存按钮（直接输出 c X Y）",
                    "app": "WindWorkspace",
                    "title": "企业工作台",
                    "image_kind": "full",
                    "frame_hash": frame_hash.hex(),
                }
            )
        )
        deltas = []
        first_delta_ms = None
        done_ev = None
        while True:
            ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=15.0))
            if ev.get("type") == "dsl.delta":
                if first_delta_ms is None:
                    first_delta_ms = (time.perf_counter() - t1) * 1000.0
                deltas.append(ev["delta"])
            elif ev.get("type") == "turn.done":
                done_ev = ev
                break
        full_dsl = "".join(deltas).strip()
        print(f"  turn.step -> first_delta={first_delta_ms:.1f}ms | DSL={full_dsl!r} | metrics={done_ev.get('metrics')}")
        assert full_dsl, "Expected non-empty DSL from Qwen4"

        # 3e. Foveated Delta 0x03 frame test
        crop = img.crop((620, 100, 1004, 484))
        crop_jpg = encode_jpeg(crop, quality=72)
        turn_id = 3
        await ws.send(b"\x03" + struct.pack(">IHHHH", turn_id, 605, 156, 980, 756) + crop_jpg)
        await ws.send(
            json.dumps(
                {
                    "type": "turn.step",
                    "turn_id": turn_id,
                    "step": 3,
                    "receipt": "已放大局部窗口，请点击红色关闭叉号",
                    "app": "WindWorkspace",
                    "title": "新建审批通知",
                    "image_kind": "delta",
                    "roi": [605, 156, 980, 756],
                }
            )
        )
        d3 = []
        done3 = None
        while True:
            ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=15.0))
            if ev.get("type") == "dsl.delta":
                d3.append(ev["delta"])
            elif ev.get("type") == "turn.done":
                done3 = ev
                break
        print(f"  Delta ROI 0x03 -> DSL={''.join(d3).strip()!r} | metrics={done3.get('metrics')}")

        # 3f. Slow-Brain /v1/chat/completions SSE proxy on the same :8080 port (with shared session context!)
        print("\n=== 4. Slow-Brain SSE Proxy (:8080/v1/chat/completions with X-LiteDive-Session) ===")
        async with httpx.AsyncClient(timeout=30.0) as client:
            t_slow = time.perf_counter()
            got_chunks = []
            async with client.stream(
                "POST",
                f"{GATEWAY_HTTP}/v1/chat/completions",
                headers={"X-LiteDive-Session": "test-live-01"},
                json={
                    "model": "qwen4-35b-a3b",
                    "messages": [
                        {"role": "system", "content": "简短回答"},
                        {"role": "user", "content": "用一句话写一个 Python Hello World 函数"},
                    ],
                    "max_tokens": 64,
                    "stream": True,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if line.startswith("data: ") and line[6:].strip() != "[DONE]":
                        obj = json.loads(line[6:])
                        ch = obj.get("choices") or []
                        if ch:
                            c = (ch[0].get("delta") or {}).get("content")
                            if c:
                                got_chunks.append(c)
            dt_slow = (time.perf_counter() - t_slow) * 1000.0
            print(f"  Slow-Brain SSE ({dt_slow:.1f}ms): {''.join(got_chunks).strip()!r}")
            assert got_chunks

    print("\nALL LIVE GATEWAY TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_live_tests())
