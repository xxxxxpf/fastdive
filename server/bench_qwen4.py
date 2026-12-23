#!/usr/bin/env python3
"""M1 Benchmark Suite for Qwen4-35B-A3B-NVFP4 on SGLang (RTX PRO 6000 Blackwell).

Measures:
  1. Cold/Warm single-frame latency (1024x640 full-screen vs 384x384 Foveated Delta, Base64 vs /dev/shm)
  2. Hybrid RadixCache pre-warmed image hit rate (speech.start pre-push -> speech.end query)
  3. 20-turn O(1) single-image prefix tree stability vs naive multi-image accumulation
  4. 0..1000 UI grounding precision regression (12 targets, show_grid=True vs show_grid=False)
  5. Slow-brain thinking throughput + fast/slow concurrent interference + 4-way fast concurrency
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import re
import statistics
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

# Import real LiteDive system prompt & DSL parser
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from litedive.dsl import StreamDSLParser
from litedive.engine import FROZEN_INSTRUCTIONS

BASE_URL = os.environ.get("SGLANG_URL", "http://127.0.0.1:30000")
MODEL_NAME = os.environ.get("SGLANG_MODEL", "qwen4-35b-a3b")
FONT_ZH = "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"
FONT_EN = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (FONT_ZH, FONT_EN):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def overlay_ruler_pil(img: Image.Image, step_norm: int = 100) -> Image.Image:
    """Replicate LiteDive's 0..1000 coordinate ruler overlay using PIL."""
    base = img.convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    line_rgba = (255, 220, 0, 42)  # matches cv2 BGR (0,220,255) @ alpha 0.16

    for gx in range(step_norm, 1000, step_norm):
        x = round(w * gx / 1000)
        draw.line([(x, 0), (x, h)], fill=line_rgba, width=1)
    for gy in range(step_norm, 1000, step_norm):
        y = round(h * gy / 1000)
        draw.line([(0, y), (w, y)], fill=line_rgba, width=1)

    out = Image.alpha_composite(base, overlay).convert("RGB")
    tdraw = ImageDraw.Draw(out)
    font = _load_font(11)
    for gx in range(step_norm, 1000, step_norm):
        x = round(w * gx / 1000)
        label = str(gx)
        tdraw.text((x + 3, 2), label, fill=(0, 0, 0), font=font)
        tdraw.text((x + 2, 1), label, fill=(255, 240, 0), font=font)
    for gy in range(step_norm, 1000, step_norm):
        y = round(h * gy / 1000)
        label = str(gy)
        bbox = tdraw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        lx = max(2, w - tw - 4)
        tdraw.text((lx + 1, y - 13), label, fill=(0, 0, 0), font=font)
        tdraw.text((lx, y - 14), label, fill=(255, 240, 0), font=font)
    return out


