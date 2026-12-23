"""Lightweight local API token usage tracker (JSONL persisted under .local/usage.jsonl).

Captures real usage payloads returned by:
- Realtime WebSocket main wire (source="omni") & cloud TTS wire (source="tts")
- Independent OpenAI-compatible LLM co-processor (source="llm")
"""

from __future__ import annotations

import json
import threading
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .prefs import runtime_data_dir

DEFAULT_USAGE_PATH = runtime_data_dir() / "usage.jsonl"
DEFAULT_QUOTA_PATH = DEFAULT_USAGE_PATH.parent / "quota.json"


def format_tok_short(n: int) -> str:
    v = max(0, int(n or 0))
    if v >= 100_000_000:
        return f"{v / 100_000_000.0:.2f}亿"
    if v >= 10_000:
        return f"{v / 10_000.0:.1f}万"
    if v > 0:
        return f"{v:,}"
    return "0"


def save_quota_state(quota: dict[str, Any] | None, path: Path = DEFAULT_QUOTA_PATH) -> None:
    """Persist latest server-authoritative token quota snapshot for instant HUD display."""
    if not isinstance(quota, dict) or not quota:
        return
    try:
        payload = {
            "key_id": str(quota.get("key_id") or ""),
            "key_name": str(quota.get("key_name") or ""),
            "limit": int(quota.get("limit") or 0),
            "used": int(quota.get("used") or 0),
            "remaining": int(quota.get("remaining") if quota.get("remaining") is not None else -1),
            "today_used": int(quota.get("today_used") or 0),
            "unlimited": bool(quota.get("unlimited", False)),
            "date": datetime.now().strftime("%Y-%m-%d"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def load_quota_state(path: Path = DEFAULT_QUOTA_PATH) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        if isinstance(obj, dict) and ("remaining" in obj or "unlimited" in obj):
            if str(obj.get("date") or "") != datetime.now().strftime("%Y-%m-%d"):
                obj["today_used"] = 0
            return obj
    except (OSError, json.JSONDecodeError):
        pass
    return None


def today_usage_brief(path: Path = DEFAULT_USAGE_PATH) -> int:
    """Return today's total tokens for live HUD usage display."""
    if not path.is_file():
        return 0
    today = datetime.now().strftime("%Y-%m-%d")
    total_tokens = 0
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
        inp = _int_field(obj, "input_tokens")
        out = _int_field(obj, "output_tokens")
        tot = _int_field(obj, "total_tokens") or (inp + out)
        total_tokens += tot
    return total_tokens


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
    """Normalize Realtime / OpenAI-compatible usage dicts into uniform token counters."""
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
        self._quota: dict[str, Any] = load_quota_state() or {}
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

    def update_quota(self, quota: dict[str, Any] | None) -> None:
        if not isinstance(quota, dict) or not quota:
            return
        with self._lock:
            self._quota = dict(quota)
        save_quota_state(quota)

    def quota_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._quota)

    def session_snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {k: dict(v) for k, v in self._session.items()}

    def session_summary(self) -> str:
        snap = self.session_snapshot()
        if not snap:
            return "[Usage] 本次会话暂无 token 消耗记录"
        parts: list[str] = []
        grand_total = 0
        for src, label in (("local", "视觉快脑"), ("llm", "慢脑写作"), ("omni", "Realtime"), ("tts", "TTS")):
            b = snap.get(src)
            if not b or b["calls"] == 0:
                continue
            grand_total += b["total_tokens"]
            cache_note = f" cache={b['cached_tokens']:,}" if b["cached_tokens"] else ""
            parts.append(
                f"{label}({b['calls']}次: in={b['input_tokens']:,} out={b['output_tokens']:,}{cache_note})"
            )
        loc = f" | 已记录至 {self.path}" if self.path is not None else ""
        return f"[Usage] 本次汇总 total={grand_total:,} tokens | " + " · ".join(parts) + loc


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
        for src, label in (("local", "视觉快脑 (Qwen4)"), ("llm", "慢脑写作/代码"), ("omni", "Realtime 主脑"), ("tts", "云端语音 TTS")):
            b = group.get(src)
            if not b or b["calls"] == 0:
                continue
            tot_all += b["total_tokens"]
            hit = (b["cached_tokens"] * 100.0 / b["input_tokens"]) if b["input_tokens"] > 0 else 0.0
            cache_str = f", cached={b['cached_tokens']:,} ({hit:.1f}%)" if b["cached_tokens"] else ""
            out_lines.append(
                f"  {label:<18} | {b['calls']:>4} 次 | in={b['input_tokens']:>9,} | out={b['output_tokens']:>8,} | total={b['total_tokens']:>9,}{cache_str}"
            )
        out_lines.append(f"  {'合计':<18} | total={tot_all:,} tokens")
        return out_lines

    lines: list[str] = [f"LiteDive 本地 API Token 用量统计（数据源: {path}，共 {records} 条记录）", ""]
    if today in by_day:
        lines.extend(_fmt_group(f"今日 ({today})", by_day[today]))
        lines.append("")

    recent_days = sorted(d for d in by_day if d >= cutoff and d != today)
    for d in reversed(recent_days):
        lines.extend(_fmt_group(f"日期 {d}", by_day[d]))
        lines.append("")

    lines.extend(_fmt_group("历史累计", all_time))
    return "\n".join(lines)
