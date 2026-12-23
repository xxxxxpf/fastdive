"""LiteDive configuration for generic OpenAI-compatible Realtime & independent LLM APIs.

- Realtime WebSocket API (generic):
  - LITEDIVE_REALTIME_URL (wss:// or ws:// endpoint)
  - LITEDIVE_REALTIME_API_KEY (Bearer token; optional for local ws://)
  - LITEDIVE_REALTIME_MODEL (appended as ?model=... when not already present in URL)
  - LITEDIVE_REALTIME_HEADERS (optional JSON dict of extra handshake headers)
  - LITEDIVE_REALTIME_IMAGE_MODE ("buffer" or "item")
- Independent LLM Co-Processor API (generic OpenAI-compatible Chat Completions):
  - LITEDIVE_LLM_BASE_URL, LITEDIVE_LLM_API_KEY, LITEDIVE_LLM_MODEL, ...
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .llm import LLMConfig

DEFAULT_MAX_EDGE = 1024
DEFAULT_MAX_JPEG_BYTES = 100_000

VAD_THRESHOLD_BY_PROFILE: dict[str, float] = {
    "off": 0.72,
    "quiet": 0.70,
    "standard": 0.80,
    "office": 0.88,
}


def vad_threshold_for_profile(profile: str) -> float:
    return VAD_THRESHOLD_BY_PROFILE.get((profile or "standard").strip().lower(), 0.80)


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


def _parse_headers_json(raw: str) -> tuple[tuple[str, str], ...]:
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


def build_endpoint(realtime_url: str, model: str = "") -> str:
    """Validate and build a generic Realtime WebSocket endpoint (wss:// or ws://)."""
    url = (realtime_url or "").strip()
    if not url:
        raise ValueError("缺少有效的 Realtime WebSocket 地址 (LITEDIVE_REALTIME_URL)。")
    parsed = urlsplit(url)
    if parsed.scheme not in ("wss", "ws") or not parsed.netloc or parsed.fragment:
        raise ValueError("LITEDIVE_REALTIME_URL 必须是合法的 wss:// 或 ws:// 地址。")
    model_clean = (model or "").strip()
    if model_clean:
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        if not any(k == "model" and v for k, v in pairs):
            pairs.append(("model", model_clean))
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(pairs), ""))
    return url


def build_local_ws_url(local_url: str) -> str:
    """Normalize http(s)/ws(s) local gateway URL into ws(s)://host:port/ws."""
    raw = (local_url or "http://127.0.0.1:8080").strip().rstrip("/")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme == "http":
        ws_scheme = "ws"
    elif scheme == "https":
        ws_scheme = "wss"
    elif scheme in ("ws", "wss"):
        ws_scheme = scheme
    else:
        raise ValueError("LITEDIVE_LOCAL_URL 必须是合法的 http(s):// 或 ws(s):// 地址。")
    if not parsed.netloc:
        raise ValueError("LITEDIVE_LOCAL_URL 缺少主机地址。")
    path = parsed.path if parsed.path.endswith("/ws") else (parsed.path.rstrip("/") + "/ws")
    return urlunsplit((ws_scheme, parsed.netloc, path, parsed.query, ""))


def build_local_http_base(local_url: str) -> str:
    """Normalize local gateway URL into http(s)://host:port for slow-brain /v1/chat/completions."""
    raw = (local_url or "http://127.0.0.1:8080").strip().rstrip("/")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    http_scheme = "https" if scheme in ("https", "wss") else "http"
    path = parsed.path.rstrip("/")
    if path.endswith("/ws"):
        path = path[:-3]
    return urlunsplit((http_scheme, parsed.netloc, path, "", "")).rstrip("/")


