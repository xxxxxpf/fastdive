"""Persistent SQLite store for LiteDive API Key auth, token quotas, and live telemetry.

Zero external dependencies (stdlib sqlite3 WAL mode + secrets + threading.RLock).
Stores:
  - API keys, labels, token limits, cumulative/daily usage, enabled flags, max concurrent sessions
  - Per-request usage & latency events (zero privacy content: no screenshots, no transcripts, no prompts)
  - Auto-bootstrapped admin login token persisted under server/data/.admin_token (0600)
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data"
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "litedive_admin.db"
DEFAULT_ADMIN_TOKEN_PATH = DEFAULT_DATA_DIR / ".admin_token"


def _local_midnight_ts() -> float:
    now = datetime.now()
    mid = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return mid.timestamp()


def load_or_create_admin_token(token_path: Path = DEFAULT_ADMIN_TOKEN_PATH) -> str:
    env_tok = os.environ.get("LITEDIVE_ADMIN_TOKEN", "").strip()
    if env_tok:
        return env_tok
    token_path.parent.mkdir(parents=True, exist_ok=True)
    if token_path.is_file():
        saved = token_path.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    tok = "lda_" + secrets.token_urlsafe(24)
    token_path.write_text(tok + "\n", encoding="utf-8")
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    return tok


class AdminStore:
    """Thread-safe SQLite repository for API keys, quota enforcement, and dashboard analytics."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.started_at = time.time()
        self._gpu_cache: dict[str, Any] = {}
        self._gpu_cache_ts: float = 0.0
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                id TEXT PRIMARY KEY,
                api_key TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                note TEXT DEFAULT '',
                token_limit INTEGER NOT NULL DEFAULT 1000000,
                used_tokens INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                total_requests INTEGER NOT NULL DEFAULT 0,
                max_sessions INTEGER NOT NULL DEFAULT 3,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                last_used_at REAL NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                key_id TEXT NOT NULL,
                key_name TEXT NOT NULL,
                session_id TEXT DEFAULT '',
                os_name TEXT DEFAULT '',
                kind TEXT NOT NULL,
                model TEXT DEFAULT '',
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                asr_ms REAL NOT NULL DEFAULT 0,
                ttft_ms REAL NOT NULL DEFAULT 0,
                total_ms REAL NOT NULL DEFAULT 0,
                tps REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'completed'
            );

            CREATE INDEX IF NOT EXISTS idx_events_ts ON usage_events(ts);
            CREATE INDEX IF NOT EXISTS idx_events_key_ts ON usage_events(key_id, ts);
            """
        )
        self._conn.commit()

    def ensure_default_key(self) -> dict[str, Any] | None:
        """Create an initial owner API key if the database has zero keys, returning it when created."""
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM api_keys").fetchone()
            if row and int(row["c"]) > 0:
                return None
            return self.create_key(
                name="默认管理员",
                note="系统首次启动自动创建，可在管理看板随时调整额度或新建其他用户 Key",
                token_limit=10_000_000,
                max_sessions=5,
            )

    def get_first_active_key(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM api_keys WHERE enabled = 1 ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    # ── API Key CRUD ──────────────────────────────────────────────────────────

    def create_key(
        self,
        *,
        name: str,
        note: str = "",
        token_limit: int = 1_000_000,
        max_sessions: int = 3,
        custom_key: str = "",
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()[:48] or "未命名用户"
        clean_note = (note or "").strip()[:160]
        limit_val = max(0, int(token_limit))
        max_sess = max(0, int(max_sessions))
        key_id = "k_" + secrets.token_hex(4)
        api_key = custom_key.strip() if custom_key.strip() else ("ldk_" + secrets.token_urlsafe(24))
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO api_keys (
                    id, api_key, name, note, token_limit, used_tokens,
                    prompt_tokens, completion_tokens, cached_tokens,
                    total_requests, max_sessions, enabled, created_at, last_used_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?, 1, ?, 0)
                """,
                (key_id, api_key, clean_name, clean_note, limit_val, max_sess, now),
            )
            self._conn.commit()
            return self.get_key_by_id(key_id) or {}

    def get_key_by_id(self, key_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
            return self._enrich_key_row(row) if row else None

    def get_key_by_secret(self, api_key: str) -> dict[str, Any] | None:
        k = (api_key or "").strip()
        if not k:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM api_keys WHERE api_key = ?", (k,)).fetchone()
            return self._enrich_key_row(row) if row else None

    def update_key(
        self,
        key_id: str,
        *,
        name: str | None = None,
        note: str | None = None,
        token_limit: int | None = None,
        add_tokens: int | None = None,
        max_sessions: int | None = None,
        enabled: bool | None = None,
        reset_used: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
            if cur is None:
                return None
            new_name = (name.strip()[:48] or cur["name"]) if name is not None else cur["name"]
            new_note = note.strip()[:160] if note is not None else cur["note"]
            new_limit = max(0, int(token_limit)) if token_limit is not None else int(cur["token_limit"])
            if add_tokens is not None and int(add_tokens) != 0:
                if new_limit == 0:
                    new_limit = max(0, int(cur["used_tokens"]) + int(add_tokens))
                else:
                    new_limit = max(0, new_limit + int(add_tokens))
            new_max_sess = max(0, int(max_sessions)) if max_sessions is not None else int(cur["max_sessions"])
            new_enabled = (1 if enabled else 0) if enabled is not None else int(cur["enabled"])

            if reset_used:
                self._conn.execute(
                    """
                    UPDATE api_keys
                    SET name=?, note=?, token_limit=?, max_sessions=?, enabled=?,
                        used_tokens=0, prompt_tokens=0, completion_tokens=0, cached_tokens=0
                    WHERE id=?
                    """,
                    (new_name, new_note, new_limit, new_max_sess, new_enabled, key_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE api_keys
                    SET name=?, note=?, token_limit=?, max_sessions=?, enabled=?
                    WHERE id=?
                    """,
                    (new_name, new_note, new_limit, new_max_sess, new_enabled, key_id),
                )
            self._conn.commit()
            return self.get_key_by_id(key_id)

    def delete_key(self, key_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def get_key_history(
        self,
        key_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
        kind: str = "",
        days: int = 0,
    ) -> dict[str, Any] | None:
        lim = max(1, min(500, int(limit or 50)))
        off = max(0, int(offset or 0))
        knd = (kind or "").strip()
        d_val = max(0, int(days or 0))

        with self._lock:
            krow = self._conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
            if krow is None:
                return None
            key_info = self._enrich_key_row(krow)

            clauses = ["key_id = ?"]
            params: list[Any] = [key_id]
            if knd:
                clauses.append("kind = ?")
                params.append(knd)
            if d_val > 0:
                cutoff = time.time() - d_val * 86400
                clauses.append("ts >= ?")
                params.append(cutoff)
            where_sql = "WHERE " + " AND ".join(clauses)

            agg = self._conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_count,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                    COALESCE(AVG(NULLIF(asr_ms, 0)), 0) AS avg_asr_ms,
                    COALESCE(AVG(NULLIF(ttft_ms, 0)), 0) AS avg_ttft_ms
                FROM usage_events
                {where_sql}
                """,
                params,
            ).fetchone()

            rows = self._conn.execute(
                f"""
                SELECT id, ts, key_id, key_name, session_id, os_name, kind, model,
                       prompt_tokens, completion_tokens, cached_tokens, total_tokens,
                       asr_ms, ttft_ms, total_ms, tps, status
                FROM usage_events
                {where_sql}
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, lim, off],
            ).fetchall()

        p_sum = int(agg["prompt_tokens"]) if agg else 0
        ca_sum = int(agg["cached_tokens"]) if agg else 0
        return {
            "key": key_info,
            "total": int(agg["total_count"]) if agg else 0,
            "limit": lim,
            "offset": off,
            "summary": {
                "requests": int(agg["total_count"]) if agg else 0,
                "total_tokens": int(agg["total_tokens"]) if agg else 0,
                "prompt_tokens": p_sum,
                "completion_tokens": int(agg["completion_tokens"]) if agg else 0,
                "cached_tokens": ca_sum,
                "cache_hit_pct": round((ca_sum * 100.0 / p_sum), 1) if p_sum > 0 else 0.0,
                "avg_asr_ms": round(float(agg["avg_asr_ms"]), 1) if agg else 0.0,
                "avg_ttft_ms": round(float(agg["avg_ttft_ms"]), 1) if agg else 0.0,
            },
            "items": [dict(r) for r in rows],
        }

    def _today_used_for_key(self, key_id: str) -> int:
        mid = _local_midnight_ts()
        row = self._conn.execute(
            "SELECT COALESCE(SUM(total_tokens), 0) AS s FROM usage_events WHERE key_id = ? AND ts >= ?",
            (key_id, mid),
        ).fetchone()
        return int(row["s"]) if row else 0

    def _enrich_key_row(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        limit = int(d["token_limit"])
        used = int(d["used_tokens"])
        unlimited = limit == 0
        remaining = -1 if unlimited else max(0, limit - used)
        today_used = self._today_used_for_key(str(d["id"]))
        d["enabled"] = bool(d["enabled"])
        d["unlimited"] = unlimited
        d["remaining_tokens"] = remaining
        d["today_used"] = today_used
        if not d["enabled"]:
            d["status"] = "disabled"
        elif not unlimited and used >= limit:
            d["status"] = "exhausted"
        else:
            d["status"] = "active"
        return d

    def quota_snapshot(self, key_id: str) -> dict[str, Any]:
        row = self.get_key_by_id(key_id)
        if not row:
            return {}
        return {
            "key_id": row["id"],
            "key_name": row["name"],
            "limit": int(row["token_limit"]),
            "used": int(row["used_tokens"]),
            "remaining": int(row["remaining_tokens"]),
            "today_used": int(row["today_used"]),
            "unlimited": bool(row["unlimited"]),
        }

    # ── Auth & Quota Checks ───────────────────────────────────────────────────

    def authenticate(self, api_key: str) -> tuple[bool, str, str, dict[str, Any] | None]:
        k = (api_key or "").strip()
        if not k:
            return False, "auth_failed", "缺少 API Key，请在客户端 .env 中配置 LITEDIVE_API_KEY", None
        row = self.get_key_by_secret(k)
        if row is None:
            return False, "auth_failed", "API Key 无效，请核对 LITEDIVE_API_KEY 或联系管理员获取", None
        if not row["enabled"]:
            return False, "key_disabled", f"API Key ({row['name']}) 已被管理员禁用", row
        if not row["unlimited"] and int(row["used_tokens"]) >= int(row["token_limit"]):
            return (
                False,
                "quota_exceeded",
                f"API Key ({row['name']}) 的 Token 额度已用尽 ({row['used_tokens']:,}/{row['token_limit']:,})，请联系管理员充值",
                row,
            )
        return True, "", "", row

    def check_quota(self, key_id: str) -> tuple[bool, str, str, dict[str, Any]]:
        row = self.get_key_by_id(key_id)
        if row is None:
            return False, "auth_failed", "API Key 已被删除", {}
        snap = self.quota_snapshot(key_id)
        if not row["enabled"]:
            return False, "key_disabled", f"API Key ({row['name']}) 已被管理员禁用", snap
        if not row["unlimited"] and int(row["used_tokens"]) >= int(row["token_limit"]):
            return (
                False,
                "quota_exceeded",
                f"Token 额度已用尽 ({row['used_tokens']:,}/{row['token_limit']:,})，请联系管理员充值",
                snap,
            )
        return True, "", "", snap

    # ── Usage Recording ───────────────────────────────────────────────────────

    def record_usage(
        self,
        *,
        key_id: str,
        key_name: str,
        session_id: str = "",
        os_name: str = "",
        kind: str = "vision",
        model: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
        asr_ms: float = 0.0,
        ttft_ms: float = 0.0,
        total_ms: float = 0.0,
        tps: float = 0.0,
        status: str = "completed",
    ) -> dict[str, Any]:
        p = max(0, int(prompt_tokens))
        c = max(0, int(completion_tokens))
        ca = max(0, int(cached_tokens))
        tot = p + c
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO usage_events (
                    ts, key_id, key_name, session_id, os_name, kind, model,
                    prompt_tokens, completion_tokens, cached_tokens, total_tokens,
                    asr_ms, ttft_ms, total_ms, tps, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    key_id,
                    key_name,
                    session_id,
                    os_name,
                    kind,
                    model,
                    p,
                    c,
                    ca,
                    tot,
                    round(float(asr_ms or 0.0), 1),
                    round(float(ttft_ms or 0.0), 1),
                    round(float(total_ms or 0.0), 1),
                    round(float(tps or 0.0), 1),
                    status,
                ),
            )
            if key_id and key_id != "anonymous":
                self._conn.execute(
                    """
                    UPDATE api_keys
                    SET used_tokens = used_tokens + ?,
                        prompt_tokens = prompt_tokens + ?,
                        completion_tokens = completion_tokens + ?,
                        cached_tokens = cached_tokens + ?,
                        total_requests = total_requests + 1,
                        last_used_at = ?
                    WHERE id = ?
                    """,
                    (tot, p, c, ca, now, key_id),
                )
            self._conn.commit()
            return self.quota_snapshot(key_id) if (key_id and key_id != "anonymous") else {}

    # ── GPU Telemetry (Cached 3s) ─────────────────────────────────────────────

    def get_gpu_stats(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._gpu_cache and (now - self._gpu_cache_ts) < 3.0:
            return dict(self._gpu_cache)
        try:
            out = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw,power.limit",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if out.returncode == 0 and out.stdout.strip():
                parts = [p.strip() for p in out.stdout.strip().splitlines()[0].split(",")]
                if len(parts) >= 7:
                    res = {
                        "available": True,
                        "name": parts[0],
                        "mem_used_mb": float(parts[1]),
                        "mem_total_mb": float(parts[2]),
                        "util_pct": float(parts[3]),
                        "temp_c": float(parts[4]),
                        "power_w": float(parts[5]),
                        "power_limit_w": float(parts[6]),
                    }
                    self._gpu_cache = res
                    self._gpu_cache_ts = now
                    return dict(res)
        except Exception:
            pass
        return {"available": False}

    # ── Rich Dashboard Analytics ──────────────────────────────────────────────

    def get_dashboard_data(
        self,
        *,
        range_key: str = "24h",
        filter_key_id: str = "",
        live_sessions: list[dict[str, Any]] | None = None,
        slow_inflight: int = 0,
        backend_health: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        live_list = live_sessions or []
        now = time.time()
        midnight = _local_midnight_ts()

        # Time-bucket configuration
        rk = range_key if range_key in ("1h", "24h", "7d", "30d") else "24h"
        if rk == "1h":
            bucket_s = 60
            bucket_cnt = 60
            start_ts = (int(now // 60) - bucket_cnt + 1) * 60
            fmt = "%H:%M"
        elif rk == "24h":
            bucket_s = 3600
            bucket_cnt = 24
            start_ts = (int(now // 3600) - bucket_cnt + 1) * 3600
            fmt = "%H:00"
        elif rk == "7d":
            bucket_s = 86400
            bucket_cnt = 7
            start_ts = (datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6)).timestamp()
            fmt = "%m-%d"
        else:
            bucket_s = 86400
            bucket_cnt = 30
            start_ts = (datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=29)).timestamp()
            fmt = "%m-%d"

        # Count live sessions per key
        live_by_key: dict[str, int] = {}
        for s in live_list:
            kid = str(s.get("key_id") or "")
            if kid:
                live_by_key[kid] = live_by_key.get(kid, 0) + 1

        with self._lock:
            # 1. All API keys with enriched stats
            raw_keys = self._conn.execute("SELECT * FROM api_keys ORDER BY created_at DESC").fetchall()
            keys_list: list[dict[str, Any]] = []
            for r in raw_keys:
                kd = self._enrich_key_row(r)
                kd["active_sessions"] = live_by_key.get(kd["id"], 0)
                keys_list.append(kd)

            # 2. All-time totals across entire server
            tot_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS reqs,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                    COALESCE(AVG(NULLIF(asr_ms, 0)), 0) AS avg_asr_ms,
                    COALESCE(AVG(NULLIF(ttft_ms, 0)), 0) AS avg_ttft_ms,
                    COALESCE(AVG(NULLIF(tps, 0)), 0) AS avg_tps
                FROM usage_events
                WHERE status = 'completed'
                """
            ).fetchone()

            today_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS reqs,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(cached_tokens), 0) AS cached_tokens
                FROM usage_events
                WHERE status = 'completed' AND ts >= ?
                """,
                (midnight,),
            ).fetchone()

            # 3. Events within selected range (optionally filtered by key_id)
            where = "WHERE ts >= ?"
            params: list[Any] = [start_ts]
            if filter_key_id:
                where += " AND key_id = ?"
                params.append(filter_key_id)

            range_rows = self._conn.execute(
                f"""
                SELECT ts, key_id, key_name, os_name, kind, prompt_tokens, completion_tokens,
                       cached_tokens, total_tokens, asr_ms, ttft_ms, tps, status
                FROM usage_events
                {where}
                ORDER BY ts ASC
                """,
                params,
            ).fetchall()

            # Build buckets
            buckets: list[dict[str, Any]] = []
            for i in range(bucket_cnt):
                b_ts = start_ts + i * bucket_s
                buckets.append(
                    {
                        "ts": b_ts,
                        "label": datetime.fromtimestamp(b_ts).strftime(fmt),
                        "total_tokens": 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "cached_tokens": 0,
                        "requests": 0,
                        "ttft_sum": 0.0,
                        "ttft_cnt": 0,
                        "asr_sum": 0.0,
                        "asr_cnt": 0,
                    }
                )

            kind_stats: dict[str, dict[str, int]] = {}
            os_stats: dict[str, int] = {}
            user_totals: dict[str, dict[str, Any]] = {}
            user_bucket_tokens: dict[str, list[int]] = {}

            for r in range_rows:
                idx = int((float(r["ts"]) - start_ts) // bucket_s)
                if 0 <= idx < bucket_cnt:
                    b = buckets[idx]
                    tok = int(r["total_tokens"])
                    b["total_tokens"] += tok
                    b["prompt_tokens"] += int(r["prompt_tokens"])
                    b["completion_tokens"] += int(r["completion_tokens"])
                    b["cached_tokens"] += int(r["cached_tokens"])
                    b["requests"] += 1
                    if float(r["ttft_ms"]) > 0:
                        b["ttft_sum"] += float(r["ttft_ms"])
                        b["ttft_cnt"] += 1
                    if float(r["asr_ms"]) > 0:
                        b["asr_sum"] += float(r["asr_ms"])
                        b["asr_cnt"] += 1

                    kid = str(r["key_id"])
                    kname = str(r["key_name"] or kid)
                    if kid not in user_bucket_tokens:
                        user_bucket_tokens[kid] = [0] * bucket_cnt
                        user_totals[kid] = {"key_id": kid, "name": kname, "tokens": 0, "requests": 0}
                    user_bucket_tokens[kid][idx] += tok
                    user_totals[kid]["tokens"] += tok
                    user_totals[kid]["requests"] += 1

                knd = str(r["kind"] or "vision")
                ks = kind_stats.setdefault(knd, {"requests": 0, "tokens": 0})
                ks["requests"] += 1
                ks["tokens"] += int(r["total_tokens"])

                osn = str(r["os_name"] or "unknown")
                os_stats[osn] = os_stats.get(osn, 0) + 1

            timeseries = [
                {
                    "label": b["label"],
                    "total_tokens": b["total_tokens"],
                    "prompt_tokens": b["prompt_tokens"],
                    "completion_tokens": b["completion_tokens"],
                    "cached_tokens": b["cached_tokens"],
                    "requests": b["requests"],
                    "avg_ttft_ms": round(b["ttft_sum"] / b["ttft_cnt"], 1) if b["ttft_cnt"] else 0.0,
                    "avg_asr_ms": round(b["asr_sum"] / b["asr_cnt"], 1) if b["asr_cnt"] else 0.0,
                }
                for b in buckets
            ]

            # Top 6 users in selected range for multi-user curve comparison
            ranked_range_users = sorted(user_totals.values(), key=lambda x: x["tokens"], reverse=True)[:6]
            per_user_series = [
                {
                    "key_id": u["key_id"],
                    "name": u["name"],
                    "total_tokens": u["tokens"],
                    "requests": u["requests"],
                    "values": user_bucket_tokens[u["key_id"]],
                }
                for u in ranked_range_users
            ]

            # Recent 60 audit events (optionally filtered by key_id)
            ev_where = "WHERE key_id = ?" if filter_key_id else ""
            ev_params = [filter_key_id] if filter_key_id else []
            recent_rows = self._conn.execute(
                f"""
                SELECT id, ts, key_id, key_name, session_id, os_name, kind, model,
                       prompt_tokens, completion_tokens, cached_tokens, total_tokens,
                       asr_ms, ttft_ms, total_ms, tps, status
                FROM usage_events
                {ev_where}
                ORDER BY id DESC
                LIMIT 60
                """,
                ev_params,
            ).fetchall()
            recent_events = [dict(r) for r in recent_rows]

        all_prompt = int(tot_row["prompt_tokens"]) if tot_row else 0
        all_cached = int(tot_row["cached_tokens"]) if tot_row else 0
        cache_hit_pct = round((all_cached * 100.0 / all_prompt), 1) if all_prompt > 0 else 0.0

        active_keys_cnt = sum(1 for k in keys_list if k["status"] == "active")
        exhausted_keys_cnt = sum(1 for k in keys_list if k["status"] == "exhausted")
        disabled_keys_cnt = sum(1 for k in keys_list if k["status"] == "disabled")

        return {
            "server_time": now,
            "uptime_s": round(now - self.started_at, 1),
            "range": rk,
            "filter_key_id": filter_key_id,
            "summary": {
                "active_sessions": len(live_list),
                "slow_inflight": int(slow_inflight),
                "total_tokens": int(tot_row["total_tokens"]) if tot_row else 0,
                "prompt_tokens": all_prompt,
                "completion_tokens": int(tot_row["completion_tokens"]) if tot_row else 0,
                "cached_tokens": all_cached,
                "cache_hit_pct": cache_hit_pct,
                "total_requests": int(tot_row["reqs"]) if tot_row else 0,
                "today_tokens": int(today_row["total_tokens"]) if today_row else 0,
                "today_prompt_tokens": int(today_row["prompt_tokens"]) if today_row else 0,
                "today_completion_tokens": int(today_row["completion_tokens"]) if today_row else 0,
                "today_cached_tokens": int(today_row["cached_tokens"]) if today_row else 0,
                "today_requests": int(today_row["reqs"]) if today_row else 0,
                "avg_asr_ms": round(float(tot_row["avg_asr_ms"]), 1) if tot_row else 0.0,
                "avg_ttft_ms": round(float(tot_row["avg_ttft_ms"]), 1) if tot_row else 0.0,
                "avg_tps": round(float(tot_row["avg_tps"]), 1) if tot_row else 0.0,
                "keys_total": len(keys_list),
                "keys_active": active_keys_cnt,
                "keys_exhausted": exhausted_keys_cnt,
                "keys_disabled": disabled_keys_cnt,
            },
            "gpu": self.get_gpu_stats(),
            "health": backend_health or {},
            "timeseries": timeseries,
            "per_user_series": per_user_series,
            "kind_breakdown": kind_stats,
            "os_breakdown": os_stats,
            "keys": keys_list,
            "live_sessions": live_list,
            "recent_events": recent_events,
        }
