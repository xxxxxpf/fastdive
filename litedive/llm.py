"""Zero-dependency standalone OpenAI-compatible async streaming LLM co-processor.

Designed as LiteDive's independent "Slow-Brain" content generator paired with any Realtime "Fast-Eye":
- Completely decoupled from the Realtime endpoint and credentials (`LLMConfig` / `LITEDIVE_LLM_*`).
- Works with any OpenAI-compatible Chat Completions SSE endpoint (cloud APIs, OpenRouter, local vLLM/SGLang/Ollama).
- Starts streaming immediately in a background thread when the main engine emits `llm [mode] "prompt"`.
- Optionally attaches the latest 1024px screenshot so multimodal LLMs can read emails, docs, or code errors directly.
- Supports instant cancellation on voice barge-in, HUD stop/pause, or user takeover.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit

from .usage import UsageTracker

_SYSTEM_PROMPTS: dict[str, str] = {
    "text": (
        "你是 LiteDive 的专业中文/英文写作助手，负责直接生成可立刻粘贴到文档、邮件、聊天框或笔记里的最终正文。\n"
        "严格要求：\n"
        "1. 直接输出正文内容，严禁任何开场寒暄（如“好的”“以下是为您准备的”）或结尾客套话（如“希望对您有帮助”）。\n"
        "2. 除非用户明确要求 Markdown，否则使用干净的纯文本分段排版（不要使用 **加粗**、### 标题符号或多余代码围栏）。\n"
        "3. 如果附带了用户当前屏幕截图，请结合屏幕里的邮件、文档、页面或上下文准确起草内容。"
    ),
    "screen": (
        "你是 LiteDive 的看屏写作与分析助手，负责根据用户当前屏幕截图直接产出可立刻粘贴的最终正文（如邮件回复、页面总结、文档改写或报错修复建议）。\n"
        "严格要求：\n"
        "1. 紧扣截图中的真实内容起草，不编造截图中不存在的事实。\n"
        "2. 直接输出正文内容，严禁任何开场寒暄或结尾客套话。\n"
        "3. 除非明确要求 Markdown，否则使用干净的纯文本分段排版。"
    ),
    "think": (
        "你是 LiteDive 的深度分析与长文写作助手，负责产出结构严谨、观点扎实、可直接粘贴使用的最终正文。\n"
        "严格要求：\n"
        "1. 直接输出正文，严禁开场寒暄或结尾客套。\n"
        "2. 除非明确要求 Markdown，否则使用清晰自然的纯文本分段与序号排版。\n"
        "3. 若附带屏幕截图，请基于截图中的真实内容进行分析或起草，不要编造未出现的事实。"
    ),
    "code": (
        "你是 LiteDive 的专业代码生成助手，负责产出可直接粘贴到 IDE 或直接保存运行的完整代码。\n"
        "严格要求：\n"
        "1. 只输出完整、规范、可直接运行的代码，不要在代码前后添加解释性废话。\n"
        "2. 保持规范缩进与必要简短注释。\n"
        "3. 若附带屏幕截图（如报错信息或现有代码），请结合截图精准编写或修复。\n"
        "4. 若用户要求“简单/基础/示例”实现，请保持精炼完整（约 60~160 行可运行代码），思考简明扼要、勿过度堆砌冗余菜单或长篇样板。"
    ),
}

_SCREEN_CUE_RE = re.compile(
    r"(屏幕|当前|这封|这篇|这份|这个|这段|这张|报错|错误|网页|页面|邮件|文档|表格|截图|右边|左边|上面|图里|界面|screen|current|this\s+email|this\s+page|error)",
    re.I,
)


def _load_dotenv_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in values:
            values[k] = v
    return values


def _parse_extra_headers(raw: str) -> tuple[tuple[str, str], ...]:
    raw = (raw or "").strip()
    if not raw:
        return ()
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if not isinstance(obj, dict):
        return ()
    out: list[tuple[str, str]] = []
    for k, v in obj.items():
        ks = str(k).strip()
        vs = str(v).strip()
        if ks and vs:
            out.append((ks, vs))
    return tuple(out)


def normalize_llm_endpoint(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL into a full /chat/completions endpoint."""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("LITEDIVE_LLM_BASE_URL 必须是合法的 http:// 或 https:// 地址。")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


