#!/usr/bin/env python3
"""M1 Dual-Model Benchmark: Qwen3-ASR-0.6B (:30001) + Qwen4-35B-A3B-NVFP4 (:30000) on single RTX PRO 6000.

Measures:
  A. Qwen3-ASR-0.6B latency across 1.0s / 2.0s / 3.5s / 6.0s audio (/v1/audio/transcriptions + native /generate)
  B. Qwen3-ASR-0.6B concurrency (1 / 4 / 8 simultaneous utterances)
  C. Dual-model co-residency stress (ASR load during Qwen4 Fast-Brain & Slow-Brain)
  D. Full SkyDive PTT pipeline simulation (speech.start pre-warm -> speech.end ASR -> Qwen4 First-Line DSL)
  E. Qwen4 64-token page-aligned pre-warm verification (can pre-warmed TTFT drop below 80ms?)
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import statistics
import struct
import sys
import time
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from litedive.engine import FROZEN_INSTRUCTIONS
from server.bench_qwen4 import encode_jpeg, make_desktop_scene, to_data_uri

QWEN4_URL = os.environ.get("SGLANG_URL", "http://127.0.0.1:30000")
ASR_URL = os.environ.get("ASR_URL", "http://127.0.0.1:30001")
ASR_MODEL = os.environ.get("ASR_MODEL", "qwen3-asr-0.6b")
QWEN4_MODEL = os.environ.get("SGLANG_MODEL", "qwen4-35b-a3b")


def make_wav_bytes(duration_s: float, sample_rate: int = 16000, speech_like: bool = True) -> bytes:
    """Synthesize a 16kHz s16le mono WAV (modulated formant-like signal or near-silence)."""
    n = int(duration_s * sample_rate)
    samples = bytearray(n * 2)
    for i in range(n):
        t = i / sample_rate
        if speech_like:
            # Multi-harmonic formant-like envelope (~4Hz syllable modulation)
            env = 0.5 * (1.0 + math.sin(2 * math.pi * 4.2 * t)) * 0.4
            sig = (
                0.5 * math.sin(2 * math.pi * 180.0 * t)
                + 0.3 * math.sin(2 * math.pi * 540.0 * t)
                + 0.2 * math.sin(2 * math.pi * 1260.0 * t)
            )
            val = int(max(-32767, min(32767, env * sig * 24000)))
        else:
            val = int(math.sin(2 * math.pi * 60.0 * t) * 40)
        struct.pack_into("<h", samples, i * 2, val)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(samples))
    return buf.getvalue()


async def call_asr_openai(client: httpx.AsyncClient, wav_bytes: bytes, language: str = "zh") -> tuple[float, str]:
    t0 = time.perf_counter()
    resp = await client.post(
        f"{ASR_URL}/v1/audio/transcriptions",
        data={"model": ASR_MODEL, "language": language, "temperature": "0.0"},
        files={"file": ("clip.wav", wav_bytes, "audio/wav")},
        timeout=30.0,
    )
    resp.raise_for_status()
    dt = (time.perf_counter() - t0) * 1000.0
    data = resp.json()
    return dt, str(data.get("text", ""))


async def call_asr_generate(
    client: httpx.AsyncClient,
    wav_bytes: bytes,
    hotwords: str = "",
    max_new_tokens: int = 32,
) -> tuple[float, str, dict[str, Any]]:
    b64 = "data:audio/wav;base64," + base64.b64encode(wav_bytes).decode("ascii")
    sys_txt = f"上下文热词：{hotwords}" if hotwords else ""
    prompt = (
        f"<|im_start|>system\n{sys_txt}<|im_end|>\n"
        f"<|im_start|>user\n<|audio_start|><|audio_pad|><|audio_end|><|im_end|>\n"
        f"<|im_start|>assistant\n"
    )
    t0 = time.perf_counter()
    resp = await client.post(
        f"{ASR_URL}/generate",
        json={
            "text": prompt,
            "audio_data": [b64],
            "sampling_params": {"max_new_tokens": max_new_tokens, "temperature": 0.01},
        },
        timeout=30.0,
    )
    resp.raise_for_status()
    dt = (time.perf_counter() - t0) * 1000.0
    obj = resp.json()
    return dt, str(obj.get("text", "")), obj.get("meta_info", {})


async def stream_qwen4_gen(
    client: httpx.AsyncClient,
    prompt_text: str,
    image_uri: str,
    max_new_tokens: int = 32,
) -> dict[str, Any]:
    payload = {
        "text": prompt_text,
        "image_data": [image_uri],
        "sampling_params": {"max_new_tokens": max_new_tokens, "temperature": 0.0},
        "stream": True,
    }
    t0 = time.perf_counter()
    ttft_ms = None
    first_line_ms = None
    last_text = ""
    meta: dict[str, Any] = {}
    async with client.stream("POST", f"{QWEN4_URL}/generate", json=payload, timeout=60.0) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line.startswith("data: "):
                continue
            s = line[6:].strip()
            if s == "[DONE]":
                break
            obj = json.loads(s)
            now_ms = (time.perf_counter() - t0) * 1000.0
            txt = obj.get("text") or ""
            if txt and ttft_ms is None:
                ttft_ms = now_ms
            if txt and first_line_ms is None and "\n" in txt:
                first_line_ms = now_ms
            last_text = txt
            if "meta_info" in obj:
                meta = obj["meta_info"]
    total_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "ttft_ms": ttft_ms or total_ms,
        "first_line_ms": first_line_ms or total_ms,
        "total_ms": total_ms,
        "text": last_text,
        "prompt_tokens": int(meta.get("prompt_tokens") or 0),
        "cached_tokens": int(meta.get("cached_tokens") or 0),
        "completion_tokens": int(meta.get("completion_tokens") or 0),
    }


async def run_all() -> dict[str, Any]:
    report: dict[str, Any] = {}
    limits = httpx.Limits(max_connections=64, max_keepalive_connections=32)
    async with httpx.AsyncClient(limits=limits) as client:
        print("=" * 78)
        print("M1 Dual-Model Benchmark: Qwen3-ASR-0.6B (:30001) + Qwen4-35B-A3B-NVFP4 (:30000)")
        print("=" * 78)

        # Warmup ASR (1s, 2s)
        wav_1s = make_wav_bytes(1.0)
        wav_1_5s = make_wav_bytes(1.5)
        wav_2s = make_wav_bytes(2.0)
        wav_3_5s = make_wav_bytes(3.5)
        wav_6s = make_wav_bytes(6.0)
        wav_sil = make_wav_bytes(1.0, speech_like=False)

        await call_asr_openai(client, wav_1s)
        await call_asr_openai(client, wav_2s)

        # ------------------------------------------------------------------
        # BENCH A: Qwen3-ASR-0.6B Single-Request Latency
        # ------------------------------------------------------------------
        print("\n[Bench A] Qwen3-ASR-0.6B Single-Request Latency (/v1/audio/transcriptions vs /generate)")
        asr_durations = {}
        for label, wav in (("1.0s_sil", wav_sil), ("1.0s", wav_1s), ("1.5s", wav_1_5s), ("2.0s", wav_2s), ("3.5s", wav_3_5s), ("6.0s", wav_6s)):
            oai_ms = []
            gen_ms = []
            for _ in range(5):
                dt, _ = await call_asr_openai(client, wav)
                oai_ms.append(dt)
                dt_g, _, _ = await call_asr_generate(client, wav, hotwords="WindWorkspace 确认保存 导出PDF", max_new_tokens=24)
                gen_ms.append(dt_g)
            asr_durations[label] = {
                "openai_median_ms": round(statistics.median(oai_ms), 1),
                "openai_min_ms": round(min(oai_ms), 1),
                "generate_hotword_median_ms": round(statistics.median(gen_ms), 1),
                "generate_hotword_min_ms": round(min(gen_ms), 1),
            }
            print(
                f"  {label:8s}: /v1/audio/transcriptions median={statistics.median(oai_ms):5.1f}ms (min={min(oai_ms):4.1f}) | "
                f"/generate(+hotwords) median={statistics.median(gen_ms):5.1f}ms (min={min(gen_ms):4.1f})"
            )
        report["bench_a_asr_latency"] = asr_durations

        # ------------------------------------------------------------------
        # BENCH B: Qwen3-ASR-0.6B Concurrency (1, 4, 8 simultaneous 1.5s clips)
        # ------------------------------------------------------------------
        print("\n[Bench B] Qwen3-ASR-0.6B Concurrency (1 / 4 / 8 simultaneous 1.5s utterances)")
        asr_conc = {}
        for n_conc in (1, 4, 8):
            t0 = time.perf_counter()
            res = await asyncio.gather(*[call_asr_generate(client, wav_1_5s, max_new_tokens=24) for _ in range(n_conc)])
            wall = (time.perf_counter() - t0) * 1000.0
            dts = [r[0] for r in res]
            asr_conc[str(n_conc)] = {
                "median_ms": round(statistics.median(dts), 1),
                "max_ms": round(max(dts), 1),
                "wall_ms": round(wall, 1),
            }
            print(f"  {n_conc}x concurrent ASR (1.5s): median={statistics.median(dts):5.1f}ms | max={max(dts):5.1f}ms | wall={wall:5.1f}ms")
        report["bench_b_asr_concurrency"] = asr_conc

        # ------------------------------------------------------------------
        # BENCH E (run before C/D to isolate pure Qwen4 64-token page-aligned pre-warm!)
        # ------------------------------------------------------------------
        print("\n[Bench E] Qwen4 64-Token Page-Aligned Pre-Warm Experiment (fixing 2688/2762 tail)")
        # Measure exact token count of unaligned vs padded anchor after <|vision_end|>
        align_results = {}
        for label, anchor in (
            ("unaligned_0tok", ""),
            ("anchor_12tok", "\n[App: WindWorkspace | Title: 企业工作台 | Screen: 1/1]\n用户语音指令："),
            ("anchor_48tok", "\n[App: WindWorkspace | Title: 企业工作台 | Screen: 1/1 | Mode: FastControl | Norm: 0..1000 | Coords: X_max=1000 Y_max=1000 | Rules: Output compact DSL lines only, no markdown, no explanation]\n用户语音指令："),
        ):
            ttfts, firsts, cacheds, prompts = [], [], [], []
            for i in range(4):
                salt = uuid.uuid4().hex[:8]
                prefix = (
                    f"<|im_start|>system\n{FROZEN_INSTRUCTIONS}<|im_end|>\n"
                    f"<|im_start|>user\n会话 {salt} 打开工作台<|im_end|>\n"
                    f"<|im_start|>assistant\n<think>\n\n</think>\n\no \"WindWorkspace\"\ndone \"已打开\"<|im_end|>\n"
                    f"<|im_start|>user\n<|vision_start|><|image_pad|><|vision_end|>{anchor}"
                )
                tail = "点击弹窗右下角的蓝色确认保存按钮<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
                im, _ = make_desktop_scene(seed=900 + i + (0 if label == "unaligned_0tok" else 50))
                uri = to_data_uri(encode_jpeg(im))
                # Prewarm
                pw = await stream_qwen4_gen(client, prefix, uri, max_new_tokens=1)
                # Formal
                fm = await stream_qwen4_gen(client, prefix + tail, uri, max_new_tokens=32)
                ttfts.append(fm["ttft_ms"])
                firsts.append(fm["first_line_ms"])
                cacheds.append(fm["cached_tokens"])
                prompts.append(fm["prompt_tokens"])
            med_ttft = statistics.median(ttfts)
            med_first = statistics.median(firsts)
            med_c = int(statistics.median(cacheds))
            med_p = int(statistics.median(prompts))
            uncached = med_p - med_c
            align_results[label] = {
                "ttft_median_ms": round(med_ttft, 1),
                "first_line_median_ms": round(med_first, 1),
                "cached_tokens": med_c,
                "prompt_tokens": med_p,
                "uncached_tokens": uncached,
                "all_ttfts": [round(x, 1) for x in ttfts],
            }
            print(
                f"  {label:16s}: TTFT={med_ttft:5.1f}ms (all {[round(x,1) for x in ttfts]}) | "
                f"FirstLine={med_first:5.1f}ms | cached={med_c}/{med_p} (uncached={uncached})"
            )
        report["bench_e_page_align"] = align_results

        # ------------------------------------------------------------------
        # BENCH D: Simulated Full SkyDive PTT Pipeline (Pre-warm -> ASR -> Qwen4 First-Line)
        # ------------------------------------------------------------------
        print("\n[Bench D] Full SkyDive PTT Pipeline (speech.start pre-warm -> speech.end ASR -> Qwen4 First-Line)")
        best_anchor = "\n[App: WindWorkspace | Title: 企业工作台 | Screen: 1/1 | Mode: FastControl | Norm: 0..1000 | Coords: X_max=1000 Y_max=1000 | Rules: Output compact DSL lines only, no markdown, no explanation]\n用户语音指令："
        ptt_asr_ms, ptt_q4_ttft, ptt_q4_first, ptt_total_e2e = [], [], [], []
        for i in range(5):
            salt = uuid.uuid4().hex[:8]
            prefix = (
                f"<|im_start|>system\n{FROZEN_INSTRUCTIONS}<|im_end|>\n"
                f"<|im_start|>user\n会话 {salt} 打开工作台<|im_end|>\n"
                f"<|im_start|>assistant\n<think>\n\n</think>\n\no \"WindWorkspace\"\ndone \"已打开\"<|im_end|>\n"
                f"<|im_start|>user\n<|vision_start|><|image_pad|><|vision_end|>{best_anchor}"
            )
            im, _ = make_desktop_scene(seed=960 + i)
            uri = to_data_uri(encode_jpeg(im))
            # 1. During user speech: pre-warm image (hidden behind 1.5s human speech)
            await stream_qwen4_gen(client, prefix, uri, max_new_tokens=1)

            # 2. PTT release / speech.end clock starts NOW!
            t_release = time.perf_counter()
            asr_dt, _, _ = await call_asr_generate(client, wav_1_5s, hotwords="WindWorkspace 确认保存", max_new_tokens=24)
            # Feed recognized text into Qwen4 immediately
            tail = "点击弹窗右下角的蓝色确认保存按钮<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
            q4 = await stream_qwen4_gen(client, prefix + tail, uri, max_new_tokens=32)
            e2e_first_line = (time.perf_counter() - t_release) * 1000.0 - (q4["total_ms"] - q4["first_line_ms"])
            ptt_asr_ms.append(asr_dt)
            ptt_q4_ttft.append(q4["ttft_ms"])
            ptt_q4_first.append(q4["first_line_ms"])
            ptt_total_e2e.append(e2e_first_line)

        print(
            f"  PTT Release -> Mouse Fire (5x median): TOTAL={statistics.median(ptt_total_e2e):.1f}ms "
            f"(ASR={statistics.median(ptt_asr_ms):.1f}ms + Qwen4_FirstLine={statistics.median(ptt_q4_first):.1f}ms, Qwen4_TTFT={statistics.median(ptt_q4_ttft):.1f}ms)"
        )
        print(f"    all totals: {[round(x,1) for x in ptt_total_e2e]}")
        report["bench_d_skydive_ptt_e2e"] = {
            "total_first_line_median_ms": round(statistics.median(ptt_total_e2e), 1),
            "asr_median_ms": round(statistics.median(ptt_asr_ms), 1),
            "qwen4_ttft_median_ms": round(statistics.median(ptt_q4_ttft), 1),
            "qwen4_first_line_median_ms": round(statistics.median(ptt_q4_first), 1),
            "all_totals_ms": [round(x, 1) for x in ptt_total_e2e],
        }

        # ------------------------------------------------------------------
        # BENCH C: Dual-Model Same-GPU Stress (4x ASR storm while Qwen4 runs Fast-Brain)
        # ------------------------------------------------------------------
        print("\n[Bench C] Same-GPU Interference: 4x ASR Storm DURING Qwen4 Visual Click")
        im_s, _ = make_desktop_scene(seed=990)
        uri_s = to_data_uri(encode_jpeg(im_s))
        prefix_s = (
            f"<|im_start|>system\n{FROZEN_INSTRUCTIONS}<|im_end|>\n"
            f"<|im_start|>user\n<|vision_start|><|image_pad|><|vision_end|>{best_anchor}"
        )
        tail_s = "点击导出PDF按钮<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
        await stream_qwen4_gen(client, prefix_s, uri_s, max_new_tokens=1)

        async def asr_storm():
            res = []
            for _ in range(2):
                batch = await asyncio.gather(*[call_asr_generate(client, wav_2s, max_new_tokens=24) for _ in range(4)])
                res.extend([r[0] for r in batch])
            return res

        async def qwen4_under_storm():
            await asyncio.sleep(0.03)
            return await stream_qwen4_gen(client, prefix_s + tail_s, uri_s, max_new_tokens=32)

        asr_storm_ms, q4_storm = await asyncio.gather(asr_storm(), qwen4_under_storm())
        print(
            f"  Under 4x ASR storm: Qwen4 TTFT={q4_storm['ttft_ms']:.1f}ms | FirstLine={q4_storm['first_line_ms']:.1f}ms | "
            f"ASR storm median={statistics.median(asr_storm_ms):.1f}ms, max={max(asr_storm_ms):.1f}ms"
        )
        report["bench_c_dual_interference"] = {
            "qwen4_ttft_under_asr_storm_ms": round(q4_storm["ttft_ms"], 1),
            "qwen4_first_line_under_asr_storm_ms": round(q4_storm["first_line_ms"], 1),
            "asr_storm_median_ms": round(statistics.median(asr_storm_ms), 1),
            "asr_storm_max_ms": round(max(asr_storm_ms), 1),
        }

    out_file = Path(__file__).resolve().parent / "bench_dual_m1.json"
    out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved dual-model M1 report to: {out_file}")
    return report


if __name__ == "__main__":
    asyncio.run(run_all())
