"""Lightweight local API token usage tracker (JSONL persisted under .local/usage.jsonl).

Captures real usage payloads returned by:
- Bailian Qwen3.8-Omni-Flash-Realtime (main voice wire: source="omni", TTS wire: source="tts")
- DeepSeek-V4.1-Flash-1214 slow-brain co-processor (source="llm")
"""

from __future__ import annotations

import json
import threading
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_USAGE_PATH = Path(__file__).resolve().parent.parent / ".local" / "usage.jsonl"

# Reference Bailian China-Beijing public rates (CNY per 1,000,000 tokens; estimates only)
_OMNI_RATES = {
    "input": 1.8,       # text / vision input
    "cached": 0.36,     # 20% cache hit rate
    "audio_in": 15.0,   # audio input
    "output": 6.0,      # text output
    "audio_out": 36.0,  # audio output (CloudSpeaker TTS)
}
_LLM_RATES = {
    "input": 1.0,
    "cached": 0.2,
    "output": 2.0,
}


def estimate_cost_cny(source: str, bucket: dict[str, int]) -> float:
    """Estimate reference API cost in CNY from normalized token counters."""
    inp = max(0, int(bucket.get("input_tokens", 0)))
    out = max(0, int(bucket.get("output_tokens", 0)))
    cached = min(inp, max(0, int(bucket.get("cached_tokens", 0))))
    if source == "llm":
        uncached = max(0, inp - cached)
        cny = (cached * _LLM_RATES["cached"] + uncached * _LLM_RATES["input"] + out * _LLM_RATES["output"]) / 1_000_000.0
        return round(cny, 6)
    audio_in = min(max(0, inp - cached), max(0, int(bucket.get("audio_in_tokens", 0))))
    other_in = max(0, inp - cached - audio_in)
    audio_out = min(out, max(0, int(bucket.get("audio_out_tokens", 0))))
    text_out = max(0, out - audio_out)
    cny = (
        cached * _OMNI_RATES["cached"]
        + other_in * _OMNI_RATES["input"]
        + audio_in * _OMNI_RATES["audio_in"]
        + text_out * _OMNI_RATES["output"]
        + audio_out * _OMNI_RATES["audio_out"]
    ) / 1_000_000.0
    return round(cny, 6)


def today_usage_brief(path: Path = DEFAULT_USAGE_PATH) -> tuple[int, float]:
    """Return (today_total_tokens, today_estimated_cny) for live HUD cost display."""
    if not path.is_file():
        return 0, 0.0
    today = datetime.now().strftime("%Y-%m-%d")
    by_src: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "audio_in_tokens": 0,
            "audio_out_tokens": 0,
        }
    )
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        date = str(obj.get("date") or str(obj.get("ts") or "")[:10] or "")
        if date != today:
            continue
        src = str(obj.get("source") or "omni")
        b = by_src[src]
        inp = _int_field(obj, "input_tokens")
        out = _int_field(obj, "output_tokens")
        tot = _int_field(obj, "total_tokens") or (inp + out)
        b["input_tokens"] += inp
        b["output_tokens"] += out
        b["total_tokens"] += tot
        b["cached_tokens"] += _int_field(obj, "cached_tokens")
        b["audio_in_tokens"] += _int_field(obj, "audio_in_tokens")
        b["audio_out_tokens"] += _int_field(obj, "audio_out_tokens")
    total_tokens = sum(b["total_tokens"] for b in by_src.values())
    est_cny = sum(estimate_cost_cny(src, b) for src, b in by_src.items())
    return total_tokens, est_cny


def _int_field(d: dict[str, Any] | None, *keys: str) -> int:
    if not isinstance(d, dict):
        return 0
    for k in keys:
        val = d.get(k)
        if val is not None:
            try:
                return max(0, int(val))
            except (TypeError, ValueError):
                pass
    return 0


def normalize_usage(usage: dict[str, Any] | None) -> dict[str, int] | None:
    """Normalize Bailian Realtime / OpenAI-compatible usage dicts into uniform token counters."""
    if not isinstance(usage, dict) or not usage:
        return None
    inp = _int_field(usage, "input_tokens", "prompt_tokens")
    out = _int_field(usage, "output_tokens", "completion_tokens")
    total = _int_field(usage, "total_tokens") or (inp + out)
    if total <= 0:
        return None
    in_det = usage.get("input_token_details") or usage.get("prompt_tokens_details") or {}
    out_det = usage.get("output_token_details") or usage.get("completion_tokens_details") or {}
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": total,
        "cached_tokens": _int_field(in_det, "cached_tokens"),
        "audio_in_tokens": _int_field(in_det, "audio_tokens"),
        "image_in_tokens": _int_field(in_det, "image_tokens"),
        "audio_out_tokens": _int_field(out_det, "audio_tokens"),
    }


