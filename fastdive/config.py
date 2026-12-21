"""FastDive configuration and Bailian Qwen Realtime credentials.

- Reads DASHSCOPE_API_KEY and DASHSCOPE_WORKSPACE_ID from environment variables or .env
- Builds wss://<workspace>.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

MODEL = "qwen3.8-omni-flash-realtime"
LLM_MODEL = "deepseek-v4.1-flash-1214"
DOMAIN = ".cn-beijing.maas.aliyuncs.com"
PATH = "/api-ws/v1/realtime"
COMPAT_PATH = "/compatible-mode/v1/chat/completions"
DEFAULT_MAX_EDGE = 1024
DEFAULT_MAX_JPEG_BYTES = 100_000


def _load_dotenv(paths: tuple[Path, ...]) -> dict[str, str]:
    values: dict[str, str] = {}
    for path in paths:
        if not path.is_file():
            continue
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


def normalize_workspace_id(value: str) -> str:
    value = (value or "").strip().lower()
    if value.startswith("wss://"):
        parsed = urlsplit(value)
        if (
            not parsed.netloc.endswith(DOMAIN)
            or parsed.path.rstrip("/") != PATH
            or parsed.fragment
            or parsed.query not in ("", "model=" + MODEL)
        ):
            raise ValueError("请使用百炼北京业务空间的实时 WebSocket 地址。")
        value = parsed.netloc[: -len(DOMAIN)]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,60}[a-z0-9]", value):
        raise ValueError("缺少有效的百炼业务空间标识 (DASHSCOPE_WORKSPACE_ID)。")
    return value


def build_endpoint(workspace: str, model: str = MODEL, explicit_url: str = "") -> str:
    explicit_url = (explicit_url or "").strip()
    if explicit_url:
        parsed = urlsplit(explicit_url)
        if parsed.scheme != "wss" or not parsed.netloc:
            raise ValueError("DASHSCOPE_REALTIME_URL 必须是合法的 wss:// 地址。")
        return explicit_url
    ws_id = normalize_workspace_id(workspace)
    return f"wss://{ws_id}{DOMAIN}{PATH}?model={model}"


@dataclass(frozen=True)
class Config:
    api_key: str
    workspace_id: str = ""
    realtime_url: str = ""
    model: str = MODEL
    # Execution & speed tuning
    max_edge: int = DEFAULT_MAX_EDGE
    max_jpeg_bytes: int = DEFAULT_MAX_JPEG_BYTES
    max_steps: int = 24
    max_batch_actions: int = 14
    settle_ms: int = 90
    settle_timeout_ms: int = 750
    max_moving_ms: int = 320
    change_threshold: float = 0.15  # % of 96x60 thumb pixels changing by >12
    show_grid: bool = True
    auto_zoom_on_miss: bool = True  # Automatically send 3x local zoom when a click misses or causes only micro-change
    auto_zoom_micro_pct: float = 1.2  # Max % thumb diff for micro-change auto-zoom (e.g. Excel cell focus shift)
    active_window_zoom: bool = True  # Automatically crop & upscale small active windows/dialogs to 1024px
    # Confirm-Before-Commit gate for irreversible actions (auto-cancels on timeout)
    confirm_enabled: bool = True
    confirm_timeout_s: float = 15.0
    # Session handoff proactively keeps KV context compact (0ms pre-warmed cutover saves ~40% tokens)
    handoff_after_seconds: float = 180.0
    handoff_after_images: int = 18
    # Idle auto-sleep disconnects cloud WebSocket after inactivity (0 = disabled)
    idle_sleep_seconds: float = 300.0
    # Audio / VAD (higher threshold + 480ms silence avoids mid-sentence splits while staying snappy)
    vad_type: str = "server_vad"  # server_vad or semantic_vad
    vad_threshold: float = 0.72
    vad_silence_ms: int = 480
    # Optional sidecar cloud ASR transcript (OFF by default to avoid extra model cost & dual-model drift)
    transcript_enabled: bool = False
    asr_model: str = "qwen3-asr-flash-realtime"
    # Multi-monitor & anti-bystander / anti-noise guards
    auto_follow_monitor: bool = True
    ptt_enabled: bool = False  # Push-to-Talk: hold Right Option (macOS) / Right Alt (Win) or Ctrl+Shift+Space
    noise_gate_enabled: bool = True  # Local 100Hz high-pass + gentle adaptive noise floor gate
    noise_gate_profile: str = "standard"  # "off" | "quiet" | "standard" | "office"
    noise_gate_rms: float = 140.0
    # Human-in-the-loop safety guards
    mouse_takeover_enabled: bool = True  # Auto-yield control when user intentionally grabs the mouse
    mouse_takeover_px: int = 90  # Euclidean cursor drift threshold (logical px) for takeover detection
    privacy_shield_enabled: bool = True  # Auto-pause screen capture on password managers / banking / private windows
    privacy_keywords: tuple[str, ...] = ()  # Optional extra comma-separated sensitive window keywords
    # Optional Bailian video compact mode: "" (omit / server default), "none", or "normal"
    video_compact: str = ""
    dry_run: bool = False
    speak_replies: bool = False
    tts_backend: str = "local"  # "local" (OS native TTS, default, 0 cost) or "cloud" (Bailian Realtime TTS)
    tts_voice: str = ""  # Optional voice name (macOS/Win voice for local, or Bailian voice for cloud)
    # Slow-brain streaming LLM co-processor (long-form writing, code generation, vision-grounded drafting)
    llm_enabled: bool = True
    llm_model: str = LLM_MODEL
    llm_api_key: str = ""  # Optional override; defaults to api_key (same Bailian workspace)
    llm_base_url: str = ""  # Optional OpenAI-compatible base URL; defaults to Bailian workspace compatible-mode
    llm_max_tokens: int = 4096

    @property
    def endpoint(self) -> str:
        return build_endpoint(self.workspace_id, self.model, self.realtime_url)

    @property
    def effective_llm_api_key(self) -> str:
        return (self.llm_api_key or self.api_key).strip()

    @property
    def llm_endpoint(self) -> str:
        base = (self.llm_base_url or "").strip().rstrip("/")
        if base:
            if base.endswith("/chat/completions"):
                return base
            return f"{base}/chat/completions"
        if self.workspace_id:
            ws_id = normalize_workspace_id(self.workspace_id)
            return f"https://{ws_id}{DOMAIN}{COMPAT_PATH}"
        if self.realtime_url:
            parsed = urlsplit(self.realtime_url)
            if parsed.netloc:
                return f"https://{parsed.netloc}{COMPAT_PATH}"
        return ""

    def validate(self) -> None:
        key = self.api_key.strip()
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            raise ValueError("请配置有效的 DASHSCOPE_API_KEY。")
        _ = self.endpoint

    @classmethod
    def load(cls, root: Path | None = None, **overrides) -> "Config":
        base = root or Path(__file__).resolve().parent.parent
        dotenv = _load_dotenv((base / ".env",))

        def get(name: str, default: str = "") -> str:
            return (os.environ.get(name) or dotenv.get(name) or default).strip()

        from .prefs import load_prefs

        prefs = load_prefs()
        raw_priv_kw = get("FASTDIVE_PRIVACY_KEYWORDS")
        env_kws = [k.strip() for k in re.split(r"[,，;；]+", raw_priv_kw) if k.strip()]
        pref_kws = [
            str(k).strip()
            for k in (prefs.get("privacy_keywords") if isinstance(prefs.get("privacy_keywords"), list) else [])
            if str(k).strip()
        ]
        seen_kw: set[str] = set()
        merged_kws: list[str] = []
        for k in (*env_kws, *pref_kws):
            kl = k.lower()
            if kl not in seen_kw:
                seen_kw.add(kl)
                merged_kws.append(k)
        priv_keywords = tuple(merged_kws)

        raw_ng_prof = get("FASTDIVE_NOISE_PROFILE") or str(prefs.get("noise_profile") or "")
        ng_enabled = get("FASTDIVE_NOISE_GATE", default="1").lower() not in ("0", "false", "no", "off")
        if raw_ng_prof.lower() in ("off", "quiet", "standard", "office"):
            ng_profile = raw_ng_prof.lower()
            ng_enabled = ng_profile != "off"
        else:
            ng_profile = "standard" if ng_enabled else "off"

        raw_takeover_px = get("FASTDIVE_MOUSE_TAKEOVER_PX")
        takeover_px = int(raw_takeover_px) if raw_takeover_px.isdigit() and int(raw_takeover_px) >= 20 else 90
        raw_idle_sleep = get("FASTDIVE_IDLE_SLEEP_SECONDS")
        try:
            idle_sleep_s = max(0.0, float(raw_idle_sleep)) if raw_idle_sleep else 300.0
        except ValueError:
            idle_sleep_s = 300.0

        kwargs = dict(
            api_key=get("DASHSCOPE_API_KEY"),
            workspace_id=get("DASHSCOPE_WORKSPACE_ID"),
            realtime_url=get("DASHSCOPE_REALTIME_URL"),
            model=get("DASHSCOPE_REALTIME_MODEL", default=MODEL),
            video_compact=get("FASTDIVE_VIDEO_COMPACT"),
            vad_type=get("FASTDIVE_VAD_TYPE", default="server_vad"),
            tts_backend=(
                "cloud" if get("FASTDIVE_TTS", default="local").lower() == "cloud" else "local"
            ),
            tts_voice=get("FASTDIVE_VOICE"),
            transcript_enabled=get("FASTDIVE_TRANSCRIPT", default="0").lower() in ("1", "true", "yes", "on"),
            ptt_enabled=get("FASTDIVE_PTT", default="0").lower() in ("1", "true", "yes", "on"),
            noise_gate_enabled=ng_enabled,
            noise_gate_profile=ng_profile,
            mouse_takeover_enabled=get("FASTDIVE_MOUSE_TAKEOVER", default="1").lower() not in ("0", "false", "no", "off"),
            mouse_takeover_px=takeover_px,
            privacy_shield_enabled=get("FASTDIVE_PRIVACY_SHIELD", default="1").lower() not in ("0", "false", "no", "off"),
            privacy_keywords=priv_keywords,
            idle_sleep_seconds=idle_sleep_s,
            llm_enabled=get("FASTDIVE_LLM_ENABLED", default="1").lower() not in ("0", "false", "no", "off"),
            llm_model=get("FASTDIVE_LLM_MODEL", default=LLM_MODEL),
            llm_api_key=get("FASTDIVE_LLM_API_KEY") or get("DEEPSEEK_API_KEY"),
            llm_base_url=get("FASTDIVE_LLM_BASE_URL") or get("DEEPSEEK_BASE_URL"),
        )
        kwargs.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**kwargs)