@dataclass(frozen=True)
class LLMConfig:
    """Standalone configuration for any OpenAI-compatible streaming Chat Completions LLM."""

    enabled: bool = True
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    max_tokens: int = 4096
    timeout_s: float = 45.0
    extra_headers: tuple[tuple[str, str], ...] = ()
    thinking_param: str = "none"  # "none" | "enable_thinking" | "reasoning_effort"

    @property
    def endpoint(self) -> str:
        if not (self.base_url or "").strip():
            return ""
        return normalize_llm_endpoint(self.base_url)

    @property
    def is_configured(self) -> bool:
        if not self.enabled or not (self.model or "").strip() or not (self.base_url or "").strip():
            return False
        try:
            ep = self.endpoint
        except ValueError:
            return False
        if ep.startswith("https://") and not (self.api_key or "").strip():
            return False
        return True

    def validate(self) -> None:
        ep = self.endpoint
        if not ep:
            raise ValueError("请配置有效的 LITEDIVE_LLM_BASE_URL。")
        if not (self.model or "").strip():
            raise ValueError("请配置有效的 LITEDIVE_LLM_MODEL。")
        key = (self.api_key or "").strip()
        if ep.startswith("https://"):
            if not key or not key.isascii() or not key.isprintable() or " " in key:
                raise ValueError("请配置有效的 LITEDIVE_LLM_API_KEY。")

    @classmethod
    def load(cls, root: Path | None = None, **overrides: Any) -> "LLMConfig":
        base = root or Path(__file__).resolve().parent.parent
        dotenv = _load_dotenv_file(base / ".env")

        def get(name: str, default: str = "") -> str:
            return (os.environ.get(name) or dotenv.get(name) or default).strip()

        raw_max = get("LITEDIVE_LLM_MAX_TOKENS")
        max_tokens = int(raw_max) if raw_max.isdigit() and int(raw_max) >= 256 else 4096
        raw_timeout = get("LITEDIVE_LLM_TIMEOUT")
        try:
            timeout_s = max(5.0, float(raw_timeout)) if raw_timeout else 45.0
        except ValueError:
            timeout_s = 45.0

        raw_tp = get("LITEDIVE_LLM_THINKING_PARAM", default="none").lower()
        thinking_param = raw_tp if raw_tp in ("none", "enable_thinking", "reasoning_effort") else "none"

        kwargs: dict[str, Any] = dict(
            enabled=get("LITEDIVE_LLM_ENABLED", default="1").lower() not in ("0", "false", "no", "off"),
            base_url=get("LITEDIVE_LLM_BASE_URL"),
            api_key=get("LITEDIVE_LLM_API_KEY"),
            model=get("LITEDIVE_LLM_MODEL"),
            max_tokens=max_tokens,
            timeout_s=timeout_s,
            extra_headers=_parse_extra_headers(get("LITEDIVE_LLM_HEADERS")),
            thinking_param=thinking_param,
        )
        kwargs.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**kwargs)


def needs_screen_context(mode: str, prompt: str) -> bool:
    """Attach the current screenshot only when mode is 'screen' or the prompt references on-screen content."""
    return mode == "screen" or bool(_SCREEN_CUE_RE.search(prompt or ""))


_FENCE_START_RE = re.compile(r"^\s*```[a-zA-Z0-9_+-]*\s*\n")
_FENCE_END_RE = re.compile(r"\n```\s*$")


def strip_code_fences(text: str) -> str:
    """Remove surrounding ```lang ... ``` markdown fences if the whole payload is a single fenced block."""
    s = (text or "").strip("\r\n")
    m = _FENCE_START_RE.match(s)
    if m and _FENCE_END_RE.search(s):
        s = s[m.end() :]
        s = _FENCE_END_RE.sub("", s)
        return s.strip("\r\n") + "\n"
    return text


