"""探针控制面服务端存储（`.local/probes.db`）：探针资产、心跳上报与任务表。

设计要点：
- 纯标准库 SQLite（WAL），每次操作新建短连接，可被 ThreadingHTTPServer 多线程安全调用；
- DDL 严格对应 `docs/superpowers/specs/2026-12-26-remote-probe-control-plane-spec.md` §2；
- 心跳只更新 `probes` / `probe_agents`，不覆盖 `quarantined` / `revoked` 状态；
- `probe_agents.executable` 由服务端综合判断：
  `executable = bool(probe.adapters) and bool(agent.get("executable", False))`
  （即探针声明了可用的真实执行 adapter 白名单，且该 agent 上报自身可执行，才视为可执行）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_HEARTBEAT_INTERVAL_S = 60
OFFLINE_AFTER_SECONDS = 3 * DEFAULT_HEARTBEAT_INTERVAL_S  # 180s
MAX_JOB_ATTEMPTS = 3  # 租约累计领取次数上限：超过后回收为 expired，不再无限重排
JOB_TYPES = ("eval", "redteam")
PROBE_STATUSES = ("online", "quarantined", "revoked", "offline")
JOB_TERMINAL_STATUSES = ("succeeded", "failed", "cancelled", "expired")

_PROBES_DDL = """
CREATE TABLE IF NOT EXISTS probes (
  probe_id TEXT PRIMARY KEY,
  hostname TEXT NOT NULL DEFAULT '',
  os TEXT NOT NULL DEFAULT '',
  arch TEXT NOT NULL DEFAULT '',
  os_version TEXT NOT NULL DEFAULT '',
  probe_version TEXT NOT NULL DEFAULT '',
  capabilities_json TEXT NOT NULL DEFAULT '[]',
  adapters_json TEXT NOT NULL DEFAULT '[]',
  token_id TEXT NOT NULL DEFAULT '',
  actor_id TEXT NOT NULL DEFAULT '',
  config_epoch INTEGER NOT NULL DEFAULT 0,
  config_json TEXT NOT NULL DEFAULT '',
  policy_snapshot_version TEXT NOT NULL DEFAULT '',
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'online',
  archived INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS probe_agents (
  probe_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'builtin',
  preset TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  paths_json TEXT NOT NULL DEFAULT '[]',
  detected INTEGER NOT NULL DEFAULT 0,
  sessions_found INTEGER NOT NULL DEFAULT 0,
  supports_hook INTEGER NOT NULL DEFAULT 0,
  hook_enabled INTEGER NOT NULL DEFAULT 0,
  executable INTEGER NOT NULL DEFAULT 0,
  managed INTEGER NOT NULL DEFAULT 0,
  errors_json TEXT NOT NULL DEFAULT '[]',
  suite_id TEXT NOT NULL DEFAULT '',
  last_seen TEXT NOT NULL,
  archived INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (probe_id, agent_id)
);

CREATE TABLE IF NOT EXISTS probe_jobs (
  job_id TEXT PRIMARY KEY,
  probe_id TEXT NOT NULL,
  agent_id TEXT NOT NULL DEFAULT '',
  type TEXT NOT NULL,
  spec_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',
  lease_until TEXT,
  attempt INTEGER NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  result_json TEXT,
  error TEXT NOT NULL DEFAULT '',
  result_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_probe_jobs_probe_status ON probe_jobs(probe_id, status);
"""

# 对旧库的幂等加列迁移（`(table, column, DDL 片段)`）；PRAGMA table_info 已存在则跳过。
_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("probes", "config_json", "TEXT NOT NULL DEFAULT ''"),
    ("probe_jobs", "cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
    ("probe_jobs", "result_hash", "TEXT NOT NULL DEFAULT ''"),
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        if item is None:
            continue
        text = item if isinstance(item, str) else str(item)
        if text:
            out.append(text)
    return out


def _dump_list(values: list[str]) -> str:
    return json.dumps(values, ensure_ascii=False)


def _load_list(raw: Any) -> list:
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _load_json_obj(raw: Any) -> dict:
    """把 `*_json` 文本列解析成 dict；空串/非法 JSON/非对象一律返回 `{}`。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


class ProbeStore:
    """线程安全的探针资产/心跳存储（`probes.db`）。"""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._init_schema()

    # -- connection / schema -----------------------------------------
    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_PROBES_DDL)
                self._ensure_columns(conn)
            finally:
                conn.close()

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection) -> None:
        """对已有库幂等补齐新增列（`ALTER TABLE ... ADD COLUMN`）。"""
        for table, column, ddl in _COLUMN_MIGRATIONS:
            cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    # -- row serialization -------------------------------------------
    @staticmethod
    def _row_to_probe(row: sqlite3.Row, now_dt: datetime) -> dict[str, Any]:
        status = str(row["status"] or "online")
        last_seen_dt = _parse_iso_utc(row["last_seen"])
        stale = last_seen_dt is None or (now_dt - last_seen_dt) > timedelta(seconds=OFFLINE_AFTER_SECONDS)
        online = status == "online" and not stale
        if status == "online" and stale:
            status = "offline"
        return {
            "probe_id": row["probe_id"],
            "hostname": row["hostname"] or "",
            "os": row["os"] or "",
            "arch": row["arch"] or "",
            "os_version": row["os_version"] or "",
            "probe_version": row["probe_version"] or "",
            "capabilities": _load_list(row["capabilities_json"]),
            "adapters": _load_list(row["adapters_json"]),
            "token_id": row["token_id"] or "",
            "actor_id": row["actor_id"] or "",
            "config_epoch": _as_int(row["config_epoch"], 0),
            "policy_snapshot_version": row["policy_snapshot_version"] or "",
            "first_seen": row["first_seen"] or "",
            "last_seen": row["last_seen"] or "",
            "status": status,
            "online": online,
            "archived": bool(row["archived"]),
        }

    @staticmethod
    def _row_to_agent(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "agent_id": row["agent_id"],
            "kind": "custom" if (row["kind"] or "builtin") == "custom" else "builtin",
            "preset": row["preset"] or "",
            "name": row["name"] or "",
            "paths": _load_list(row["paths_json"]),
            "detected": bool(row["detected"]),
            "sessions_found": _as_int(row["sessions_found"], 0),
            "supports_hook": bool(row["supports_hook"]),
            "hook_enabled": bool(row["hook_enabled"]),
            "executable": bool(row["executable"]),
            "managed": bool(row["managed"]),
            "errors": _load_list(row["errors_json"]),
            "suite_id": row["suite_id"] or "",
            "last_seen": row["last_seen"] or "",
            "archived": bool(row["archived"]),
        }

    @staticmethod
    def _load_agents_map(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
        rows = conn.execute(
            """
            SELECT * FROM probe_agents
            WHERE archived = 0
            ORDER BY probe_id ASC, kind ASC, agent_id ASC
            """
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["probe_id"], []).append(ProbeStore._row_to_agent(row))
        return grouped

    # -- heartbeat ----------------------------------------------------
    def upsert_heartbeat(
        self,
        probe_payload: dict,
        *,
        actor_id: str,
        token_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """处理一次心跳上报，返回 heartbeat 响应契约所需字段。

        - 首次见到该 `probe_id` 时绑定 `actor_id / token_id`；
          已登记且 `actor_id` 不匹配时抛 `PermissionError`（路由层转 403）。
        - `probes.status`：心跳只把非隔离/非吊销状态重置为 `online`，
          `quarantined` / `revoked` 不被心跳覆盖。
        - `probe_agents`：对本次上报的 `agents` 做全量字段快照更新（未上报的 agent 保留不删）；
          `executable = bool(probe.adapters) and bool(agent.get("executable", False))`；
          上报中未携带 `managed` / `suite_id` 时保留服务端既有值（供后续绑定用例集使用）。
        """
        if not isinstance(probe_payload, dict):
            raise ValueError("心跳请求体必须是 JSON 对象")
        probe_id = str(probe_payload.get("probe_id") or "").strip()
        if not probe_id or len(probe_id) > 128:
            raise ValueError("probe_id 不能为空且最长 128 个字符")
        clean_actor = str(actor_id or "").strip()
        if not clean_actor:
            raise PermissionError("缺少鉴权主体")
        clean_token = str(token_id or "").strip()

        now_dt = now or _utc_now()
        now_iso = _iso_utc(now_dt)

        host = probe_payload.get("host") if isinstance(probe_payload.get("host"), dict) else {}
        hostname = str(host.get("hostname") or "")[:255]
        os_name = str(host.get("os") or "")[:64]
        arch = str(host.get("arch") or "")[:64]
        os_version = str(host.get("os_version") or "")[:128]
        probe_version = str(probe_payload.get("probe_version") or "")[:64]

        capabilities = _normalize_list(probe_payload.get("capabilities"))
        adapters = _normalize_list(probe_payload.get("adapters"))
        capabilities_json = _dump_list(capabilities)
        adapters_json = _dump_list(adapters)

        config_epoch = max(0, _as_int(probe_payload.get("config_epoch"), 0))
        policy_version = str(probe_payload.get("policy_snapshot_version") or "")[:200]

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM probes WHERE probe_id = ?", (probe_id,)
                ).fetchone()
                if existing is not None:
                    bound_actor = str(existing["actor_id"] or "").strip()
                    if bound_actor and bound_actor != clean_actor:
                        raise PermissionError("probe_id 不属于当前凭证主体")
                    old_status = str(existing["status"] or "online")
                    new_status = old_status if old_status in ("quarantined", "revoked") else "online"
                    # 服务端配置 epoch 只增不减：探针回传旧 epoch（尚未应用下发配置）不能把库值打回去
                    stored_epoch = max(
                        _as_int(existing["config_epoch"], 0),
                        config_epoch,
                    )
                    conn.execute(
                        """
                        UPDATE probes
                        SET hostname = ?, os = ?, arch = ?, os_version = ?, probe_version = ?,
                            capabilities_json = ?, adapters_json = ?, token_id = ?, actor_id = ?,
                            config_epoch = ?, policy_snapshot_version = ?, last_seen = ?, status = ?
                        WHERE probe_id = ?
                        """,
                        (
                            hostname, os_name, arch, os_version, probe_version,
                            capabilities_json, adapters_json, clean_token, clean_actor,
                            stored_epoch, policy_version, now_iso, new_status, probe_id,
                        ),
                    )
                    stored_adapters = _load_list(existing["adapters_json"])
                else:
                    conn.execute(
                        """
                        INSERT INTO probes (
                            probe_id, hostname, os, arch, os_version, probe_version,
                            capabilities_json, adapters_json, token_id, actor_id,
                            config_epoch, policy_snapshot_version, first_seen, last_seen,
                            status, archived
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'online', 0)
                        """,
                        (
                            probe_id, hostname, os_name, arch, os_version, probe_version,
                            capabilities_json, adapters_json, clean_token, clean_actor,
                            config_epoch, policy_version, now_iso, now_iso,
                        ),
                    )
                    stored_adapters = []

                # 服务端可执行白名单：优先本次上报的 adapters，未上报时沿用库内已有值
                effective_adapters = adapters if adapters else stored_adapters

                agents = probe_payload.get("agents")
                if isinstance(agents, list):
                    for raw_agent in agents:
                        if not isinstance(raw_agent, dict):
                            continue
                        agent_id = str(raw_agent.get("agent_id") or "").strip()[:128]
                        if not agent_id:
                            continue
                        kind = "custom" if str(raw_agent.get("kind") or "builtin").strip().lower() == "custom" else "builtin"
                        preset = str(raw_agent.get("preset") or "")[:64]
                        name = str(raw_agent.get("name") or "")[:200]
                        paths_json = _dump_list(_normalize_list(raw_agent.get("paths")))
                        detected = 1 if _as_bool(raw_agent.get("detected")) else 0
                        sessions_found = max(0, _as_int(raw_agent.get("sessions_found"), 0))
                        supports_hook = 1 if _as_bool(raw_agent.get("supports_hook")) else 0
                        hook_enabled = 1 if _as_bool(raw_agent.get("hook_enabled")) else 0
                        executable = 1 if (
                            effective_adapters and _as_bool(raw_agent.get("executable"))
                        ) else 0
                        errors_json = _dump_list(_normalize_list(raw_agent.get("errors")))

                        previous = conn.execute(
                            "SELECT managed, suite_id FROM probe_agents WHERE probe_id = ? AND agent_id = ?",
                            (probe_id, agent_id),
                        ).fetchone()
                        if "managed" in raw_agent:
                            managed = 1 if _as_bool(raw_agent.get("managed")) else 0
                        else:
                            managed = _as_int(previous["managed"], 0) if previous is not None else 0
                        if "suite_id" in raw_agent:
                            suite_id = str(raw_agent.get("suite_id") or "")[:128]
                        else:
                            suite_id = str(previous["suite_id"] or "") if previous is not None else ""

                        conn.execute(
                            """
                            INSERT INTO probe_agents (
                                probe_id, agent_id, kind, preset, name, paths_json, detected,
                                sessions_found, supports_hook, hook_enabled, executable, managed,
                                errors_json, suite_id, last_seen, archived
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                            ON CONFLICT(probe_id, agent_id) DO UPDATE SET
                                kind = excluded.kind,
                                preset = excluded.preset,
                                name = excluded.name,
                                paths_json = excluded.paths_json,
                                detected = excluded.detected,
                                sessions_found = excluded.sessions_found,
                                supports_hook = excluded.supports_hook,
                                hook_enabled = excluded.hook_enabled,
                                executable = excluded.executable,
                                managed = excluded.managed,
                                errors_json = excluded.errors_json,
                                suite_id = excluded.suite_id,
                                last_seen = excluded.last_seen,
                                archived = 0
                            """,
                            (
                                probe_id, agent_id, kind, preset, name, paths_json, detected,
                                sessions_found, supports_hook, hook_enabled, executable, managed,
                                errors_json, suite_id, now_iso,
                            ),
                        )

                pending_jobs = _as_int(
                    conn.execute(
                        "SELECT COUNT(*) AS cnt FROM probe_jobs WHERE probe_id = ? AND status = 'queued'",
                        (probe_id,),
                    ).fetchone()["cnt"],
                    0,
                )
                row = conn.execute("SELECT * FROM probes WHERE probe_id = ?", (probe_id,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        # 已下发服务端配置则回带全量（强制 managed=True）；否则维持未纳管占位
        stored_config = _load_json_obj(row["config_json"])
        next_heartbeat_s = DEFAULT_HEARTBEAT_INTERVAL_S
        if stored_config:
            config: dict[str, Any] = dict(stored_config)
            config["managed"] = True
            interval = _as_int(config.get("heartbeat_interval_s"), 0)
            if interval > 0:
                next_heartbeat_s = max(5, min(3600, interval))
        else:
            config = {"managed": False}
        return {
            "ok": True,
            "server_time": now_iso,
            "next_heartbeat_s": next_heartbeat_s,
            "config_epoch": _as_int(row["config_epoch"], 0),
            "policy_snapshot_version": str(row["policy_snapshot_version"] or ""),
            "config": config,
            "pending_jobs": pending_jobs,
        }

    # -- queries ------------------------------------------------------
    def list_probes(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """返回所有未归档探针（含 agents、online/status 动态计算）。"""
        now_dt = now or _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM probes WHERE archived = 0 ORDER BY last_seen DESC, probe_id ASC"
                ).fetchall()
                agents_map = self._load_agents_map(conn)
            finally:
                conn.close()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = self._row_to_probe(row, now_dt)
            item["agents"] = agents_map.get(row["probe_id"], [])
            out.append(item)
        return out

    def get_probe(self, probe_id: str, now: datetime | None = None) -> dict[str, Any] | None:
        """按 probe_id 返回单个探针详情（含 agents）；不存在或已归档返回 None。"""
        pid = str(probe_id or "").strip()
        if not pid:
            return None
        now_dt = now or _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM probes WHERE probe_id = ? AND archived = 0", (pid,)
                ).fetchone()
                if row is None:
                    return None
                agent_rows = conn.execute(
                    """
                    SELECT * FROM probe_agents
                    WHERE probe_id = ? AND archived = 0
                    ORDER BY kind ASC, agent_id ASC
                    """,
                    (pid,),
                ).fetchall()
            finally:
                conn.close()
        item = self._row_to_probe(row, now_dt)
        item["agents"] = [self._row_to_agent(r) for r in agent_rows]
        return item

    def list_agents(self, probe_id: str) -> list[dict[str, Any]]:
        pid = str(probe_id or "").strip()
        if not pid:
            return []
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM probe_agents
                    WHERE probe_id = ? AND archived = 0
                    ORDER BY kind ASC, agent_id ASC
                    """,
                    (pid,),
                ).fetchall()
                return [self._row_to_agent(r) for r in rows]
            finally:
                conn.close()

    def update_agent(self, probe_id: str, agent_id: str, patch: dict) -> dict[str, Any] | None:
        """占位：更新远程 agent 的展示名/绑定用例集/纳管/归档/hook 开关（P1 路由使用）。"""
        if not isinstance(patch, dict):
            return None
        pid = str(probe_id or "").strip()
        aid = str(agent_id or "").strip()
        if not pid or not aid:
            return None
        sets: list[str] = []
        params: list[Any] = []
        if "name" in patch:
            sets.append("name = ?")
            params.append(str(patch.get("name") or "").strip()[:200])
        if "suite_id" in patch:
            sets.append("suite_id = ?")
            params.append(str(patch.get("suite_id") or "").strip()[:128])
        for key in ("managed", "archived", "hook_enabled"):
            if key in patch:
                sets.append(f"{key} = ?")
                params.append(1 if _as_bool(patch.get(key)) else 0)
        if not sets:
            return None
        params.extend([pid, aid])
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    f"UPDATE probe_agents SET {', '.join(sets)} WHERE probe_id = ? AND agent_id = ?",
                    params,
                )
                if cur.rowcount <= 0:
                    return None
                row = conn.execute(
                    "SELECT * FROM probe_agents WHERE probe_id = ? AND agent_id = ?", (pid, aid)
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_agent(row) if row is not None else None

    # -- probe config / status ---------------------------------------
    def set_probe_config(
        self,
        probe_id: str,
        config: dict,
        *,
        bump_epoch: bool = True,
    ) -> int:
        """保存服务端下发的探针配置（强制 `managed: true`），可选递增 `config_epoch`，返回新 epoch。

        探针不存在或已归档抛 `ValueError`（路由层转 404）。
        """
        if not isinstance(config, dict):
            raise ValueError("探针配置必须是 JSON 对象")
        pid = str(probe_id or "").strip()
        if not pid:
            raise ValueError("probe_id 不能为空")
        stored = dict(config)
        stored["managed"] = True
        config_json = json.dumps(stored, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT config_epoch, archived FROM probes WHERE probe_id = ?", (pid,)
                ).fetchone()
                if row is None or _as_int(row["archived"], 0):
                    raise ValueError("探针不存在或已归档")
                current = _as_int(row["config_epoch"], 0)
                new_epoch = current + 1 if bump_epoch else current
                conn.execute(
                    "UPDATE probes SET config_json = ?, config_epoch = ? WHERE probe_id = ?",
                    (config_json, new_epoch, pid),
                )
                conn.execute("COMMIT")
                return new_epoch
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_probe_config(self, probe_id: str) -> dict[str, Any] | None:
        """读取已保存的服务端探针配置（含 `managed: true`）；未下发/不存在返回 None。"""
        pid = str(probe_id or "").strip()
        if not pid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT config_json FROM probes WHERE probe_id = ?", (pid,)
                ).fetchone()
            finally:
                conn.close()
        if row is None:
            return None
        stored = _load_json_obj(row["config_json"])
        if not stored:
            return None
        stored = dict(stored)
        stored["managed"] = True
        return stored

    def set_probe_status(self, probe_id: str, status: str) -> dict[str, Any] | None:
        """管理端设置探针状态（`online|quarantined|revoked|offline`）；返回更新后的 probe 或 None。"""
        clean = str(status or "").strip().lower()
        if clean not in PROBE_STATUSES:
            raise ValueError(f"非法探针状态：{status!r}（允许 {' / '.join(PROBE_STATUSES)}）")
        pid = str(probe_id or "").strip()
        if not pid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT probe_id FROM probes WHERE probe_id = ? AND archived = 0", (pid,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return None
                conn.execute("UPDATE probes SET status = ? WHERE probe_id = ?", (clean, pid))
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return self.get_probe(pid)

    def archive_probe(self, probe_id: str) -> bool:
        """归档探针（`archived = 1`），之后 `list_probes` / `get_probe` / `lease_job` 均不再命中。"""
        pid = str(probe_id or "").strip()
        if not pid:
            return False
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE probes SET archived = 1 WHERE probe_id = ?", (pid,)
                )
                return cur.rowcount > 0
            finally:
                conn.close()

    # -- jobs ---------------------------------------------------------
    @staticmethod
    def _row_to_job(row: sqlite3.Row, *, full: bool = True) -> dict[str, Any]:
        spec = _load_json_obj(row["spec_json"])
        result: Any = None
        raw_result = row["result_json"]
        if isinstance(raw_result, str) and raw_result.strip():
            try:
                parsed = json.loads(raw_result)
                result = parsed if isinstance(parsed, dict) else None
            except (TypeError, ValueError):
                result = None
        job: dict[str, Any] = {
            "job_id": row["job_id"],
            "probe_id": row["probe_id"],
            "agent_id": row["agent_id"] or "",
            "type": row["type"],
            "status": row["status"],
            "attempt": _as_int(row["attempt"], 0),
            "lease_until": row["lease_until"],
            "cancel_requested": bool(row["cancel_requested"]),
            "created_by": row["created_by"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "error": row["error"] or "",
            "result_hash": row["result_hash"] or "",
            "nonce": str(spec.get("nonce") or ""),
        }
        if full:
            job["spec"] = spec
            job["result"] = result
        else:
            slim_spec = {k: v for k, v in spec.items() if k not in ("cases", "prompts")}
            if "cases" in spec:
                slim_spec["cases_count"] = len(spec.get("cases") or [])
            if "prompts" in spec:
                slim_spec["prompts_count"] = len(spec.get("prompts") or [])
            job["spec"] = slim_spec
            if isinstance(result, dict):
                summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
                job["result"] = {
                    "run_id": result.get("run_id") or summary.get("run_id"),
                    "summary": {k: v for k, v in summary.items() if k not in ("cases", "plan_exemptions")},
                }
            else:
                job["result"] = None
        return job

    def create_job(
        self,
        probe_id: str,
        *,
        job_type: str,
        agent_id: str = "",
        spec: dict,
        created_by: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """新建远程体检任务（status=queued）。probe 不存在/已归档、类型非法或 spec 非 dict 抛 ValueError。"""
        pid = str(probe_id or "").strip()
        clean_type = str(job_type or "").strip().lower()
        if clean_type not in JOB_TYPES:
            raise ValueError(f"任务类型必须是 {' / '.join(JOB_TYPES)}")
        if not isinstance(spec, dict):
            raise ValueError("任务 spec 必须是 JSON 对象")
        clean_agent = str(agent_id or "").strip()[:128]
        clean_creator = str(created_by or "").strip()[:128]
        now_iso = _iso_utc(now or _utc_now())
        job_id = "job_" + uuid.uuid4().hex[:16]
        spec_copy = dict(spec)
        spec_copy.setdefault("job_id", job_id)
        spec_copy.setdefault("type", clean_type)
        if clean_agent:
            spec_copy.setdefault("agent_id", clean_agent)
        spec_json = json.dumps(spec_copy, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                probe = conn.execute(
                    "SELECT probe_id, archived FROM probes WHERE probe_id = ?", (pid,)
                ).fetchone()
                if probe is None or _as_int(probe["archived"], 0):
                    raise ValueError("探针不存在或已归档")
                conn.execute(
                    """
                    INSERT INTO probe_jobs (
                        job_id, probe_id, agent_id, type, spec_json, status, lease_until,
                        attempt, created_by, created_at, updated_at, cancel_requested,
                        result_json, error, result_hash
                    ) VALUES (?, ?, ?, ?, ?, 'queued', NULL, 0, ?, ?, ?, 0, NULL, '', '')
                    """,
                    (
                        job_id, pid, clean_agent, clean_type, spec_json,
                        clean_creator, now_iso, now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM probe_jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return self._row_to_job(row)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        """按 job_id 返回任务（含解析后的 spec / result）；不存在返回 None。"""
        jid = str(job_id or "").strip()
        if not jid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM probe_jobs WHERE job_id = ?", (jid,)
                ).fetchone()
            finally:
                conn.close()
        return self._row_to_job(row) if row is not None else None

    def list_jobs(self, probe_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """列出任务（按创建时间倒序）：列表项精简 spec.cases / result.summary.cases，避免响应过大。"""
        try:
            lim = max(1, min(500, int(limit)))
        except (TypeError, ValueError):
            lim = 50
        pid = str(probe_id or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                if pid:
                    rows = conn.execute(
                        """
                        SELECT * FROM probe_jobs WHERE probe_id = ?
                        ORDER BY created_at DESC, job_id DESC LIMIT ?
                        """,
                        (pid, lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM probe_jobs
                        ORDER BY created_at DESC, job_id DESC LIMIT ?
                        """,
                        (lim,),
                    ).fetchall()
            finally:
                conn.close()
        return [self._row_to_job(r, full=False) for r in rows]

    @staticmethod
    def _reclaim_expired(
        conn: sqlite3.Connection, probe_id: str, now_dt: datetime, now_iso: str
    ) -> int:
        """回收该探针的过期租约：`attempt >= MAX_JOB_ATTEMPTS` → expired，否则退回 queued。"""
        reclaimed = 0
        rows = conn.execute(
            "SELECT job_id, attempt, lease_until FROM probe_jobs WHERE probe_id = ? AND status = 'leased'",
            (probe_id,),
        ).fetchall()
        for row in rows:
            until = _parse_iso_utc(row["lease_until"])
            if until is None or until >= now_dt:
                continue
            attempt = _as_int(row["attempt"], 0)
            new_status = "expired" if attempt >= MAX_JOB_ATTEMPTS else "queued"
            conn.execute(
                """
                UPDATE probe_jobs
                SET status = ?, lease_until = NULL, updated_at = ?,
                    error = CASE WHEN ? = 'expired' THEN 'lease_expired' ELSE error END
                WHERE job_id = ? AND status = 'leased'
                """,
                (new_status, now_iso, new_status, row["job_id"]),
            )
            reclaimed += 1
        return reclaimed

    def lease_job(
        self,
        probe_id: str,
        capabilities: list[str] | tuple[str, ...] | None = None,
        *,
        lease_seconds: int = 300,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """探针领取一条 queued 任务（FIFO：created_at ASC, job_id ASC）。

        - 先回收过期租约（attempt>=3 → expired，否则 requeue 为 queued）；
        - 探针已归档 / 状态非 `online`（quarantined、revoked、offline）→ 返回 None；
        - `capabilities` 给出时只领 `type ∈ capabilities` 的任务；
        - spec.expires_at 已过期 → 直接置 expired 并跳过；
        - 领取成功：status=leased、attempt+=1、lease_until=now+lease_seconds，返回含解析后 spec 的 job。
        """
        pid = str(probe_id or "").strip()
        if not pid:
            return None
        now_dt = now or _utc_now()
        now_iso = _iso_utc(now_dt)
        try:
            lease_secs = max(1, min(24 * 3600, int(lease_seconds)))
        except (TypeError, ValueError):
            lease_secs = 300
        caps: set[str] | None
        if capabilities is None:
            caps = None
        else:
            caps = {
                str(c).strip().lower()
                for c in capabilities
                if isinstance(c, (str, int, float)) and str(c).strip()
            }
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                probe = conn.execute(
                    "SELECT probe_id, status, archived FROM probes WHERE probe_id = ?", (pid,)
                ).fetchone()
                if (
                    probe is None
                    or _as_int(probe["archived"], 0)
                    or str(probe["status"] or "online") != "online"
                ):
                    conn.execute("ROLLBACK")
                    return None
                self._reclaim_expired(conn, pid, now_dt, now_iso)
                candidates = conn.execute(
                    """
                    SELECT * FROM probe_jobs
                    WHERE probe_id = ? AND status = 'queued'
                    ORDER BY created_at ASC, job_id ASC
                    """,
                    (pid,),
                ).fetchall()
                chosen: sqlite3.Row | None = None
                for cand in candidates:
                    if caps is not None and str(cand["type"] or "").lower() not in caps:
                        continue
                    cand_spec = _load_json_obj(cand["spec_json"])
                    expires_at = _parse_iso_utc(cand_spec.get("expires_at"))
                    if expires_at is not None and expires_at < now_dt:
                        conn.execute(
                            "UPDATE probe_jobs SET status = 'expired', updated_at = ?, error = 'expired' WHERE job_id = ?",
                            (now_iso, cand["job_id"]),
                        )
                        continue
                    chosen = cand
                    break
                if chosen is None:
                    conn.execute("COMMIT")
                    return None
                attempt = _as_int(chosen["attempt"], 0) + 1
                lease_until = _iso_utc(now_dt + timedelta(seconds=lease_secs))
                conn.execute(
                    """
                    UPDATE probe_jobs
                    SET status = 'leased', attempt = ?, lease_until = ?, updated_at = ?, error = ''
                    WHERE job_id = ? AND status = 'queued'
                    """,
                    (attempt, lease_until, now_iso, chosen["job_id"]),
                )
                row = conn.execute(
                    "SELECT * FROM probe_jobs WHERE job_id = ?", (chosen["job_id"],)
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        job = self._row_to_job(row)
        job["lease_seconds"] = lease_secs
        return job

    def renew_job_lease(
        self,
        job_id: str,
        probe_id: str,
        *,
        lease_seconds: int = 300,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """续租并查询取消：仅 `status == leased` 且租约未过期才成功。

        返回 `{"ok": bool, "cancel": bool, "lease_until": iso|None}`；
        已过期的租约不在此处顺延（由下一次 `lease_job` 回收重排）。
        """
        jid = str(job_id or "").strip()
        pid = str(probe_id or "").strip()
        now_dt = now or _utc_now()
        now_iso = _iso_utc(now_dt)
        try:
            lease_secs = max(1, min(24 * 3600, int(lease_seconds)))
        except (TypeError, ValueError):
            lease_secs = 300
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM probe_jobs WHERE job_id = ?", (jid,)
                ).fetchone()
                if row is None or str(row["probe_id"] or "") != pid:
                    return {"ok": False, "cancel": False, "lease_until": None}
                cancel = bool(row["cancel_requested"])
                if str(row["status"] or "") != "leased":
                    return {"ok": False, "cancel": cancel, "lease_until": None}
                until = _parse_iso_utc(row["lease_until"])
                if until is not None and until < now_dt:
                    return {"ok": False, "cancel": cancel, "lease_until": None}
                lease_until = _iso_utc(now_dt + timedelta(seconds=lease_secs))
                conn.execute(
                    "UPDATE probe_jobs SET lease_until = ?, updated_at = ? WHERE job_id = ? AND status = 'leased'",
                    (lease_until, now_iso, jid),
                )
                return {"ok": True, "cancel": cancel, "lease_until": lease_until}
            finally:
                conn.close()

    def request_cancel(self, job_id: str, *, now: datetime | None = None) -> bool:
        """管理端请求取消：queued 直接置 cancelled；leased 置 cancel_requested 等探针回传/过期回收。"""
        jid = str(job_id or "").strip()
        if not jid:
            return False
        now_iso = _iso_utc(now or _utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT status FROM probe_jobs WHERE job_id = ?", (jid,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False
                status = str(row["status"] or "")
                if status == "queued":
                    conn.execute(
                        "UPDATE probe_jobs SET status = 'cancelled', cancel_requested = 1, updated_at = ? WHERE job_id = ?",
                        (now_iso, jid),
                    )
                    conn.execute("COMMIT")
                    return True
                if status == "leased":
                    conn.execute(
                        "UPDATE probe_jobs SET cancel_requested = 1, updated_at = ? WHERE job_id = ?",
                        (now_iso, jid),
                    )
                    conn.execute("COMMIT")
                    return True
                conn.execute("ROLLBACK")
                return False
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def complete_job(
        self,
        job_id: str,
        *,
        status: str,
        result: dict | None = None,
        error: str = "",
        result_hash: str = "",
        now: datetime | None = None,
    ) -> bool:
        """写任务终态（succeeded / failed / cancelled）与结果、错误、结果哈希；job 不存在返回 False。"""
        jid = str(job_id or "").strip()
        clean = str(status or "").strip().lower()
        if clean not in ("succeeded", "failed", "cancelled"):
            raise ValueError(f"非法任务终态：{status!r}")
        if not jid:
            return False
        result_json = json.dumps(result, ensure_ascii=False) if result is not None else None
        now_iso = _iso_utc(now or _utc_now())
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    UPDATE probe_jobs
                    SET status = ?, result_json = ?, error = ?, result_hash = ?,
                        lease_until = NULL, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        clean,
                        result_json,
                        str(error or "")[:2000],
                        str(result_hash or "")[:128],
                        now_iso,
                        jid,
                    ),
                )
                return cur.rowcount > 0
            finally:
                conn.close()