def encode_jpeg(img: Image.Image, quality: int = 68) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def to_data_uri(jpeg_bytes: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")


@dataclass
class UITarget:
    name: str
    instruction: str
    # Pixel bbox (x0, y0, x1, y1) in 1024x640
    px_box: tuple[int, int, int, int]
    scene_id: int

    def norm_box(self, w: int = 1024, h: int = 640) -> tuple[float, float, float, float]:
        x0, y0, x1, y1 = self.px_box
        return (x0 * 1000 / w, y0 * 1000 / h, x1 * 1000 / w, y1 * 1000 / h)

    def norm_center(self, w: int = 1024, h: int = 640) -> tuple[float, float]:
        nx0, ny0, nx1, ny1 = self.norm_box(w, h)
        return ((nx0 + nx1) / 2, (ny0 + ny1) / 2)


def make_desktop_scene(seed: int = 0, w: int = 1024, h: int = 640) -> tuple[Image.Image, list[UITarget]]:
    """Render a realistic Chinese/English desktop web-app screenshot with known UI element bboxes."""
    img = Image.new("RGB", (w, h), (245, 247, 250))
    draw = ImageDraw.Draw(img)
    f_sm = _load_font(12)
    f_md = _load_font(14)
    f_lg = _load_font(17)

    # Top macOS-like app bar (0..44)
    draw.rectangle([0, 0, w, 44], fill=(30, 35, 48))
    draw.ellipse([14, 15, 26, 27], fill=(255, 95, 86))
    draw.ellipse([34, 15, 46, 27], fill=(255, 189, 46))
    draw.ellipse([54, 15, 66, 27], fill=(39, 201, 63))
    draw.text((84, 13), f"WindWorkspace 企业工作台 #{seed}", fill=(235, 240, 248), font=f_md)

    # Top search bar
    search_box = (340, 8, 660, 36)
    draw.rounded_rectangle(search_box, radius=6, fill=(48, 55, 72), outline=(85, 95, 118))
    draw.text((354, 14), "搜索文档、联系人或命令...", fill=(165, 175, 195), font=f_sm)

    # Top-right notification bell (small 28x28)
    bell_box = (936, 8, 964, 36)
    draw.rounded_rectangle(bell_box, radius=6, fill=(52, 60, 80))
    draw.text((944, 14), "铃", fill=(255, 210, 80), font=f_sm)
    draw.ellipse([956, 9, 963, 16], fill=(239, 68, 68))

    # Top-right user avatar
    draw.ellipse([976, 9, 1004, 37], fill=(59, 130, 246))
    draw.text((984, 15), "张", fill=(255, 255, 255), font=f_sm)

    # Left sidebar (0..188, 44..640)
    draw.rectangle([0, 44, 188, h], fill=(255, 255, 255), outline=(226, 232, 240))
    nav_items = ["项目总览", "任务看板", "文档中心", "财务报表", "消息通知", "系统设置"]
    nav_boxes: dict[str, tuple[int, int, int, int]] = {}
    for i, label in enumerate(nav_items):
        y0 = 64 + i * 44
        box = (14, y0, 174, y0 + 34)
        nav_boxes[label] = box
        active = (i == (seed % 3))
        fill = (239, 246, 255) if active else (255, 255, 255)
        fg = (37, 99, 235) if active else (51, 65, 85)
        draw.rounded_rectangle(box, radius=6, fill=fill)
        draw.text((28, y0 + 9), label, fill=fg, font=f_md)

    # Main content header tabs (204..1004, 56..96)
    tabs = ["概览数据", "审批明细", "财务报表", "操作日志"]
    tab_boxes: dict[str, tuple[int, int, int, int]] = {}
    tx = 208
    for i, tlabel in enumerate(tabs):
        box = (tx, 58, tx + 96, 88)
        tab_boxes[tlabel] = box
        fill = (37, 99, 235) if i == 0 else (226, 232, 240)
        fg = (255, 255, 255) if i == 0 else (51, 65, 85)
        draw.rounded_rectangle(box, radius=5, fill=fill)
        draw.text((tx + 18, 65), tlabel, fill=fg, font=f_sm)
        tx += 108

    # Dense toolbar on the right of tabs
    export_box = (812, 58, 892, 88)
    draw.rounded_rectangle(export_box, radius=5, fill=(16, 185, 129))
    draw.text((824, 65), "导出PDF", fill=(255, 255, 255), font=f_sm)

    refresh_box = (902, 58, 962, 88)
    draw.rounded_rectangle(refresh_box, radius=5, fill=(241, 245, 249), outline=(203, 213, 225))
    draw.text((918, 65), "刷新", fill=(51, 65, 85), font=f_sm)

    # Data table card (208..620, 106..388)
    draw.rounded_rectangle([208, 106, 620, 388], radius=8, fill=(255, 255, 255), outline=(226, 232, 240))
    draw.text((224, 118), f"近期订单列表 (批次 {seed})", fill=(15, 23, 42), font=f_lg)
    headers = ["编号", "负责人", "金额", "状态"]
    col_x = [220, 290, 390, 490, 606]
    draw.rectangle([220, 148, 606, 178], fill=(248, 250, 252), outline=(226, 232, 240))
    for i, hd in enumerate(headers):
        draw.text((col_x[i] + 10, 156), hd, fill=(71, 85, 105), font=f_sm)

    rows = [
        ("A101", "张三", "¥1,200", "已付款"),
        ("A102", "李四", "¥3,850", "待审核"),
        ("A103", "王五", "¥920", "处理中"),
        ("A104", "赵六", "¥5,400", "已完成"),
    ]
    wangwu_status_box = (490, 178 + 2 * 38, 606, 178 + 3 * 38)
    for r_idx, row in enumerate(rows):
        ry0 = 178 + r_idx * 38
        ry1 = ry0 + 38
        bg = (255, 255, 255) if r_idx % 2 == 0 else (249, 250, 251)
        draw.rectangle([220, ry0, 606, ry1], fill=bg, outline=(226, 232, 240))
        for c_idx, val in enumerate(row):
            draw.text((col_x[c_idx] + 10, ry0 + 11), val, fill=(30, 41, 59), font=f_sm)

    # Pagination bar inside table card
    prev_box = (412, 344, 480, 372)
    next_box = (526, 344, 596, 372)
    draw.rounded_rectangle(prev_box, radius=4, fill=(241, 245, 249), outline=(203, 213, 225))
    draw.text((426, 351), "上一页", fill=(100, 116, 139), font=f_sm)
    draw.text((494, 351), "1/5", fill=(71, 85, 105), font=f_sm)
    draw.rounded_rectangle(next_box, radius=4, fill=(239, 246, 255), outline=(147, 197, 253))
    draw.text((540, 351), "下一页", fill=(37, 99, 235), font=f_sm)

    # Right modal/dialog card (644..1000, 106..440)
    draw.rounded_rectangle([644, 106, 1000, 440], radius=10, fill=(255, 255, 255), outline=(148, 163, 184), width=2)
    draw.text((664, 122), "新建审批通知", fill=(15, 23, 42), font=f_lg)

    # Tiny modal close button X (24x24)
    close_box = (962, 118, 986, 142)
    draw.rounded_rectangle(close_box, radius=4, fill=(254, 226, 226), outline=(248, 113, 113))
    draw.text((969, 121), "×", fill=(220, 38, 38), font=f_md)

    # Form field: email input
    draw.text((664, 162), "收件人邮箱", fill=(71, 85, 105), font=f_sm)
    email_box = (664, 182, 980, 214)
    draw.rounded_rectangle(email_box, radius=5, fill=(255, 255, 255), outline=(148, 163, 184))
    draw.text((674, 191), "finance@company.com", fill=(148, 163, 184), font=f_sm)

    # Form field: note
    draw.text((664, 228), "备注说明", fill=(71, 85, 105), font=f_sm)
    draw.rounded_rectangle([664, 248, 980, 312], radius=5, fill=(248, 250, 252), outline=(203, 213, 225))
    draw.text((674, 260), f"第 {seed} 季度报销核算", fill=(71, 85, 105), font=f_sm)

    # Checkbox
    chk_box = (664, 330, 682, 348)
    draw.rectangle(chk_box, fill=(255, 255, 255), outline=(100, 116, 139), width=2)
    draw.text((690, 332), "我已阅读并同意协议", fill=(51, 65, 85), font=f_sm)
    chk_full_box = (664, 328, 815, 350)

    # Cancel & Submit buttons
    cancel_box = (776, 384, 856, 418)
    submit_box = (872, 384, 980, 418)
    draw.rounded_rectangle(cancel_box, radius=6, fill=(241, 245, 249), outline=(203, 213, 225))
    draw.text((800, 394), "取消", fill=(51, 65, 85), font=f_md)
    draw.rounded_rectangle(submit_box, radius=6, fill=(37, 99, 235))
    draw.text((896, 394), "确认保存", fill=(255, 255, 255), font=f_md)

    # Bottom status card (208..1000, 464..616)
    draw.rounded_rectangle([208, 464, 1000, 616], radius=8, fill=(255, 255, 255), outline=(226, 232, 240))
    draw.text((224, 480), f"实时监控摘要 · 帧序号 {seed} · 节点状态正常", fill=(30, 41, 59), font=f_md)
    # Vary some visual bars with seed so every frame is genuinely distinct
    for b in range(12):
        bx = 230 + b * 60
        bh = 25 + ((seed * 17 + b * 31) % 75)
        draw.rectangle([bx, 598 - bh, bx + 36, 598], fill=(96, 165, 250))

    targets = [
        UITarget("modal_close_x", "点击右上角弹窗的红色关闭叉号按钮", close_box, seed),
        UITarget("export_pdf", "点击工具栏里的绿色导出PDF按钮", export_box, seed),
        UITarget("primary_save", "点击弹窗右下角的蓝色确认保存按钮", submit_box, seed),
        UITarget("email_input", "点击收件人邮箱输入框", email_box, seed),
        UITarget("sidebar_settings", "点击左侧菜单栏里的系统设置", nav_boxes["系统设置"], seed),
        UITarget("table_wangwu_status", "点击订单列表里王五那一行的状态单元格", wangwu_status_box, seed),
        UITarget("next_page", "点击订单列表底部的下一页按钮", next_box, seed),
        UITarget("agree_checkbox", "勾选我已阅读并同意协议前面的复选框", chk_full_box, seed),
        UITarget("top_search", "点击顶部居中的搜索框", search_box, seed),
        UITarget("tab_finance", "点击顶部标签栏里的财务报表标签", tab_boxes["财务报表"], seed),
        UITarget("cancel_btn", "点击弹窗里的取消按钮", cancel_box, seed),
        UITarget("bell_icon", "点击最右上角顶栏的黄色铃铛图标", bell_box, seed),
    ]
    return img, targets


@dataclass
class StreamResult:
    ttft_ms: float
    first_line_ms: float
    total_ms: float
    text: str
    reasoning: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int | None
    decode_tps: float


async def stream_chat(
    client: httpx.AsyncClient,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int = 96,
    temperature: float = 0.0,
    enable_thinking: bool = False,
) -> StreamResult:
    payload: dict[str, Any] = {
        "model": MODEL_NAME,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
        "stream_options": {"include_usage": True},
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
    }
    t0 = time.perf_counter()
    ttft_ms: float | None = None
    first_line_ms: float | None = None
    chunks: list[str] = []
    reasoning_chunks: list[str] = []
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens: int | None = None

    async with client.stream("POST", f"{BASE_URL}/v1/chat/completions", json=payload, timeout=120.0) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line.startswith("data: "):
                continue
            data_str = line[6:].strip()
            if data_str == "[DONE]":
                break
            obj = json.loads(data_str)
            usage = obj.get("usage")
            if usage:
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
                ptd = usage.get("prompt_tokens_details")
                if isinstance(ptd, dict) and "cached_tokens" in ptd:
                    cached_tokens = int(ptd["cached_tokens"])
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            rc = delta.get("reasoning_content")
            cc = delta.get("content")
            now_ms = (time.perf_counter() - t0) * 1000.0
            if rc:
                if ttft_ms is None:
                    ttft_ms = now_ms
                reasoning_chunks.append(rc)
            if cc:
                if ttft_ms is None:
                    ttft_ms = now_ms
                chunks.append(cc)
                if first_line_ms is None and "\n" in "".join(chunks):
                    first_line_ms = now_ms

    total_ms = (time.perf_counter() - t0) * 1000.0
    text = "".join(chunks)
    reasoning = "".join(reasoning_chunks)
    if ttft_ms is None:
        ttft_ms = total_ms
    if first_line_ms is None:
        first_line_ms = total_ms

    decode_s = max(1e-6, (total_ms - ttft_ms) / 1000.0)
    decode_tokens = max(0, completion_tokens - 1)
    decode_tps = decode_tokens / decode_s if decode_tokens > 0 else 0.0
    return StreamResult(
        ttft_ms=ttft_ms,
        first_line_ms=first_line_ms,
        total_ms=total_ms,
        text=text,
        reasoning=reasoning,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
        decode_tps=decode_tps,
    )


def parse_first_click(text: str) -> tuple[str, tuple[int, int] | None, bool]:
    """Parse DSL using LiteDive's real StreamDSLParser."""
    parser = StreamDSLParser()
    actions = parser.feed(text + "\n") + parser.flush()
    valid_dsl = len(actions) > 0 and not text.strip().startswith("```")
    for act in actions:
        if act.op in ("c", "dc", "rc", "m") and "x" in act.args and "y" in act.args:
            return act.raw, (int(act.args["x"]), int(act.args["y"])), valid_dsl
    # Fallback regex check if model output raw coords
    m = re.search(r"\b(?:c|dc|rc|m)\s+(\d+)\s+(\d+)", text)
    if m:
        return m.group(0), (int(m.group(1)), int(m.group(2))), valid_dsl
    return text.strip().splitlines()[0] if text.strip() else "", None, False


async def run_benchmarks() -> dict[str, Any]:
    report: dict[str, Any] = {"base_url": BASE_URL, "model": MODEL_NAME}
    limits = httpx.Limits(max_connections=32, max_keepalive_connections=16)
    async with httpx.AsyncClient(limits=limits) as client:
        # Warm up connection & system prompt once
        print("=" * 78)
        print("M1 Benchmark Suite: Qwen4-35B-A3B-NVFP4 on SGLang (RTX PRO 6000 Blackwell)")
        print("=" * 78)

        # Print active server flags for reproducibility
        try:
            sinfo = (await client.get(f"{BASE_URL}/get_server_info", timeout=10.0)).json()
            flags = {
                k: sinfo.get(k)
                for k in (
                    "speculative_algorithm",
                    "speculative_num_steps",
                    "speculative_num_draft_tokens",
                    "mm_preprocess_cache_size_mb",
                    "mm_processor_worker_num",
                    "kv_cache_dtype",
                    "uses_mamba_radix_cache",
                    "mamba_track_interval",
                    "chunked_prefill_size",
                )
            }
            report["server_flags"] = flags
            print("Active Server Flags:", json.dumps(flags, ensure_ascii=False))
        except Exception as e:
            print("Could not fetch server info:", e)

        # ------------------------------------------------------------------
        # BENCH 1: Cold/Warm Single-Frame Latency (1024x640 vs 384x384 Delta + /dev/shm)
        # ------------------------------------------------------------------
        print("\n[Bench 1] Single-Frame Latency: 1024x640 Full vs 384x384 Delta & /dev/shm vs Base64")
        img_full, _ = make_desktop_scene(seed=100)
        img_full_grid = overlay_ruler_pil(img_full)
        jpg_full = encode_jpeg(img_full_grid)
        uri_full = to_data_uri(jpg_full)

        # 384x384 foveated crop around modal dialog
        crop_delta = img_full_grid.crop((620, 100, 1004, 484))
        jpg_delta = encode_jpeg(crop_delta)
        uri_delta = to_data_uri(jpg_delta)

        # Unique system suffix per sub-test if we want cold vs warm
        sys_msg = {"role": "system", "content": FROZEN_INSTRUCTIONS}

        # 1a. Cold 1024x640 (brand-new image, system prompt warmed after first call)
        cold_res = await stream_chat(
            client,
            [
                sys_msg,
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": uri_full}},
                        {"type": "text", "text": "[App: WindWorkspace] 点击蓝色确认保存按钮"},
                    ],
                },
            ],
            max_tokens=48,
        )

        # 1b. Warm system + fresh 1024x640 frames (5 runs with different frames -> true new-frame TTFT)
        fresh_full_ttfts, fresh_full_first, fresh_full_tps = [], [], []
        full_prompt_tok = 0
        for i in range(5):
            im, _ = make_desktop_scene(seed=110 + i)
            uri = to_data_uri(encode_jpeg(overlay_ruler_pil(im)))
            r = await stream_chat(
                client,
                [
                    sys_msg,
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": uri}},
                            {"type": "text", "text": "[App: WindWorkspace] 点击弹窗右下角的蓝色确认保存按钮"},
                        ],
                    },
                ],
                max_tokens=48,
            )
            fresh_full_ttfts.append(r.ttft_ms)
            fresh_full_first.append(r.first_line_ms)
            if r.decode_tps > 0:
                fresh_full_tps.append(r.decode_tps)
            full_prompt_tok = r.prompt_tokens

        # 1c. Warm system + fresh 384x384 Delta frames (5 runs)
        fresh_delta_ttfts, fresh_delta_first = [], []
        delta_prompt_tok = 0
        for i in range(5):
            im, _ = make_desktop_scene(seed=120 + i)
            crop = overlay_ruler_pil(im).crop((620, 100, 1004, 484))
            uri = to_data_uri(encode_jpeg(crop))
            r = await stream_chat(
                client,
                [
                    sys_msg,
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": uri}},
                            {"type": "text", "text": "[Delta ROI 620..1004,100..484] 点击蓝色确认保存按钮"},
                        ],
                    },
                ],
                max_tokens=48,
            )
            fresh_delta_ttfts.append(r.ttft_ms)
            fresh_delta_first.append(r.first_line_ms)
            delta_prompt_tok = r.prompt_tokens

        # 1d. Test /dev/shm local path support vs Base64
        shm_path = "/dev/shm/litedive_bench_test.jpg"
        shm_supported = False
        shm_ttfts = []
        try:
            for i in range(3):
                im, _ = make_desktop_scene(seed=130 + i)
                Path(shm_path).write_bytes(encode_jpeg(overlay_ruler_pil(im)))
                r = await stream_chat(
                    client,
                    [
                        sys_msg,
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": f"file://{shm_path}"}},
                                {"type": "text", "text": "点击蓝色确认保存按钮"},
                            ],
                        },
                    ],
                    max_tokens=32,
                )
                shm_ttfts.append(r.ttft_ms)
            shm_supported = True
        except Exception as e:
            shm_err = str(e)[:120]
        else:
            shm_err = ""
        finally:
            if os.path.exists(shm_path):
                os.remove(shm_path)

        print(f"  Cold 1024x640 (incl. sys prefill): TTFT={cold_res.ttft_ms:.1f}ms | FirstLine={cold_res.first_line_ms:.1f}ms | prompt_tok={cold_res.prompt_tokens} | out={cold_res.text.strip()!r}")
        print(f"  Fresh 1024x640 (5x median, sys cached): TTFT={statistics.median(fresh_full_ttfts):.1f}ms (min={min(fresh_full_ttfts):.1f}, max={max(fresh_full_ttfts):.1f}) | FirstLine={statistics.median(fresh_full_first):.1f}ms | prompt_tok={full_prompt_tok}")
        print(f"  Fresh 384x384 Delta (5x median):        TTFT={statistics.median(fresh_delta_ttfts):.1f}ms (min={min(fresh_delta_ttfts):.1f}, max={max(fresh_delta_ttfts):.1f}) | FirstLine={statistics.median(fresh_delta_first):.1f}ms | prompt_tok={delta_prompt_tok} (saved {full_prompt_tok - delta_prompt_tok} visual tok)")
        if shm_supported:
            print(f"  /dev/shm file:// URL (3x median):       SUPPORTED! TTFT={statistics.median(shm_ttfts):.1f}ms")
        else:
            print(f"  /dev/shm file:// URL:                   NOT enabled ({shm_err})")

        report["bench1"] = {
            "cold_ttft_ms": round(cold_res.ttft_ms, 2),
            "fresh_1024_ttft_median_ms": round(statistics.median(fresh_full_ttfts), 2),
            "fresh_1024_first_line_median_ms": round(statistics.median(fresh_full_first), 2),
            "fresh_1024_prompt_tokens": full_prompt_tok,
            "fresh_384_ttft_median_ms": round(statistics.median(fresh_delta_ttfts), 2),
            "fresh_384_first_line_median_ms": round(statistics.median(fresh_delta_first), 2),
            "fresh_384_prompt_tokens": delta_prompt_tok,
            "shm_file_url_supported": shm_supported,
            "shm_ttft_median_ms": round(statistics.median(shm_ttfts), 2) if shm_ttfts else None,
        }

        # ------------------------------------------------------------------
        # BENCH 2: Hybrid RadixCache Pre-warmed Image Hit Verification
        # ------------------------------------------------------------------
        print("\n[Bench 2] Speech-Start Pre-Push Image RadixCache Verification (5x)")
        unwarmed_ttfts = []
        prewarm_costs = []
        warmed_ttfts = []
        warmed_first_lines = []
        same_turn_reuse_ttfts = []

        for i in range(5):
            # Unique history salt so each trial starts from a brand new image
            salt_hist = [
                sys_msg,
                {"role": "user", "content": f"会话 {uuid.uuid4().hex[:8]} 历史记录：打开工作台"},
                {"role": "assistant", "content": 'o "WindWorkspace"\ndone "已打开"'},
            ]
            # Control: Unwarmed fresh image
            im_ctrl, _ = make_desktop_scene(seed=200 + i)
            uri_ctrl = to_data_uri(encode_jpeg(overlay_ruler_pil(im_ctrl)))
            r_ctrl = await stream_chat(
                client,
                salt_hist
                + [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": uri_ctrl}},
                            {"type": "text", "text": "点击蓝色确认保存按钮"},
                        ],
                    }
                ],
                max_tokens=32,
            )
            unwarmed_ttfts.append(r_ctrl.ttft_ms)

            # Treatment: Pre-push image at speech.start (max_tokens=1), then append transcript at speech.end
            im_pre, _ = make_desktop_scene(seed=250 + i)
            uri_pre = to_data_uri(encode_jpeg(overlay_ruler_pil(im_pre)))
            r_pre = await stream_chat(
                client,
                salt_hist
                + [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": uri_pre}},
                        ],
                    }
                ],
                max_tokens=1,
            )
            prewarm_costs.append(r_pre.total_ms)

            r_hit = await stream_chat(
                client,
                salt_hist
                + [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": uri_pre}},
                            {"type": "text", "text": "点击蓝色确认保存按钮"},
                        ],
                    }
                ],
                max_tokens=32,
            )
            warmed_ttfts.append(r_hit.ttft_ms)
            warmed_first_lines.append(r_hit.first_line_ms)

            # Also test 2nd identical-image follow-up (frame_hash reuse when screen didn't change)
            r_reuse = await stream_chat(
                client,
                salt_hist
                + [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": uri_pre}},
                            {"type": "text", "text": "点击弹窗里的取消按钮"},
                        ],
                    }
                ],
                max_tokens=32,
            )
            same_turn_reuse_ttfts.append(r_reuse.ttft_ms)

        unwarmed_med = statistics.median(unwarmed_ttfts)
        warmed_med = statistics.median(warmed_ttfts)
        drop_pct = (1.0 - warmed_med / unwarmed_med) * 100.0 if unwarmed_med > 0 else 0.0
        print(f"  Unwarmed fresh 1024x640 TTFT:    {unwarmed_med:.1f}ms  (all: {[round(x,1) for x in unwarmed_ttfts]})")
        print(f"  Pre-warm cost (during speech):   {statistics.median(prewarm_costs):.1f}ms")
        print(f"  Pre-warmed speech.end TTFT:      {warmed_med:.1f}ms  (all: {[round(x,1) for x in warmed_ttfts]})  -> DROP {drop_pct:.1f}%!")
        print(f"  Pre-warmed First-Line DSL:       {statistics.median(warmed_first_lines):.1f}ms")
        print(f"  Static-frame reuse TTFT:         {statistics.median(same_turn_reuse_ttfts):.1f}ms")

        # 2b. Native SGLang /generate streaming pre-warm cut cleanly at <|vision_end|>
        gen_unwarmed_ttfts, gen_warmed_ttfts, gen_warmed_first, gen_cached_list, gen_prompt_list = [], [], [], [], []

        async def stream_generate(prompt_text: str, image_uri: str, max_new_tokens: int = 32):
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
            async with client.stream("POST", f"{BASE_URL}/generate", json=payload, timeout=60.0) as resp:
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
            return (
                ttft_ms or total_ms,
                first_line_ms or total_ms,
                total_ms,
                last_text,
                int(meta.get("prompt_tokens") or 0),
                int(meta.get("cached_tokens") or 0),
            )

        for i in range(5):
            salt = uuid.uuid4().hex[:8]
            prefix = (
                f"<|im_start|>system\n{FROZEN_INSTRUCTIONS}<|im_end|>\n"
                f"<|im_start|>user\n会话 {salt} 打开工作台<|im_end|>\n"
                f"<|im_start|>assistant\n<think>\n\n</think>\n\no \"WindWorkspace\"\ndone \"已打开\"<|im_end|>\n"
                f"<|im_start|>user\n<|vision_start|><|image_pad|><|vision_end|>"
            )
            tail = "点击弹窗右下角的蓝色确认保存按钮<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"

            # Unwarmed control via /generate
            im_u, _ = make_desktop_scene(seed=800 + i)
            uri_u = to_data_uri(encode_jpeg(im_u))
            u_ttft, _, _, _, _, _ = await stream_generate(prefix + tail, uri_u, 32)
            gen_unwarmed_ttfts.append(u_ttft)

            # Pre-warmed via /generate (cut cleanly right at <|vision_end|>)
            im_w, _ = make_desktop_scene(seed=850 + i)
            uri_w = to_data_uri(encode_jpeg(im_w))
            await stream_generate(prefix, uri_w, 1)
            w_ttft, w_first, _, _, p_tok, c_tok = await stream_generate(prefix + tail, uri_w, 32)
            gen_warmed_ttfts.append(w_ttft)
            gen_warmed_first.append(w_first)
            gen_prompt_list.append(p_tok)
            gen_cached_list.append(c_tok)

        gu_med = statistics.median(gen_unwarmed_ttfts)
        gw_med = statistics.median(gen_warmed_ttfts)
        g_drop = (1.0 - gw_med / gu_med) * 100.0 if gu_med > 0 else 0.0
        print(f"  [Native /generate] Unwarmed TTFT:   {gu_med:.1f}ms")
        print(
            f"  [Native /generate] Pre-warmed TTFT: {gw_med:.1f}ms (all: {[round(x,1) for x in gen_warmed_ttfts]}) -> DROP {g_drop:.1f}%!"
        )
        print(
            f"  [Native /generate] First-Line DSL:  {statistics.median(gen_warmed_first):.1f}ms | "
            f"cached_tokens={int(statistics.median(gen_cached_list))}/{int(statistics.median(gen_prompt_list))}"
        )

        report["bench2"] = {
            "unwarmed_ttft_median_ms": round(unwarmed_med, 2),
            "prewarm_cost_median_ms": round(statistics.median(prewarm_costs), 2),
            "prewarmed_ttft_median_ms": round(warmed_med, 2),
            "prewarmed_first_line_median_ms": round(statistics.median(warmed_first_lines), 2),
            "ttft_reduction_pct": round(drop_pct, 1),
            "static_reuse_ttft_median_ms": round(statistics.median(same_turn_reuse_ttfts), 2),
            "native_gen_unwarmed_ttft_median_ms": round(gu_med, 2),
            "native_gen_prewarmed_ttft_median_ms": round(gw_med, 2),
            "native_gen_prewarmed_first_line_median_ms": round(statistics.median(gen_warmed_first), 2),
            "native_gen_cached_tokens_median": int(statistics.median(gen_cached_list)),
            "native_gen_prompt_tokens_median": int(statistics.median(gen_prompt_list)),
            "native_gen_ttft_reduction_pct": round(g_drop, 1),
        }

        # ------------------------------------------------------------------
        # BENCH 3: 20-Turn O(1) Single-Image Prefix Tree vs Naive Multi-Image
        # ------------------------------------------------------------------
        print("\n[Bench 3] 20-Turn O(1) Single-Image Prefix Tree Stability vs Naive Multi-Image")
        session_tag = uuid.uuid4().hex[:6]
        o1_history: list[dict[str, Any]] = [
            sys_msg,
            {"role": "user", "content": f"[Session {session_tag}] 开始办公任务"},
            {"role": "assistant", "content": 'say "好的"'},
        ]
        o1_turns = []
        turn_prompts = [
            "点击顶部搜索框",
            "点击导出PDF按钮",
            "点击蓝色确认保存按钮",
            "点击左侧系统设置",
            "点击订单列表下一页",
        ]
        for turn in range(1, 21):
            im, _ = make_desktop_scene(seed=300 + turn)
            uri = to_data_uri(encode_jpeg(overlay_ruler_pil(im)))
            instr = turn_prompts[(turn - 1) % len(turn_prompts)]
            # Pre-warm + query OR direct fresh frame (measure direct fresh frame to test pure prefix scaling)
            msgs = o1_history + [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": uri}},
                        {"type": "text", "text": f"[Turn {turn}] {instr}"},
                    ],
                }
            ]
            r = await stream_chat(client, msgs, max_tokens=32)
            out_line = r.text.strip().splitlines()[0] if r.text.strip() else "c 500 500"
            o1_turns.append({
                "turn": turn,
                "ttft_ms": round(r.ttft_ms, 1),
                "first_line_ms": round(r.first_line_ms, 1),
                "prompt_tokens": r.prompt_tokens,
            })
            # Strip image, keep compact text trajectory -> forms exact prefix tree for next turn!
            o1_history.append({"role": "user", "content": f"[Turn {turn}] {instr} | 已执行回执: ok"})
            o1_history.append({"role": "assistant", "content": out_line})

        for row in o1_turns:
            if row["turn"] in (1, 2, 5, 10, 15, 20):
                print(f"  O(1) Turn {row['turn']:2d}: TTFT={row['ttft_ms']:5.1f}ms | FirstLine={row['first_line_ms']:5.1f}ms | prompt_tok={row['prompt_tokens']}")
        t_early = statistics.median([x["ttft_ms"] for x in o1_turns[1:5]])
        t_late = statistics.median([x["ttft_ms"] for x in o1_turns[15:20]])
        drift_pct = (t_late - t_early) / max(1e-6, t_early) * 100.0
        print(f"  O(1) Drift (Turns 16-20 vs Turns 2-5): {t_early:.1f}ms -> {t_late:.1f}ms ({drift_pct:+.1f}%)")

        # Naive comparison: keep accumulating 1..5 full images in context (cold per image count, fresh prefix)
        naive_rows = []
        naive_msgs: list[dict[str, Any]] = [
            sys_msg,
            {"role": "user", "content": f"[NaiveSession {uuid.uuid4().hex[:6]}] 开始"},
            {"role": "assistant", "content": 'say "好的"'},
        ]
        for k in range(1, 6):
            im, _ = make_desktop_scene(seed=400 + k)
            uri = to_data_uri(encode_jpeg(overlay_ruler_pil(im)))
            naive_msgs.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": uri}},
                        {"type": "text", "text": f"[NaiveTurn {k}] 点击蓝色确认保存按钮"},
                    ],
                }
            )
            r = await stream_chat(client, naive_msgs, max_tokens=32)
            naive_rows.append({"images": k, "ttft_ms": round(r.ttft_ms, 1), "prompt_tokens": r.prompt_tokens})
            naive_msgs.append({"role": "assistant", "content": r.text.strip() or "c 926 626"})
            print(f"  Naive {k} images in history: TTFT={r.ttft_ms:5.1f}ms | prompt_tok={r.prompt_tokens}")

        report["bench3"] = {
            "o1_turns": o1_turns,
            "o1_early_median_ms": round(t_early, 2),
            "o1_late_median_ms": round(t_late, 2),
            "o1_drift_pct": round(drift_pct, 1),
            "naive_multi_image": naive_rows,
        }

        # ------------------------------------------------------------------
        # BENCH 4: 0..1000 UI Grounding Precision (12 Targets, Grid ON vs Grid OFF)
        # ------------------------------------------------------------------
        print("\n[Bench 4] 0..1000 Grounding Accuracy (12 Desktop Targets: show_grid=True vs False)")
        base_img, targets = make_desktop_scene(seed=500)
        img_grid_on = overlay_ruler_pil(base_img)
        uri_grid_on = to_data_uri(encode_jpeg(img_grid_on, quality=75))
        uri_grid_off = to_data_uri(encode_jpeg(base_img, quality=75))

        norm_sys_msg = {
            "role": "system",
            "content": FROZEN_INSTRUCTIONS
            + "\n【坐标归一化铁律】所有坐标 (X, Y) 均按当前图像自身宽高归一化到 0..1000（左上角=(0,0)，正中央=(500,500)，最右边缘 X=1000，最底边缘 Y=1000），绝不可输出像素坐标！",
        }
        grounding_summary: dict[str, Any] = {}
        for mode_name, uri, sm in (
            ("grid_on", uri_grid_on, sys_msg),
            ("grid_off", uri_grid_off, sys_msg),
            ("grid_off+hint", uri_grid_off, norm_sys_msg),
        ):
            hits = 0
            hits_snap10 = 0
            valid_dsl_cnt = 0
            err_norms = []
            err_pxs = []
            details = []
            for t in targets:
                r = await stream_chat(
                    client,
                    [
                        sm,
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": uri}},
                                {"type": "text", "text": f"请直接输出一次点击动作完成：{t.instruction}"},
                            ],
                        },
                    ],
                    max_tokens=32,
                )
                raw_line, pt, is_valid = parse_first_click(r.text)
                if is_valid:
                    valid_dsl_cnt += 1
                nx0, ny0, nx1, ny1 = t.norm_box()
                cx, cy = t.norm_center()
                hit = False
                hit_snap = False
                err_n = None
                err_p = None
                if pt is not None:
                    px_n, py_n = pt
                    hit = (nx0 <= px_n <= nx1) and (ny0 <= py_n <= ny1)
                    # 10px snap tolerance (as in O(1) AXUIElement snap)
                    tol_x = 10 * 1000 / 1024
                    tol_y = 10 * 1000 / 640
                    hit_snap = (nx0 - tol_x <= px_n <= nx1 + tol_x) and (ny0 - tol_y <= py_n <= ny1 + tol_y)
                    err_n = math.hypot(px_n - cx, py_n - cy)
                    err_p = math.hypot((px_n - cx) * 1024 / 1000, (py_n - cy) * 640 / 1000)
                    err_norms.append(err_n)
                    err_pxs.append(err_p)
                if hit:
                    hits += 1
                if hit_snap:
                    hits_snap10 += 1
                details.append({
                    "target": t.name,
                    "pred": pt,
                    "raw": raw_line,
                    "gt_box": [round(nx0), round(ny0), round(nx1), round(ny1)],
                    "hit": hit,
                    "hit_snap10": hit_snap,
                    "err_px": round(err_p, 1) if err_p is not None else None,
                })
            mean_px = statistics.mean(err_pxs) if err_pxs else -1.0
            med_px = statistics.median(err_pxs) if err_pxs else -1.0
            print(
                f"  [{mode_name:8s}] Exact Hit: {hits}/{len(targets)} ({hits/len(targets)*100:.1f}%) | "
                f"+10px Snap: {hits_snap10}/{len(targets)} ({hits_snap10/len(targets)*100:.1f}%) | "
                f"DSL Valid: {valid_dsl_cnt}/{len(targets)} | MeanErr: {mean_px:.1f}px (Med: {med_px:.1f}px)"
            )
            for d in details:
                if not d["hit"]:
                    print(f"    MISS {d['target']:20s}: pred={d['pred']} raw={d['raw']!r} gt={d['gt_box']} err={d['err_px']}px snap={d['hit_snap10']}")
            grounding_summary[mode_name] = {
                "exact_hits": hits,
                "snap10_hits": hits_snap10,
                "total": len(targets),
                "dsl_valid": valid_dsl_cnt,
                "mean_err_px": round(mean_px, 2),
                "median_err_px": round(med_px, 2),
                "details": details,
            }
        report["bench4"] = grounding_summary

        # ------------------------------------------------------------------
        # BENCH 5: Slow-Brain Decode Throughput + Concurrent Interference + 4-Way Fast
        # ------------------------------------------------------------------
        print("\n[Bench 5] Slow-Brain Throughput & Fast/Slow Concurrent Isolation")
        # 5a. Pure slow-brain coding with enable_thinking=True
        slow_res = await stream_chat(
            client,
            [
                {"role": "system", "content": "你是一个资深的 Python 系统工程师，直接写出高质量代码。"},
                {"role": "user", "content": "用 Python asyncio 写一个支持连接池、心跳保活和指数退避重连的 WebSocket 客户端类，包含完整类型注解。"},
            ],
            max_tokens=512,
            temperature=0.0,
            enable_thinking=True,
        )
        print(
            f"  5a. Slow-Brain (thinking=True, {slow_res.completion_tokens} tok): "
            f"TTFT={slow_res.ttft_ms:.1f}ms | Total={slow_res.total_ms:.0f}ms | Decode={slow_res.decode_tps:.1f} tok/s"
        )

        # 5b. Fast-Brain concurrent WITH Slow-Brain generating
        im_conc, _ = make_desktop_scene(seed=601)
        uri_conc = to_data_uri(encode_jpeg(overlay_ruler_pil(im_conc)))

        async def _run_slow():
            return await stream_chat(
                client,
                [
                    {"role": "system", "content": "你是一个资深的 Python 架构师。"},
                    {"role": "user", "content": "请详细设计并实现一个带 LRU 淘汰策略的线程安全异步缓存库，给出完整代码和单元测试。"},
                ],
                max_tokens=512,
                temperature=0.0,
                enable_thinking=True,
            )

        async def _run_fast_during_slow():
            await asyncio.sleep(0.15)
            return await stream_chat(
                client,
                [
                    sys_msg,
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": uri_conc}},
                            {"type": "text", "text": "点击导出PDF按钮"},
                        ],
                    },
                ],
                max_tokens=32,
                temperature=0.0,
                enable_thinking=False,
            )

        slow_c, fast_c = await asyncio.gather(_run_slow(), _run_fast_during_slow())
        print(
            f"  5b. Fast during Slow: Fast TTFT={fast_c.ttft_ms:.1f}ms | FirstLine={fast_c.first_line_ms:.1f}ms "
            f"(Slow Decode={slow_c.decode_tps:.1f} tok/s)"
        )

        # 5c. 4-Way Concurrent Fast-Brain (4 different fresh 1024x640 screens simultaneously)
        conc_uris = []
        for i in range(4):
            im_i, _ = make_desktop_scene(seed=700 + i)
            conc_uris.append(to_data_uri(encode_jpeg(overlay_ruler_pil(im_i))))

        t_c4 = time.perf_counter()
        res_c4 = await asyncio.gather(
            *[
                stream_chat(
                    client,
                    [
                        sys_msg,
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": conc_uris[i]}},
                                {"type": "text", "text": "点击蓝色确认保存按钮"},
                            ],
                        },
                    ],
                    max_tokens=32,
                    temperature=0.0,
                    enable_thinking=False,
                )
                for i in range(4)
            ]
        )
        c4_wall = (time.perf_counter() - t_c4) * 1000.0
        c4_ttfts = [r.ttft_ms for r in res_c4]
        c4_first = [r.first_line_ms for r in res_c4]
        print(
            f"  5c. 4-Way Simultaneous Fast 1024x640: "
            f"TTFT median={statistics.median(c4_ttfts):.1f}ms, max={max(c4_ttfts):.1f}ms | "
            f"FirstLine max={max(c4_first):.1f}ms | Wall={c4_wall:.1f}ms"
        )

        report["bench5"] = {
            "slow_ttft_ms": round(slow_res.ttft_ms, 2),
            "slow_decode_tps": round(slow_res.decode_tps, 1),
            "slow_tokens": slow_res.completion_tokens,
            "fast_during_slow_ttft_ms": round(fast_c.ttft_ms, 2),
            "fast_during_slow_first_line_ms": round(fast_c.first_line_ms, 2),
            "fast_4way_ttft_median_ms": round(statistics.median(c4_ttfts), 2),
            "fast_4way_ttft_max_ms": round(max(c4_ttfts), 2),
            "fast_4way_first_line_max_ms": round(max(c4_first), 2),
        }

    out_file = Path(os.environ.get("BENCH_OUT", str(Path(__file__).resolve().parent / "bench_qwen4_baseline.json")))
    out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved full JSON report to: {out_file}")
    return report


if __name__ == "__main__":
    asyncio.run(run_benchmarks())