class UsageTracker:
    """Thread-safe local JSONL usage recorder + session accumulator."""

    def __init__(self, path: Path | None = DEFAULT_USAGE_PATH, *, enabled: bool = True) -> None:
        self.path = path
        self.enabled = enabled
        self._lock = threading.Lock()
        self._session: dict[str, dict[str, int]] = defaultdict(
            lambda: {
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cached_tokens": 0,
                "audio_in_tokens": 0,
                "image_in_tokens": 0,
                "audio_out_tokens": 0,
            }
        )

    def record(self, source: str, model: str, usage: dict[str, Any] | None) -> dict[str, int] | None:
        norm = normalize_usage(usage)
        if not self.enabled or norm is None:
            return None
        now = datetime.now()
        entry = {
            "ts": now.isoformat(timespec="seconds"),
            "date": now.strftime("%Y-%m-%d"),
            "source": source,
            "model": model,
            **norm,
        }
        with self._lock:
            bucket = self._session[source]
            bucket["calls"] += 1
            for k, v in norm.items():
                bucket[k] += v
            if self.path is not None:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.path.open("a", encoding="utf-8") as fp:
                        fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
                except OSError:
                    pass
        return norm

    def session_snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {k: dict(v) for k, v in self._session.items()}

    def session_summary(self) -> str:
        snap = self.session_snapshot()
        if not snap:
            return "[Usage] 本次会话暂无 token 消耗记录"
        parts: list[str] = []
        grand_total = 0
        grand_cny = 0.0
        for src, label in (("omni", "Omni"), ("tts", "TTS"), ("llm", "DeepSeek")):
            b = snap.get(src)
            if not b or b["calls"] == 0:
                continue
            grand_total += b["total_tokens"]
            grand_cny += estimate_cost_cny(src, b)
            cache_note = f" cache={b['cached_tokens']:,}" if b["cached_tokens"] else ""
            parts.append(
                f"{label}({b['calls']}次: in={b['input_tokens']:,} out={b['output_tokens']:,}{cache_note})"
            )
        loc = f" | 已记录至 {self.path}" if self.path is not None else ""
        return f"[Usage] 本次汇总 total={grand_total:,} (参考估算 ≈ ¥{grand_cny:.3f}) | " + " · ".join(parts) + loc


def format_usage_report(path: Path = DEFAULT_USAGE_PATH, *, days: int = 7) -> str:
    """Summarize historical local usage from .local/usage.jsonl (today, recent days, and all-time)."""
    if not path.is_file():
        return f"暂无本地用量记录（{path} 不存在）。运行语音会话后会自动累计统计。"

    today = datetime.now().strftime("%Y-%m-%d")
    cutoff = (datetime.now() - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")

    def _empty() -> dict[str, int]:
        return {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "audio_in_tokens": 0,
            "audio_out_tokens": 0,
        }

    by_day: dict[str, dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(_empty))
    all_time: dict[str, dict[str, int]] = defaultdict(_empty)
    records = 0

    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        src = str(obj.get("source") or "other")
        date = str(obj.get("date") or str(obj.get("ts") or "")[:10] or "unknown")
        inp = _int_field(obj, "input_tokens")
        out = _int_field(obj, "output_tokens")
        tot = _int_field(obj, "total_tokens") or (inp + out)
        cached = _int_field(obj, "cached_tokens")
        audio_in = _int_field(obj, "audio_in_tokens")
        audio_out = _int_field(obj, "audio_out_tokens")
        if tot <= 0:
            continue
        records += 1
        for bucket in (by_day[date][src], all_time[src]):
            bucket["calls"] += 1
            bucket["input_tokens"] += inp
            bucket["output_tokens"] += out
            bucket["total_tokens"] += tot
            bucket["cached_tokens"] += cached
            bucket["audio_in_tokens"] += audio_in
            bucket["audio_out_tokens"] += audio_out

    if records == 0:
        return f"暂无有效用量记录（{path}）。"

    def _fmt_group(title: str, group: dict[str, dict[str, int]]) -> list[str]:
        out_lines = [f"=== {title} ==="]
        tot_all = 0
        cny_all = 0.0
        for src, label in (("omni", "Omni 主脑"), ("tts", "CloudSpeaker 语音"), ("llm", "DeepSeek 写作/代码")):
            b = group.get(src)
            if not b or b["calls"] == 0:
                continue
            tot_all += b["total_tokens"]
            cny = estimate_cost_cny(src, b)
            cny_all += cny
            hit = (b["cached_tokens"] * 100.0 / b["input_tokens"]) if b["input_tokens"] > 0 else 0.0
            cache_str = f", cached={b['cached_tokens']:,} ({hit:.1f}%)" if b["cached_tokens"] else ""
            out_lines.append(
                f"  {label:<18} | {b['calls']:>4} 次 | in={b['input_tokens']:>9,} | out={b['output_tokens']:>8,} | total={b['total_tokens']:>9,}{cache_str} | ≈¥{cny:.3f}"
            )
        out_lines.append(f"  {'合计':<18} | total={tot_all:,} tokens | 参考估算 ≈ ¥{cny_all:.3f}")
        return out_lines

    lines: list[str] = [f"FastDive 本地 API Token 用量统计（数据源: {path}，共 {records} 条记录）", ""]
    if today in by_day:
        lines.extend(_fmt_group(f"今日 ({today})", by_day[today]))
        lines.append("")

    recent_days = sorted(d for d in by_day if d >= cutoff and d != today)
    for d in reversed(recent_days):
        lines.extend(_fmt_group(f"日期 {d}", by_day[d]))
        lines.append("")

    lines.extend(_fmt_group("历史累计", all_time))
    return "\n".join(lines)
