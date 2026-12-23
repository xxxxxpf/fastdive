"""Lightweight local preferences and safe .env updater (dev + frozen .app/.exe aware)."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller / Nuitka packaged desktop app."""
    return bool(getattr(sys, "frozen", False))


def user_data_dir() -> Path:
    """Return standard per-user writable data directory for LiteDive."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "LiteDive"
    if sys.platform == "win32":
        base = os.environ.get("APPDATA", "").strip()
        if base:
            return Path(base) / "LiteDive"
        return Path.home() / "AppData" / "Roaming" / "LiteDive"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return (Path(xdg) if xdg else (Path.home() / ".config")) / "litedive"


def runtime_data_dir() -> Path:
    """Writable directory for prefs.json, usage.jsonl, and quota.json."""
    return user_data_dir() if is_frozen() else (REPO_ROOT / ".local")


def default_env_path() -> Path:
    """Writable .env path (user data dir when frozen, repo root in source/CLI mode)."""
    return (user_data_dir() / ".env") if is_frozen() else (REPO_ROOT / ".env")


def default_log_path() -> Path:
    """Writable last_run.log path."""
    return (user_data_dir() / "last_run.log") if is_frozen() else (REPO_ROOT / "last_run.log")


DEFAULT_PREFS_PATH = runtime_data_dir() / "prefs.json"
DEFAULT_ENV_PATH = default_env_path()

_LOCK = threading.Lock()


def load_prefs(path: Path = DEFAULT_PREFS_PATH) -> dict[str, Any]:
    """Load persisted local preferences safely (returns {} if missing or invalid)."""
    with _LOCK:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def save_prefs(updates: dict[str, Any], path: Path = DEFAULT_PREFS_PATH) -> dict[str, Any]:
    """Merge updates into .local/prefs.json atomically and return the updated dict."""
    with _LOCK:
        cur: dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(loaded, dict):
                    cur = loaded
            except Exception:
                cur = {}
        for k, v in updates.items():
            if v is None:
                cur.pop(k, None)
            else:
                cur[k] = v
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass
        return cur


def save_dotenv_values(updates: dict[str, str], env_path: Path = DEFAULT_ENV_PATH) -> Path:
    """Update or append KEY=VALUE entries in .env while preserving existing comments and keys."""
    clean = {k.strip(): v.strip() for k, v in updates.items() if k.strip() and v.strip()}
    if not clean:
        return env_path
    with _LOCK:
        lines: list[str] = []
        if env_path.is_file():
            lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        remaining = dict(clean)
        out_lines: list[str] = []
        for raw in lines:
            stripped = raw.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in remaining:
                    out_lines.append(f"{key}={remaining.pop(key)}")
                    continue
            out_lines.append(raw)
        for key, val in remaining.items():
            out_lines.append(f"{key}={val}")
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return env_path
