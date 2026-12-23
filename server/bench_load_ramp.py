#!/usr/bin/env python3
"""Stepped Load & Capacity Benchmark against live LiteDive stack:
  - Gateway (:6006) -> Qwen4-35B-A3B-NVFP4 (:30000) + Qwen3-ASR-1.7B (:30001)

Part 1 (Burst Concurrency Ramp): N = 1, 2, 4, 6, 8, 12, 16, 24, 32
  - N independent WebSocket sessions simultaneously send UNIQUE 1024x672 screenshots
    through Gateway /ws (`turn.step`) while N simultaneous 1.5s ASR requests hit :30001.
  - Also measures pre-warmed (speech.start overlap) latency at each concurrency level.

Part 2 (Sustained Realistic Office Users): M = 10, 25, 40, 60, 80, 120 online users
  - Simulates realistic Poisson arrivals (avg 1 voice task / 20s per user, 2 steps/task,
    prewarm + ASR + Qwen4 DSL) over 12s steady windows per tier.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import random
import statistics
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any

import httpx
import websockets
from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from litedive.engine import LOCAL_FROZEN_INSTRUCTIONS
from server.sglang_client import SGLangASRClient

WS_URL = "ws://127.0.0.1:6006/ws"
ASR_URL = "http://127.0.0.1:30001"
BIN_FULL_JPEG = 0x02


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = (len(s) - 1) * (p / 100.0)
    lo = int(math.floor(idx))
    hi = min(len(s) - 1, lo + 1)
    frac = idx - lo
    return s[lo] + (s[hi] - s[lo]) * frac


def gpu_snapshot() -> dict[str, Any]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=3,
        ).strip()
        used, total, util = [int(x.strip()) for x in out.splitlines()[0].split(",")]
        return {"mem_used_mib": used, "mem_total_mib": total, "gpu_util_pct": util}
    except Exception:
        return {"mem_used_mib": 0, "mem_total_mib": 0, "gpu_util_pct": 0}


def make_unique_desktop_jpeg(seed: int, width: int = 1024, height: int = 672) -> bytes:
    """Create a distinct 1024x672 desktop-like JPEG so each concurrent user triggers real ViT+Prefill."""
    rng = random.Random(seed)
    bg = (rng.randint(230, 250), rng.randint(232, 250), rng.randint(235, 252))
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    # Top bar
    draw.rectangle([0, 0, width, 44], fill=(30 + (seed * 7) % 30, 35, 45))
    # Sidebar
    draw.rectangle([0, 44, 180, height], fill=(242, 244, 248))
    # Random cards/buttons
    for r in range(4):
        for c in range(3):
            x0 = 200 + c * 260 + rng.randint(-6, 6)
            y0 = 70 + r * 140 + rng.randint(-6, 6)
            color = (rng.randint(180, 245), rng.randint(180, 245), rng.randint(180, 245))
            draw.rectangle([x0, y0, x0 + 230, y0 + 115], fill=color, outline=(120, 130, 145))
            draw.text((x0 + 14, y0 + 14), f"Item {seed}-{r}-{c}", fill=(25, 25, 35))
    # Prominent blue action button
    bx = rng.randint(240, 820)
    by = rng.randint(100, 560)
    draw.rectangle([bx, by, bx + 120, by + 38], fill=(37, 99, 235))
    draw.text((bx + 24, by + 12), "Submit", fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=68)
    return buf.getvalue()


def make_pcm_16k(duration_s: float = 1.5, seed: int = 0) -> bytes:
    """Generate 1.5s 16kHz s16le mono speech-like waveform PCM."""
    n = int(duration_s * 16000)
    out = bytearray(n * 2)
    f0 = 170.0 + (seed % 7) * 15.0
    for i in range(n):
        t = i / 16000.0
        env = 0.5 * (1.0 + math.sin(2 * math.pi * 4.0 * t)) * 0.35
        s = 0.55 * math.sin(2 * math.pi * f0 * t) + 0.3 * math.sin(2 * math.pi * f0 * 3.0 * t)
        val = int(max(-32767, min(32767, env * s * 20000)))
        struct.pack_into("<h", out, i * 2, val)
    return bytes(out)


def pack_full_image_frame(turn_id: int, jpeg: bytes) -> tuple[bytes, str]:
    h8 = hashlib.blake2b(jpeg, digest_size=8).digest()
    hdr = struct.pack(">BI", BIN_FULL_JPEG, turn_id) + h8
    return hdr + jpeg, h8.hex()


async def run_one_ws_turn(
    jpeg: bytes,
    prompt_text: str,
    *,
    with_prewarm: bool = False,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    """Open WS session -> optionally prewarm -> send image+step -> measure TTFT & first-line DSL."""
    t_conn0 = time.perf_counter()
    try:
        async with websockets.connect(
            WS_URL,
            max_size=8 * 1024 * 1024,
            compression=None,
            open_timeout=10.0,
            ping_interval=None,
        ) as ws:
            await ws.send(
                json.dumps(
                    {
                        "type": "session.init",
                        "os": "darwin",
                        "instructions": LOCAL_FROZEN_INSTRUCTIONS,
                    },
                    ensure_ascii=False,
                )
            )
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            if hello.get("type") != "session.ready":
                return {"ok": False, "error": f"bad hello: {hello}"}

            turn_id = 1
            bin_img, h_hex = pack_full_image_frame(turn_id, jpeg)
            await ws.send(bin_img)

            if with_prewarm:
                # Trigger speech.start prewarm and wait 1.0s (simulating user speaking for 1s)
                await ws.send(
                    json.dumps(
                        {
                            "type": "speech.start",
                            "turn_id": turn_id,
                            "app": "Google Chrome",
                            "title": "Dashboard",
                            "has_image": True,
                            "frame_hash": h_hex,
                            "steering": False,
                        }
                    )
                )
                await asyncio.sleep(0.8)
                # Send turn.step reusing the exact prewarmed frame
                turn_id = 2
                image_kind = "reuse"
            else:
                image_kind = "full"

            t0 = time.perf_counter()
            await ws.send(
                json.dumps(
                    {
                        "type": "turn.step",
                        "turn_id": turn_id,
                        "step": 1,
                        "receipt": prompt_text,
                        "app": "Google Chrome",
                        "title": "Dashboard",
                        "image_kind": image_kind,
                        "frame_hash": h_hex,
                    },
                    ensure_ascii=False,
                )
            )
            ttft_ms = 0.0
            first_line_ms = 0.0
            buf = ""
            metrics: dict[str, Any] = {}
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
                msg = json.loads(raw)
                mt = msg.get("type")
                if mt == "dsl.delta":
                    d = str(msg.get("delta") or "")
                    if d:
                        if ttft_ms == 0.0:
                            ttft_ms = (time.perf_counter() - t0) * 1000.0
                        buf += d
                        if first_line_ms == 0.0 and "\n" in buf:
                            first_line_ms = (time.perf_counter() - t0) * 1000.0
                elif mt == "turn.done":
                    metrics = msg.get("metrics") or {}
                    total_ms = (time.perf_counter() - t0) * 1000.0
                    if first_line_ms == 0.0:
                        first_line_ms = total_ms
                    return {
                        "ok": msg.get("status") == "completed",
                        "ttft_ms": ttft_ms or float(metrics.get("ttft_ms") or total_ms),
                        "first_line_ms": first_line_ms,
                        "total_ms": total_ms,
                        "cached_tokens": int(metrics.get("cached_tokens") or 0),
                        "decode_tps": float(metrics.get("decode_tps") or 0.0),
                        "reply_len": len(buf),
                    }
                elif mt == "error":
                    return {"ok": False, "error": str(msg.get("message") or "ws error")}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "elapsed_ms": (time.perf_counter() - t_conn0) * 1000.0}


async def run_one_asr(asr_client: SGLangASRClient, pcm: bytes) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        txt, ms = await asr_client.transcribe_pcm(pcm)
        return {"ok": True, "asr_ms": ms or (time.perf_counter() - t0) * 1000.0, "txt": txt}
    except Exception as exc:
        return {"ok": False, "asr_ms": (time.perf_counter() - t0) * 1000.0, "error": str(exc)}


async def bench_burst_tier(
    n: int,
    jpegs: list[bytes],
    pcms: list[bytes],
    asr_client: SGLangASRClient,
) -> dict[str, Any]:
    """Run N simultaneous fresh-image WS turns + N simultaneous 1.5s ASR calls."""
    prompts = [f"点击页面上的蓝色 Submit 按钮（用户{i}）" for i in range(n)]

    # Open N sessions first? No, run_one_ws_turn connects & runs; to ensure simultaneous GPU arrival,
    # synchronize right before sending turn.step via an asyncio.Barrier!
    barrier = asyncio.Barrier(n * 2)

    async def ws_worker(idx: int) -> dict[str, Any]:
        try:
            async with websockets.connect(
                WS_URL,
                max_size=8 * 1024 * 1024,
                compression=None,
                open_timeout=15.0,
                ping_interval=None,
            ) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "session.init",
                            "os": "darwin",
                            "instructions": LOCAL_FROZEN_INSTRUCTIONS,
                        },
                        ensure_ascii=False,
                    )
                )
                hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=15.0))
                if hello.get("type") != "session.ready":
                    await barrier.wait()
                    return {"ok": False, "error": f"bad hello: {hello}"}

                bin_img, h_hex = pack_full_image_frame(1, jpegs[idx])
                await ws.send(bin_img)
                await barrier.wait()

                t0 = time.perf_counter()
                await ws.send(
                    json.dumps(
                        {
                            "type": "turn.step",
                            "turn_id": 1,
                            "step": 1,
                            "receipt": prompts[idx],
                            "app": "Google Chrome",
                            "title": f"Tab-{idx}",
                            "image_kind": "full",
                            "frame_hash": h_hex,
                        },
                        ensure_ascii=False,
                    )
                )
                ttft_ms = 0.0
                first_line_ms = 0.0
                buf = ""
                metrics: dict[str, Any] = {}
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=45.0)
                    msg = json.loads(raw)
                    mt = msg.get("type")
                    if mt == "dsl.delta":
                        d = str(msg.get("delta") or "")
                        if d:
                            if ttft_ms == 0.0:
                                ttft_ms = (time.perf_counter() - t0) * 1000.0
                            buf += d
                            if first_line_ms == 0.0 and "\n" in buf:
                                first_line_ms = (time.perf_counter() - t0) * 1000.0
                    elif mt == "turn.done":
                        metrics = msg.get("metrics") or {}
                        total_ms = (time.perf_counter() - t0) * 1000.0
                        if first_line_ms == 0.0:
                            first_line_ms = total_ms
                        return {
                            "ok": msg.get("status") == "completed",
                            "ttft_ms": ttft_ms or float(metrics.get("ttft_ms") or total_ms),
                            "first_line_ms": first_line_ms,
                            "total_ms": total_ms,
                            "decode_tps": float(metrics.get("decode_tps") or 0.0),
                        }
                    elif mt == "error":
                        return {"ok": False, "error": str(msg.get("message"))}
        except Exception as exc:
            try:
                await barrier.wait()
            except Exception:
                pass
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def asr_worker(idx: int) -> dict[str, Any]:
        await barrier.wait()
        return await run_one_asr(asr_client, pcms[idx])

    t_wall0 = time.perf_counter()
    results = await asyncio.gather(
        *(ws_worker(i) for i in range(n)),
        *(asr_worker(i) for i in range(n)),
    )
    wall_ms = (time.perf_counter() - t_wall0) * 1000.0
    gpu = gpu_snapshot()

    ws_res = results[:n]
    asr_res = results[n:]
    ws_ok = [r for r in ws_res if r.get("ok")]
    asr_ok = [r for r in asr_res if r.get("ok")]

    ttfts = [r["ttft_ms"] for r in ws_ok]
    fls = [r["first_line_ms"] for r in ws_ok]
    tots = [r["total_ms"] for r in ws_ok]
    asrs = [r["asr_ms"] for r in asr_ok]
    e2e_est = [a + f for a, f in zip(asrs, fls)]

    return {
        "concurrency": n,
        "ws_ok": len(ws_ok),
        "asr_ok": len(asr_ok),
        "success_pct": round(100.0 * min(len(ws_ok), len(asr_ok)) / n, 1),
        "asr_p50_ms": round(percentile(asrs, 50), 1),
        "asr_p95_ms": round(percentile(asrs, 95), 1),
        "ttft_p50_ms": round(percentile(ttfts, 50), 1),
        "ttft_p95_ms": round(percentile(ttfts, 95), 1),
        "first_line_p50_ms": round(percentile(fls, 50), 1),
        "first_line_p95_ms": round(percentile(fls, 95), 1),
        "e2e_p50_ms": round(percentile(e2e_est, 50), 1),
        "e2e_p95_ms": round(percentile(e2e_est, 95), 1),
        "qwen4_qps": round(len(ws_ok) / max(0.001, (max(tots) / 1000.0) if tots else wall_ms / 1000.0), 2),
        "wall_ms": round(wall_ms, 1),
        "gpu": gpu,
        "errors": [r.get("error") for r in ws_res + asr_res if not r.get("ok")][:3],
    }


async def bench_sustained_users(
    num_users: int,
    jpegs: list[bytes],
    pcms: list[bytes],
    asr_client: SGLangASRClient,
    *,
    duration_s: float = 12.0,
    steps_per_user_per_min: float = 6.0,  # ~1 voice command (2 steps) every 20s = 6 steps/min (regular office)
) -> dict[str, Any]:
    """Simulate M concurrent regular-office users over a steady window with Poisson arrivals."""
    total_rate_hz = (num_users * steps_per_user_per_min) / 60.0
    rng = random.Random(1000 + num_users)

    # Keep a small pool of persistent WS sessions (min(num_users, 48)) to avoid handshake bias
    pool_size = min(num_users, 48)
    conns: list[tuple[Any, asyncio.Lock]] = []
    for _ in range(pool_size):
        ws = await websockets.connect(
            WS_URL,
            max_size=8 * 1024 * 1024,
            compression=None,
            open_timeout=15.0,
            ping_interval=None,
        )
        await ws.send(
            json.dumps(
                {
                    "type": "session.init",
                    "os": "darwin",
                    "instructions": LOCAL_FROZEN_INSTRUCTIONS,
                },
                ensure_ascii=False,
            )
        )
        await asyncio.wait_for(ws.recv(), timeout=15.0)
        conns.append((ws, asyncio.Lock()))

    turn_counter = 0
    records: list[dict[str, Any]] = []
    inflight: list[asyncio.Task] = []

    async def one_office_step(req_id: int) -> None:
        nonlocal turn_counter
        ws, lock = conns[req_id % pool_size]
        jpg = jpegs[req_id % len(jpegs)]
        pcm = pcms[req_id % len(pcms)]
        # Half of steps include ASR (voice turn start), half are visual follow-up steps
        do_asr = (req_id % 2 == 0)
        async with lock:
            turn_counter += 1
            tid = turn_counter
            asr_ms = 0.0
            try:
                if do_asr:
                    ar = await run_one_asr(asr_client, pcm)
                    if not ar["ok"]:
                        records.append({"ok": False, "error": ar.get("error")})
                        return
                    asr_ms = ar["asr_ms"]
                bin_img, h_hex = pack_full_image_frame(tid, jpg)
                await ws.send(bin_img)
                t0 = time.perf_counter()
                await ws.send(
                    json.dumps(
                        {
                            "type": "turn.step",
                            "turn_id": tid,
                            "step": 1,
                            "receipt": f"点击蓝色 Submit 按钮 #{req_id}",
                            "app": "Google Chrome",
                            "title": f"Page-{req_id % 16}",
                            "image_kind": "full",
                            "frame_hash": h_hex,
                        },
                        ensure_ascii=False,
                    )
                )
                ttft_ms = 0.0
                first_line_ms = 0.0
                buf = ""
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                    msg = json.loads(raw)
                    mt = msg.get("type")
                    if mt == "dsl.delta":
                        d = str(msg.get("delta") or "")
                        if d:
                            if ttft_ms == 0.0:
                                ttft_ms = (time.perf_counter() - t0) * 1000.0
                            buf += d
                            if first_line_ms == 0.0 and "\n" in buf:
                                first_line_ms = (time.perf_counter() - t0) * 1000.0
                    elif mt == "turn.done":
                        tot = (time.perf_counter() - t0) * 1000.0
                        if first_line_ms == 0.0:
                            first_line_ms = tot
                        records.append(
                            {
                                "ok": msg.get("status") == "completed",
                                "asr_ms": asr_ms,
                                "ttft_ms": ttft_ms or tot,
                                "first_line_ms": first_line_ms,
                                "e2e_ms": asr_ms + first_line_ms,
                            }
                        )
                        return
                    elif mt == "error":
                        records.append({"ok": False, "error": msg.get("message")})
                        return
            except Exception as exc:
                records.append({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    t_start = time.perf_counter()
    req_idx = 0
    while (time.perf_counter() - t_start) < duration_s:
        inflight.append(asyncio.create_task(one_office_step(req_idx)))
        req_idx += 1
        dt = rng.expovariate(total_rate_hz)
        await asyncio.sleep(min(dt, max(0.0, duration_s - (time.perf_counter() - t_start))))

    await asyncio.gather(*inflight, return_exceptions=True)
    wall_s = time.perf_counter() - t_start
    gpu = gpu_snapshot()

    for ws, _ in conns:
        try:
            await ws.close()
        except Exception:
            pass

    ok_recs = [r for r in records if r.get("ok")]
    ttfts = [r["ttft_ms"] for r in ok_recs]
    e2es = [r["e2e_ms"] for r in ok_recs]
    asrs = [r["asr_ms"] for r in ok_recs if r["asr_ms"] > 0]

    return {
        "simulated_office_users": num_users,
        "target_qps": round(total_rate_hz, 2),
        "achieved_qps": round(len(ok_recs) / max(0.1, wall_s), 2),
        "total_reqs": len(records),
        "ok_reqs": len(ok_recs),
        "success_pct": round(100.0 * len(ok_recs) / max(1, len(records)), 1),
        "asr_p50_ms": round(percentile(asrs, 50), 1),
        "ttft_p50_ms": round(percentile(ttfts, 50), 1),
        "ttft_p95_ms": round(percentile(ttfts, 95), 1),
        "e2e_p50_ms": round(percentile(e2es, 50), 1),
        "e2e_p95_ms": round(percentile(e2es, 95), 1),
        "gpu": gpu,
    }


async def main() -> None:
    print("[Bench] Preparing 36 unique 1024x672 desktop JPEGs and 1.5s PCM clips...")
    jpegs = [make_unique_desktop_jpeg(i + 1) for i in range(36)]
    pcms = [make_pcm_16k(1.5, i) for i in range(36)]
    asr_client = SGLangASRClient(ASR_URL, "qwen3-asr-1.7b")

    # Quick warmup
    print("[Bench] Warmup single request...")
    await run_one_ws_turn(jpegs[0], "点击蓝色 Submit 按钮")
    await run_one_asr(asr_client, pcms[0])

    # Part 1: Stepped Simultaneous Burst Concurrency
    burst_tiers = [1, 2, 4, 6, 8, 12, 16, 24, 32]
    burst_results: list[dict[str, Any]] = []
    print("\n=== PART 1: SIMULTANEOUS BURST RAMP (N fresh images + N ASR at exact same ms) ===")
    for n in burst_tiers:
        r = await bench_burst_tier(n, jpegs, pcms, asr_client)
        burst_results.append(r)
        print(
            f"N={n:2d} | ok={r['ws_ok']}/{n} ({r['success_pct']:5.1f}%) | "
            f"ASR P50/P95={r['asr_p50_ms']:5.1f}/{r['asr_p95_ms']:5.1f}ms | "
            f"TTFT P50/P95={r['ttft_p50_ms']:6.1f}/{r['ttft_p95_ms']:6.1f}ms | "
            f"FirstLine P50/P95={r['first_line_p50_ms']:6.1f}/{r['first_line_p95_ms']:6.1f}ms | "
            f"E2E P50/P95={r['e2e_p50_ms']:6.1f}/{r['e2e_p95_ms']:6.1f}ms | "
            f"QPS={r['qwen4_qps']:5.2f} | VRAM={r['gpu']['mem_used_mib']}MiB"
        )
        await asyncio.sleep(1.5)
        if r["success_pct"] < 90.0 or r["ttft_p95_ms"] > 6000.0:
            print(f"[Bench] Stopping burst ramp at N={n} (saturation reached).")
            break

    # Part 2: Sustained Realistic Office Users Ramp
    user_tiers = [15, 30, 50, 80, 120, 160]
    sustained_results: list[dict[str, Any]] = []
    print("\n=== PART 2: SUSTAINED REGULAR OFFICE USERS (12s steady Poisson arrivals, 6 steps/min/user) ===")
    for m in user_tiers:
        r = await bench_sustained_users(m, jpegs, pcms, asr_client, duration_s=12.0, steps_per_user_per_min=6.0)
        sustained_results.append(r)
        print(
            f"Users={m:3d} (target {r['target_qps']:4.1f} QPS -> actual {r['achieved_qps']:4.1f} QPS) | "
            f"ok={r['ok_reqs']}/{r['total_reqs']} ({r['success_pct']:5.1f}%) | "
            f"ASR P50={r['asr_p50_ms']:5.1f}ms | "
            f"TTFT P50/P95={r['ttft_p50_ms']:6.1f}/{r['ttft_p95_ms']:6.1f}ms | "
            f"E2E P50/P95={r['e2e_p50_ms']:6.1f}/{r['e2e_p95_ms']:6.1f}ms | "
            f"VRAM={r['gpu']['mem_used_mib']}MiB"
        )
        await asyncio.sleep(2.0)
        if r["success_pct"] < 95.0 or r["e2e_p95_ms"] > 3000.0:
            print(f"[Bench] Stopping sustained ramp at Users={m} (saturation reached).")
            break

    await asr_client.close()
    out_path = REPO_ROOT / "server" / "bench_load_ramp_result.json"
    out_path.write_text(
        json.dumps({"burst": burst_results, "sustained": sustained_results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n[Bench] Saved full results to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
