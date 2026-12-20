"""FastDive configuration and Bailian Qwen Realtime credentials.

100% compatible with Hawking/galfdesk/qwen_config.py:
- Reads DASHSCOPE_API_KEY and DASHSCOPE_WORKSPACE_ID from env or .env
- Optionally falls back to Hawking's Windows DPAPI store (.local/qwen-realtime.dpapi)
- Builds wss://<workspace>.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

MODEL = "qwen3.8-omni-flash-realtime"
DOMAIN = ".cn-beijing.maas.aliyuncs.com"
PATH = "/api-ws/v1/realtime"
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


def _load_dpapi_store(store: Path) -> dict[str, str]:
    if sys.platform != "win32" or not store.is_file():
        return {}
    try:
        import win32crypt

        raw = store.read_bytes()
        _, data = win32crypt.CryptUnprotectData(raw, None, None, None, 0)
        parsed = json.loads(data.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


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
    auto_zoom_on_miss: bool = True  # Automatically send 3x local zoom when a click causes no visible change
    active_window_zoom: bool = True  # Automatically crop & upscale small active windows/dialogs to 1024px
    # Confirm-Before-Commit gate for irreversible actions (auto-cancels on timeout)
    confirm_enabled: bool = True
    confirm_timeout_s: float = 15.0
    # Session handoff safely before Bailian's ~240s / ~50-frame sliding window limit
    handoff_after_seconds: float = 200.0
    handoff_after_images: int = 36
    # Audio / VAD (higher threshold + 480ms silence avoids mid-sentence splits while staying snappy)
    vad_type: str = "server_vad"  # server_vad or semantic_vad
    vad_threshold: float = 0.72
    vad_silence_ms: int = 480
    asr_model: str = "qwen3-asr-flash-realtime"
    # Optional Bailian video compact mode: "" (omit / server default), "none", or "normal"
    video_compact: str = ""
    dry_run: bool = False
    speak_replies: bool = False
    tts_voice: str = ""  # Optional Bailian realtime voice name (empty = server default, e.g. Tina)

    @property
    def endpoint(self) -> str:
        return build_endpoint(self.workspace_id, self.model, self.realtime_url)

    def validate(self) -> None:
        key = self.api_key.strip()
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            raise ValueError("请配置有效的 DASHSCOPE_API_KEY。")
        _ = self.endpoint

    @classmethod
    def load(cls, root: Path | None = None, **overrides) -> "Config":
        base = root or Path(__file__).resolve().parent.parent
        dotenv = _load_dotenv((base / ".env", base.parent / "Hawking" / ".env"))
        dpapi = _load_dpapi_store(base / ".local" / "qwen-realtime.dpapi")
        if not dpapi:
            dpapi = _load_dpapi_store(base.parent / "Hawking" / ".local" / "qwen-realtime.dpapi")

        def get(name: str, dpapi_key: str = "", default: str = "") -> str:
            return (
                os.environ.get(name)
                or dotenv.get(name)
                or (dpapi.get(dpapi_key) if dpapi_key else "")
                or default
            ).strip()

        kwargs = dict(
            api_key=get("DASHSCOPE_API_KEY", "key"),
            workspace_id=get("DASHSCOPE_WORKSPACE_ID", "workspace"),
            realtime_url=get("DASHSCOPE_REALTIME_URL"),
            model=get("DASHSCOPE_REALTIME_MODEL", default=MODEL),
            video_compact=get("FASTDIVE_VIDEO_COMPACT"),
            vad_type=get("FASTDIVE_VAD_TYPE", default="server_vad"),
            tts_voice=get("FASTDIVE_VOICE"),
        )
        kwargs.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**kwargs)