@dataclass(frozen=True)
class Config:
    backend: str = "local"  # Local SGLang Qwen4 + Qwen3-ASR Gateway
    local_url: str = "http://127.0.0.1:6006"
    local_api_key: str = ""
    local_asr_model: str = "1.7b"
    local_vad_soft_pause_ms: int = 130
    local_vad_hard_end_ms: int = 250
    local_vad_onnx_path: str = ""
    delta_vision_enabled: bool = True
    api_key: str = ""
    realtime_url: str = ""
    model: str = ""
    realtime_headers: tuple[tuple[str, str], ...] = ()
    realtime_image_mode: str = "buffer"
    # Execution & speed tuning
    max_edge: int = DEFAULT_MAX_EDGE
    max_jpeg_bytes: int = DEFAULT_MAX_JPEG_BYTES
    max_steps: int = 24
    max_batch_actions: int = 14
    settle_ms: int = 45
    settle_timeout_ms: int = 750
    max_moving_ms: int = 320
    change_threshold: float = 0.15  # % of 96x60 thumb pixels changing by >12
    show_grid: bool = False
    auto_zoom_on_miss: bool = True  # Automatically send 3x local zoom when a click misses or causes only micro-change
    auto_zoom_micro_pct: float = 1.2  # Max % thumb diff for micro-change auto-zoom (e.g. Excel cell focus shift)
    active_window_zoom: bool = True  # Automatically crop & upscale small active windows/dialogs to 1024px
    # Confirm-Before-Commit gate for irreversible actions (auto-cancels on timeout)
    confirm_enabled: bool = True
    confirm_timeout_s: float = 15.0
    # Session handoff proactively keeps KV context compact (0ms pre-warmed cutover after task ends & idle)
    handoff_after_seconds: float = 180.0
    handoff_after_images: int = 24
    handoff_idle_seconds: float = 5.0
    # Idle auto-sleep disconnects Realtime WebSocket after inactivity (0 = disabled)
    idle_sleep_seconds: float = 300.0
    # Audio / VAD (semantic_vad + near_field server noise reduction + snappy 340ms endpointing)
    vad_type: str = "semantic_vad"  # semantic_vad (default) or server_vad
    vad_threshold: float = 0.80
    vad_silence_ms: int = 340
    audio_noise_reduction: str = "near_field"  # "near_field" (default), "far_field", or "none"
    # Optional sidecar cloud ASR transcript (OFF by default; specify LITEDIVE_ASR_MODEL when needed)
    transcript_enabled: bool = False
    asr_model: str = ""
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
    # Optional video compact mode for compatible servers: "" (omit), "none", or "normal"
    video_compact: str = ""
    dry_run: bool = False
    speak_replies: bool = False
    tts_backend: str = "local"  # "local" (OS native TTS, default, 0 cost) or "cloud" (Realtime TTS)
    tts_voice: str = ""  # Optional voice name (macOS/Win voice for local, or Realtime voice for cloud)
    # Independent slow-brain streaming LLM co-processor configuration
    llm: LLMConfig = field(default_factory=LLMConfig)

    @property
    def is_local(self) -> bool:
        return (self.backend or "realtime").strip().lower() == "local"

    @property
    def local_ws_url(self) -> str:
        return build_local_ws_url(self.local_url)

    @property
    def local_http_base(self) -> str:
        return build_local_http_base(self.local_url)

    @property
    def endpoint(self) -> str:
        if self.is_local:
            return self.local_ws_url
        return build_endpoint(self.realtime_url, self.model)

    @property
    def effective_model_name(self) -> str:
        if (self.model or "").strip():
            return self.model.strip()
        try:
            parsed = urlsplit(self.realtime_url)
            for k, v in parse_qsl(parsed.query):
                if k == "model" and v.strip():
                    return v.strip()
        except Exception:
            pass
        return "realtime"

    @property
    def realtime_ws_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        key = (self.api_key or "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        for hk, hv in self.realtime_headers:
            headers[hk] = hv
        return headers

    @property
    def llm_config(self) -> LLMConfig:
        return self.llm

    @property
    def llm_enabled(self) -> bool:
        return self.llm.enabled

    @property
    def llm_model(self) -> str:
        return self.llm.model

    @property
    def llm_api_key(self) -> str:
        return self.llm.api_key

    @property
    def llm_base_url(self) -> str:
        return self.llm.base_url

    @property
    def llm_endpoint(self) -> str:
        return self.llm.endpoint

    @property
    def llm_max_tokens(self) -> int:
        return self.llm.max_tokens

    def validate(self) -> None:
        if self.is_local:
            _ = self.local_ws_url
            return
        ep = self.endpoint
        key = (self.api_key or "").strip()
        if ep.startswith("wss://"):
            if not key or not key.isascii() or not key.isprintable() or " " in key:
                raise ValueError("请配置有效的 LITEDIVE_REALTIME_API_KEY。")

    @classmethod
    def load(cls, root: Path | None = None, **overrides: Any) -> "Config":
        from .prefs import is_frozen, load_prefs, user_data_dir

        base = root or Path(__file__).resolve().parent.parent
        u_env = user_data_dir() / ".env"
        b_env = base / ".env"
        # Frozen apps check writable user data dir first so GUI-saved credentials override bundled defaults;
        # source/CLI runs check project .env first and fall back to user data dir.
        env_paths = (u_env, b_env) if is_frozen() else (b_env, u_env)
        dotenv = _load_dotenv(env_paths)

        def get(name: str, default: str = "") -> str:
            return (os.environ.get(name) or dotenv.get(name) or default).strip()

        prefs = load_prefs()
        raw_priv_kw = get("LITEDIVE_PRIVACY_KEYWORDS")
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

        raw_ng_prof = get("LITEDIVE_NOISE_PROFILE") or str(prefs.get("noise_profile") or "")
        ng_enabled = get("LITEDIVE_NOISE_GATE", default="1").lower() not in ("0", "false", "no", "off")
        if raw_ng_prof.lower() in ("off", "quiet", "standard", "office"):
            ng_profile = raw_ng_prof.lower()
            ng_enabled = ng_profile != "off"
        else:
            ng_profile = "standard" if ng_enabled else "off"

        raw_takeover_px = get("LITEDIVE_MOUSE_TAKEOVER_PX")
        takeover_px = int(raw_takeover_px) if raw_takeover_px.isdigit() and int(raw_takeover_px) >= 20 else 90
        raw_idle_sleep = get("LITEDIVE_IDLE_SLEEP_SECONDS")
        try:
            idle_sleep_s = max(0.0, float(raw_idle_sleep)) if raw_idle_sleep else 300.0
        except ValueError:
            idle_sleep_s = 300.0

        raw_vad_thr = get("LITEDIVE_VAD_THRESHOLD")
        try:
            vad_thr = max(0.0, min(1.0, float(raw_vad_thr))) if raw_vad_thr else vad_threshold_for_profile(ng_profile)
        except ValueError:
            vad_thr = vad_threshold_for_profile(ng_profile)
        raw_nr = get("LITEDIVE_AUDIO_NOISE_REDUCTION", default="near_field").lower()
        audio_nr = raw_nr if raw_nr in ("near_field", "far_field") else "none"

        def _bool_setting(env_name: str, pref_key: str, default: bool) -> bool:
            raw = get(env_name)
            if raw:
                return raw.lower() not in ("0", "false", "no", "off")
            pv = prefs.get(pref_key)
            if isinstance(pv, bool):
                return pv
            return default

        raw_tts = (get("LITEDIVE_TTS") or str(prefs.get("tts") or "local")).strip().lower()
        tts_backend = "off" if raw_tts == "off" else "local"

        raw_img_mode = get("LITEDIVE_REALTIME_IMAGE_MODE", default="buffer").lower()
        image_mode = raw_img_mode if raw_img_mode in ("buffer", "item") else "buffer"

        # Independent LLM overrides support (convenient for CLI / tests)
        llm_override_map = {
            "llm_enabled": "enabled",
            "llm_base_url": "base_url",
            "llm_api_key": "api_key",
            "llm_model": "model",
            "llm_max_tokens": "max_tokens",
            "llm_thinking_param": "thinking_param",
        }
        llm_overrides: dict[str, Any] = {}
        cfg_overrides: dict[str, Any] = {}
        for k, v in overrides.items():
            if v is None:
                continue
            if k in llm_override_map:
                llm_overrides[llm_override_map[k]] = v
            else:
                cfg_overrides[k] = v

        raw_backend = (str(overrides.get("backend") or "") or get("LITEDIVE_BACKEND", default="local")).strip().lower()
        backend = "realtime" if raw_backend == "realtime" else "local"
        local_url = (str(overrides.get("local_url") or "") or get("LITEDIVE_LOCAL_URL", default="http://127.0.0.1:6006")).strip()
        local_api_key = (
            str(overrides.get("local_api_key") or "")
            or get("LITEDIVE_API_KEY")
            or get("LITEDIVE_LOCAL_API_KEY")
        ).strip()

        llm_cfg = cfg_overrides.pop("llm", None)
        if llm_cfg is None:
            llm_cfg = LLMConfig.load(root=base, **llm_overrides)
            # In local backend mode, automatically wire slow-brain LLM to the same :6006 gateway
            # if the user did not explicitly configure a separate cloud LLM endpoint.
            if backend == "local" and llm_cfg.enabled and not llm_cfg.base_url:
                http_base = build_local_http_base(local_url)
                llm_cfg = LLMConfig(
                    enabled=True,
                    base_url=f"{http_base}/v1",
                    api_key=local_api_key or "local-gateway",
                    model=get("LITEDIVE_LLM_MODEL", default="qwen4-35b-a3b"),
                    max_tokens=llm_cfg.max_tokens,
                    timeout_s=llm_cfg.timeout_s,
                    extra_headers=llm_cfg.extra_headers,
                    thinking_param="enable_thinking",
                )

        raw_soft_ms = get("LITEDIVE_LOCAL_VAD_SOFT_MS")
        soft_pause_ms = int(raw_soft_ms) if raw_soft_ms.isdigit() and int(raw_soft_ms) >= 60 else 130
        raw_hard_ms = get("LITEDIVE_LOCAL_VAD_HARD_MS")
        hard_end_ms = int(raw_hard_ms) if raw_hard_ms.isdigit() and int(raw_hard_ms) >= soft_pause_ms + 40 else 250

        kwargs: dict[str, Any] = dict(
            backend=backend,
            local_url=local_url,
            local_api_key=local_api_key,
            local_asr_model=get("LITEDIVE_LOCAL_ASR_MODEL", default="1.7b"),
            local_vad_soft_pause_ms=soft_pause_ms,
            local_vad_hard_end_ms=hard_end_ms,
            local_vad_onnx_path=get("LITEDIVE_VAD_ONNX_PATH"),
            delta_vision_enabled=get("LITEDIVE_DELTA_VISION", default="1").lower() not in ("0", "false", "no", "off"),
            # M1 validated: Qwen4 achieves 100% grounding (2.8px median) WITHOUT yellow grid overlay
            show_grid=(False if backend == "local" else True),
            settle_ms=(45 if backend == "local" else 90),
            api_key=get("LITEDIVE_REALTIME_API_KEY"),
            realtime_url=get("LITEDIVE_REALTIME_URL"),
            model=get("LITEDIVE_REALTIME_MODEL"),
            realtime_headers=_parse_headers_json(get("LITEDIVE_REALTIME_HEADERS")),
            realtime_image_mode=image_mode,
            video_compact=get("LITEDIVE_VIDEO_COMPACT"),
            vad_type=get("LITEDIVE_VAD_TYPE", default="semantic_vad"),
            vad_threshold=vad_thr,
            audio_noise_reduction=audio_nr,
            tts_backend=tts_backend,
            tts_voice=get("LITEDIVE_VOICE"),
            transcript_enabled=get("LITEDIVE_TRANSCRIPT", default="0").lower() in ("1", "true", "yes", "on"),
            asr_model=get("LITEDIVE_ASR_MODEL"),
            ptt_enabled=_bool_setting("LITEDIVE_PTT", "ptt", False),
            noise_gate_enabled=ng_enabled,
            noise_gate_profile=ng_profile,
            mouse_takeover_enabled=_bool_setting("LITEDIVE_MOUSE_TAKEOVER", "mouse_takeover", True),
            mouse_takeover_px=takeover_px,
            privacy_shield_enabled=_bool_setting("LITEDIVE_PRIVACY_SHIELD", "privacy_shield", True),
            privacy_keywords=priv_keywords,
            confirm_enabled=_bool_setting("LITEDIVE_CONFIRM", "confirm_enabled", True),
            idle_sleep_seconds=idle_sleep_s,
            llm=llm_cfg,
        )
        kwargs.update(cfg_overrides)
        if (
            overrides.get("noise_gate_profile") is not None
            and overrides.get("vad_threshold") is None
            and not raw_vad_thr
        ):
            kwargs["vad_threshold"] = vad_threshold_for_profile(str(kwargs["noise_gate_profile"]))
        return cls(**kwargs)