def pop_paste_chunk(buf: str, *, final: bool = False, min_para_chars: int = 32, max_chars: int = 160) -> tuple[str, str]:
    """Slice a clean natural paragraph/sentence chunk from streaming text buffer for smooth clipboard paste."""
    if not buf:
        return "", ""
    if final:
        return buf, ""

    # 1. Double newline (paragraph boundary) — flush immediately
    idx = buf.find("\n\n")
    if idx != -1:
        cut = idx + 2
        return buf[:cut], buf[cut:]

    # 2. Single newline once we have enough content to avoid choppy 1-word pastes
    idx = buf.rfind("\n")
    if idx != -1 and idx + 1 >= min_para_chars:
        cut = idx + 1
        return buf[:cut], buf[cut:]

    # 3. Long paragraph without newline: flush on sentence punctuation once >= max_chars
    if len(buf) >= max_chars:
        for punct in ("。", "！", "？", "；", ". ", "! ", "? ", "\n", "，", ", "):
            p = buf.rfind(punct, min_para_chars, max_chars + 40)
            if p != -1:
                cut = p + len(punct)
                return buf[:cut], buf[cut:]
        return buf[:max_chars], buf[max_chars:]

    return "", buf


@dataclass
class LLMJob:
    """Thread-safe streaming job state shared between background HTTP reader and async engine."""

    job_id: int
    mode: str  # "text" | "code" | "screen" | "think"
    prompt: str
    model: str
    started_at: float = field(default_factory=time.perf_counter)
    ttft_ms: float = 0.0
    total_ms: float = 0.0
    error: str | None = None
    cancelled: bool = False
    done: bool = False
    usage: dict | None = None
    pasted_chars: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _cond: threading.Condition = field(init=False, repr=False)
    _parts: list[str] = field(default_factory=list, repr=False)
    _read_cursor: int = field(default=0, repr=False)
    _total_chars: int = field(default=0, repr=False)
    _reasoning_chars: int = field(default=0, repr=False)
    _cancel_ev: threading.Event = field(default_factory=threading.Event, repr=False)

    def __post_init__(self) -> None:
        self._cond = threading.Condition(self._lock)

    def append_content(self, text: str) -> None:
        if not text:
            return
        with self._cond:
            if self.ttft_ms == 0.0:
                self.ttft_ms = (time.perf_counter() - self.started_at) * 1000.0
            self._parts.append(text)
            self._total_chars += len(text)
            self._cond.notify_all()

    def append_reasoning(self, text: str) -> None:
        if not text:
            return
        with self._cond:
            self._reasoning_chars += len(text)

    def mark_done(self, *, error: str | None = None, usage: dict | None = None) -> None:
        with self._cond:
            self.error = error
            if usage:
                self.usage = usage
            self.total_ms = (time.perf_counter() - self.started_at) * 1000.0
            self.done = True
            self._cond.notify_all()

    def cancel(self) -> None:
        self._cancel_ev.set()
        with self._cond:
            self.cancelled = True
            self.done = True
            self.total_ms = (time.perf_counter() - self.started_at) * 1000.0
            self._cond.notify_all()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_ev.is_set()

    def total_chars(self) -> int:
        with self._lock:
            return self._total_chars

    def reasoning_chars(self) -> int:
        with self._lock:
            return self._reasoning_chars

    def full_text(self) -> str:
        with self._lock:
            return "".join(self._parts)

    def unread_chars(self) -> int:
        with self._lock:
            return max(0, self._total_chars - self._read_cursor)

    def status_brief(self) -> str:
        with self._lock:
            if self.cancelled:
                return f"[LLM #{self.job_id} 已取消]"
            if self.error:
                return f"[LLM #{self.job_id} 失败: {self.error}]"
            if self.done:
                rem = max(0, self._total_chars - self._read_cursor)
                if rem > 0:
                    return (
                        f"[LLM #{self.job_id}({self.mode}) 已生成完毕: 共 {self._total_chars} 字待落笔"
                        "（光标就位后立刻发 flush 写入）]"
                    )
                return f"[LLM #{self.job_id}({self.mode}) 已全部写入: 共 {self.pasted_chars} 字]"
            if self._total_chars > 0:
                return (
                    f"[LLM #{self.job_id}({self.mode}) 流式生成中: 已就绪 {self._total_chars} 字"
                    "（光标就位后发 flush 可边生成边流式写入）]"
                )
            if self._reasoning_chars > 0:
                return f"[LLM #{self.job_id}({self.mode}) 深度思考中，可先准备目标窗口与光标]"
            return f"[LLM #{self.job_id}({self.mode}) 后台起草中，可先打开软件并聚焦输入框]"

    def read_next_sync(self, timeout_s: float = 0.2) -> tuple[str, bool]:
        """Blocking wait for newly arrived content chunks; returns (new_text, is_done)."""
        with self._cond:
            if self._total_chars <= self._read_cursor and not self.done:
                self._cond.wait(timeout=timeout_s)
            if self._total_chars > self._read_cursor:
                joined = "".join(self._parts)
                chunk = joined[self._read_cursor :]
                self._read_cursor = len(joined)
                return chunk, self.done
            return "", self.done

    async def read_next(self, timeout_s: float = 0.15) -> tuple[str, bool]:
        return await asyncio.to_thread(self.read_next_sync, timeout_s)

    async def wait_complete(
        self,
        *,
        timeout_s: float = 90.0,
        should_abort: Callable[[], bool] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> tuple[str, str | None]:
        """Wait until the job completes or is aborted; returns (full_text, error_or_none)."""
        deadline = time.monotonic() + timeout_s
        last_report = 0.0
        while True:
            if should_abort is not None and should_abort():
                self.cancel()
                return "", "已取消生成"
            with self._lock:
                done = self.done
                cancelled = self.cancelled
                err = self.error
                r_chars = self._reasoning_chars
                c_chars = self._total_chars
                if done:
                    if cancelled:
                        return "", "已取消生成"
                    if err:
                        return "", err
                    return "".join(self._parts), None
            if on_progress is not None:
                now_m = time.monotonic()
                if (now_m - last_report) >= 0.25:
                    last_report = now_m
                    try:
                        on_progress(r_chars, c_chars)
                    except Exception:
                        pass
            if time.monotonic() >= deadline:
                self.cancel()
                return "", "LLM 生成超时"
            await asyncio.sleep(0.05)


class LLMCoProcessor(Protocol):
    @property
    def enabled(self) -> bool: ...
    @property
    def active_job(self) -> LLMJob | None: ...
    def has_running_job(self) -> bool: ...
    def start(self, prompt: str, *, mode: str = "text", image_jpeg: bytes | None = None) -> LLMJob: ...
    def cancel_active(self) -> None: ...


class StreamingLLMClient:
    """Zero-dependency generic OpenAI-compatible SSE streaming LLM client."""

    def __init__(
        self,
        cfg: LLMConfig | Any,
        *,
        on_log: Callable[[str], None] = lambda _: None,
        usage_tracker: UsageTracker | None = None,
    ) -> None:
        self.cfg: LLMConfig = cfg if isinstance(cfg, LLMConfig) else cfg.llm_config
        self.on_log = on_log
        self._usage = usage_tracker
        self._seq = 0
        self._active: LLMJob | None = None

    @property
    def enabled(self) -> bool:
        return self.cfg.is_configured

    @property
    def active_job(self) -> LLMJob | None:
        return self._active

    def has_running_job(self) -> bool:
        job = self._active
        return job is not None and not job.done and not job.cancelled

    def cancel_active(self) -> None:
        job = self._active
        if job is not None and not job.done:
            job.cancel()
            self.on_log(f"[LLM #{job.job_id}] 已中止后台流式生成")

    def start(self, prompt: str, *, mode: str = "text", image_jpeg: bytes | None = None) -> LLMJob:
        mode_norm = mode if mode in ("text", "code", "screen", "think") else "text"
        # Supersede any previous unfinished job so `flush` always binds unambiguously to the latest request.
        if self._active is not None and not self._active.done:
            self._active.cancel()

        self._seq += 1
        job = LLMJob(
            job_id=self._seq,
            mode=mode_norm,
            prompt=prompt,
            model=self.cfg.model,
        )
        self._active = job

        if not self.enabled:
            job.mark_done(error="未启用或未配置独立的 LLM 端点/模型/API Key (LITEDIVE_LLM_*)")
            return job

        t = threading.Thread(
            target=self._run_stream,
            args=(job, image_jpeg),
            name=f"litedive-llm-{job.job_id}",
            daemon=True,
        )
        t.start()
        return job

    def _run_stream(self, job: LLMJob, image_jpeg: bytes | None) -> None:
        endpoint = self.cfg.endpoint
        api_key = (self.cfg.api_key or "").strip()
        sys_prompt = _SYSTEM_PROMPTS.get(job.mode, _SYSTEM_PROMPTS["text"])

        if image_jpeg:
            b64 = base64.b64encode(image_jpeg).decode("ascii")
            user_content: object = [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": job.prompt},
            ]
        else:
            user_content = job.prompt

        # Scheme B: enable thinking for code & think (high accuracy); disable for text/screen (60ms TTFT)
        enable_thinking = job.mode in ("think", "code")
        max_tokens = max(self.cfg.max_tokens, 8192) if job.mode == "code" else (
            max(self.cfg.max_tokens, 16384) if enable_thinking else max(self.cfg.max_tokens, 6144)
        )
        payload: dict[str, object] = {
            "model": job.model,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_content},
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": max_tokens,
        }
        if self.cfg.thinking_param == "enable_thinking":
            payload["enable_thinking"] = enable_thinking
        elif self.cfg.thinking_param == "reasoning_effort":
            payload["reasoning_effort"] = "high" if enable_thinking else "none"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        for hk, hv in self.cfg.extra_headers:
            headers[hk] = hv

        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        usage: dict | None = None
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.timeout_s) as resp:
                for raw in resp:
                    if job.is_cancelled:
                        return
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("usage"):
                        usage = obj["usage"]
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    r = delta.get("reasoning_content")
                    if r:
                        job.append_reasoning(str(r))
                    c = delta.get("content")
                    if c:
                        job.append_content(str(c))
            if not job.is_cancelled:
                if self._usage is not None and usage:
                    self._usage.record("llm", job.model, usage)
                if job.total_chars() == 0 and job._reasoning_chars > 0:
                    err = f"思考耗尽额度未产出正文(reasoning={job._reasoning_chars}字)"
                    job.mark_done(error=err, usage=usage)
                    self.on_log(f"[LLM #{job.job_id}] {err}")
                else:
                    job.mark_done(usage=usage)
                    self.on_log(
                        f"[LLM #{job.job_id}] 生成完成 ({job.mode}) | ttft={job.ttft_ms:.0f}ms "
                        f"total={job.total_ms:.0f}ms chars={job.total_chars()}"
                    )
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            friendly = ""
            try:
                jobj = json.loads(body)
                if isinstance(jobj, dict):
                    eobj = jobj.get("error")
                    if isinstance(eobj, dict) and eobj.get("message"):
                        friendly = str(eobj["message"])
                    elif isinstance(eobj, str):
                        friendly = eobj
            except Exception:
                pass
            err = friendly or f"HTTP {exc.code}: {body or exc.reason}"
            job.mark_done(error=err)
            self.on_log(f"[LLM #{job.job_id}] 请求失败: {err}")
        except Exception as exc:
            if not job.is_cancelled:
                err = str(exc) or exc.__class__.__name__
                job.mark_done(error=err)
                self.on_log(f"[LLM #{job.job_id}] 流式异常: {err}")
