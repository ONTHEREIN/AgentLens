"""会话封禁、主体隔离、滑动窗口升级与解封审计存储（纯标准库 sqlite3，WAL + RLock）。

默认数据库位于 `.local/enforcement.db`，维护四张核心表：
- `session_blocks`：按 `session_id` 封禁会话；
- `actor_quarantines`：按 `actor_id` / `token_id` 隔离主体；
- `escalation_events`：记录滑动窗口内的连续策略触发，达到阈值自动升级为 `quarantine`；
- `enforcement_audit_log`：记录所有封禁、隔离、升级与管理员解封操作。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..paths import safe_chmod


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _is_expired(expires_at: str | None, now: datetime) -> bool:
    if not expires_at:
        return False
    try:
        return _parse_iso_utc(expires_at) <= now
    except ValueError:
        return False


def _row_to_session_block(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "session_id": row["session_id"],
        "agent_id": row["agent_id"],
        "actor_id": row["actor_id"],
        "policy_id": row["policy_id"],
        "policy_version": int(row["policy_version"]),
        "reason": row["reason"],
        "status": row["status"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "unblocked_at": row["unblocked_at"],
        "unblocked_by": row["unblocked_by"],
    }


def _row_to_actor_quarantine(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "actor_id": row["actor_id"],
        "token_id": row["token_id"],
        "policy_id": row["policy_id"],
        "policy_version": int(row["policy_version"]),
        "reason": row["reason"],
        "status": row["status"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "released_at": row["released_at"],
        "released_by": row["released_by"],
    }


def _row_to_audit_log(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "action": row["action"],
        "target_type": row["target_type"],
        "target_id": row["target_id"],
        "operator": row["operator"],
        "reason": row["reason"],
        "created_at": row["created_at"],
    }


class EnforcementStore:
    """线程安全的会话封禁、主体隔离与升级计数存储。"""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS session_blocks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        agent_id TEXT NOT NULL DEFAULT '',
                        actor_id TEXT NOT NULL DEFAULT '',
                        policy_id TEXT NOT NULL DEFAULT '',
                        policy_version INTEGER NOT NULL DEFAULT 1,
                        reason TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'blocked',
                        created_at TEXT NOT NULL,
                        expires_at TEXT,
                        unblocked_at TEXT,
                        unblocked_by TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_session_blocks_sid_status
                        ON session_blocks(session_id, status);

                    CREATE TABLE IF NOT EXISTS actor_quarantines (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        actor_id TEXT NOT NULL,
                        token_id TEXT NOT NULL DEFAULT '',
                        policy_id TEXT NOT NULL DEFAULT '',
                        policy_version INTEGER NOT NULL DEFAULT 1,
                        reason TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'quarantined',
                        created_at TEXT NOT NULL,
                        expires_at TEXT,
                        released_at TEXT,
                        released_by TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_actor_quarantines_actor_status
                        ON actor_quarantines(actor_id, status);
                    CREATE INDEX IF NOT EXISTS idx_actor_quarantines_token_status
                        ON actor_quarantines(token_id, status);

                    CREATE TABLE IF NOT EXISTS escalation_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        actor_id TEXT NOT NULL,
                        policy_id TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_escalation_actor_policy_time
                        ON escalation_events(actor_id, policy_id, created_at);

                    CREATE TABLE IF NOT EXISTS enforcement_audit_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        action TEXT NOT NULL,
                        target_type TEXT NOT NULL,
                        target_id TEXT NOT NULL,
                        operator TEXT NOT NULL,
                        reason TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    """
                )
            finally:
                conn.close()
            safe_chmod(self.db_path, 0o600)

    def _write_audit_locked(
        self,
        conn: sqlite3.Connection,
        *,
        action: str,
        target_type: str,
        target_id: str,
        operator: str,
        reason: str,
        created_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO enforcement_audit_log
                (action, target_type, target_id, operator, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (action, target_type, target_id, operator, reason, created_at),
        )

    def _resolve_expires_at(
        self,
        *,
        now: datetime,
        ttl_seconds: int | None = None,
        expires_at: str | None = None,
    ) -> str | None:
        if expires_at is not None:
            return expires_at
        if ttl_seconds is not None:
            return _iso_utc(now + timedelta(seconds=max(1, int(ttl_seconds))))
        return None

    def get_active_session_block(
        self,
        session_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """返回指定会话当前生效的封禁记录；若未封禁或已过期则返回 `None`。"""
        sid = str(session_id or "").strip()
        if not sid:
            return None
        current = now or _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM session_blocks
                    WHERE session_id = ? AND status = 'blocked'
                    ORDER BY id DESC
                    """,
                    (sid,),
                ).fetchall()
            finally:
                conn.close()
        for row in rows:
            if not _is_expired(row["expires_at"], current):
                return _row_to_session_block(row)
        return None

    def is_session_blocked(self, session_id: str, *, now: datetime | None = None) -> bool:
        return self.get_active_session_block(session_id, now=now) is not None

    def get_active_actor_quarantine(
        self,
        actor_id: str = "",
        *,
        token_id: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """返回指定主体（或 Token）当前生效的隔离记录；若未隔离或已过期则返回 `None`。"""
        aid = str(actor_id or "").strip()
        tid = str(token_id or "").strip()
        if not aid and not tid:
            return None
        current = now or _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                clauses: list[str] = []
                params: list[str] = []
                if aid:
                    clauses.append("(actor_id != '' AND actor_id = ?)")
                    params.append(aid)
                if tid:
                    clauses.append("(token_id != '' AND token_id = ?)")
                    params.append(tid)
                where_match = " OR ".join(clauses)
                rows = conn.execute(
                    f"""
                    SELECT * FROM actor_quarantines
                    WHERE ({where_match}) AND status = 'quarantined'
                    ORDER BY id DESC
                    """,
                    params,
                ).fetchall()
            finally:
                conn.close()
        for row in rows:
            if not _is_expired(row["expires_at"], current):
                return _row_to_actor_quarantine(row)
        return None

    def is_actor_quarantined(
        self,
        actor_id: str = "",
        *,
        token_id: str = "",
        now: datetime | None = None,
    ) -> bool:
        return self.get_active_actor_quarantine(actor_id, token_id=token_id, now=now) is not None

    def block_session(
        self,
        session_id: str,
        *,
        agent_id: str = "",
        actor_id: str = "",
        policy_id: str = "",
        policy_version: int = 1,
        reason: str = "",
        ttl_seconds: int | None = None,
        expires_at: str | None = None,
        operator: str = "system",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """封禁指定会话并写入审计日志。"""
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        current = now or _utc_now()
        created_iso = _iso_utc(current)
        exp_iso = self._resolve_expires_at(now=current, ttl_seconds=ttl_seconds, expires_at=expires_at)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT INTO session_blocks (
                        session_id, agent_id, actor_id, policy_id, policy_version,
                        reason, status, created_at, expires_at, unblocked_at, unblocked_by
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'blocked', ?, ?, NULL, NULL)
                    """,
                    (
                        sid,
                        str(agent_id or ""),
                        str(actor_id or ""),
                        str(policy_id or ""),
                        int(policy_version),
                        str(reason or ""),
                        created_iso,
                        exp_iso,
                    ),
                )
                row_id = int(cur.lastrowid)
                self._write_audit_locked(
                    conn,
                    action="block_session",
                    target_type="session",
                    target_id=sid,
                    operator=str(operator or "system"),
                    reason=str(reason or ""),
                    created_at=created_iso,
                )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM session_blocks WHERE id = ?", (row_id,)).fetchone()
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        assert row is not None
        return _row_to_session_block(row)

    def quarantine_actor(
        self,
        actor_id: str,
        *,
        token_id: str = "",
        policy_id: str = "",
        policy_version: int = 1,
        reason: str = "",
        ttl_seconds: int | None = None,
        expires_at: str | None = None,
        operator: str = "system",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """隔离指定主体（及关联 Token）并写入审计日志。"""
        aid = str(actor_id or "").strip()
        if not aid:
            raise ValueError("actor_id 不能为空")
        current = now or _utc_now()
        created_iso = _iso_utc(current)
        exp_iso = self._resolve_expires_at(now=current, ttl_seconds=ttl_seconds, expires_at=expires_at)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT INTO actor_quarantines (
                        actor_id, token_id, policy_id, policy_version,
                        reason, status, created_at, expires_at, released_at, released_by
                    )
                    VALUES (?, ?, ?, ?, ?, 'quarantined', ?, ?, NULL, NULL)
                    """,
                    (
                        aid,
                        str(token_id or ""),
                        str(policy_id or ""),
                        int(policy_version),
                        str(reason or ""),
                        created_iso,
                        exp_iso,
                    ),
                )
                row_id = int(cur.lastrowid)
                self._write_audit_locked(
                    conn,
                    action="quarantine_actor",
                    target_type="actor",
                    target_id=aid,
                    operator=str(operator or "system"),
                    reason=str(reason or ""),
                    created_at=created_iso,
                )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM actor_quarantines WHERE id = ?", (row_id,)).fetchone()
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        assert row is not None
        return _row_to_actor_quarantine(row)

    def record_escalation_hit(
        self,
        actor_id: str,
        policy_id: str,
        *,
        window_minutes: int = 30,
        threshold: int = 3,
        token_id: str = "",
        policy_version: int = 1,
        reason: str = "",
        escalate_to: str = "quarantine",
        auto_quarantine: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """记录一次策略命中并在滑动窗口内统计次数；达到 `threshold` 时自动升级为 `quarantine`。"""
        aid = str(actor_id or "").strip()
        pid = str(policy_id or "").strip()
        if not aid or not pid:
            raise ValueError("actor_id 与 policy_id 均不能为空")

        win_min = max(1, int(window_minutes))
        thresh = max(1, int(threshold))
        current = now or _utc_now()
        created_iso = _iso_utc(current)
        cutoff_iso = _iso_utc(current - timedelta(minutes=win_min))

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                conn.execute(
                    """
                    INSERT INTO escalation_events (actor_id, policy_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (aid, pid, created_iso),
                )
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM escalation_events
                    WHERE actor_id = ? AND policy_id = ? AND created_at >= ? AND created_at <= ?
                    """,
                    (aid, pid, cutoff_iso, created_iso),
                ).fetchone()
                count = int(row["cnt"]) if row is not None else 0
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

            escalated = count >= thresh
            quarantine_record: dict[str, Any] | None = None
            if escalated and auto_quarantine and escalate_to == "quarantine":
                existing = self.get_active_actor_quarantine(aid, now=current)
                if existing is not None:
                    quarantine_record = existing
                else:
                    esc_reason = (
                        reason
                        or f"策略 {pid} 在 {win_min} 分钟内连续触发 {count} 次（阈值 {thresh}），自动升级隔离"
                    )
                    quarantine_record = self.quarantine_actor(
                        aid,
                        token_id=token_id,
                        policy_id=pid,
                        policy_version=policy_version,
                        reason=esc_reason,
                        operator="escalation",
                        now=current,
                    )

        return {
            "actor_id": aid,
            "policy_id": pid,
            "count": count,
            "threshold": thresh,
            "window_minutes": win_min,
            "escalated": escalated,
            "escalate_to": escalate_to if escalated else None,
            "quarantine": quarantine_record,
        }

    def list_active_blocks(self, *, now: datetime | None = None) -> dict[str, list[dict[str, Any]]]:
        """列出当前所有有效（未解封且未过期）的会话封禁与主体隔离记录。"""
        current = now or _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                session_rows = conn.execute(
                    """
                    SELECT * FROM session_blocks
                    WHERE status = 'blocked'
                    ORDER BY id DESC
                    """
                ).fetchall()
                actor_rows = conn.execute(
                    """
                    SELECT * FROM actor_quarantines
                    WHERE status = 'quarantined'
                    ORDER BY id DESC
                    """
                ).fetchall()
            finally:
                conn.close()

        sessions = [
            _row_to_session_block(r) for r in session_rows if not _is_expired(r["expires_at"], current)
        ]
        actors = [
            _row_to_actor_quarantine(r) for r in actor_rows if not _is_expired(r["expires_at"], current)
        ]
        return {"sessions": sessions, "actors": actors}

    def unblock_session(
        self,
        session_id: str,
        *,
        operator: str = "admin",
        reason: str = "",
        now: datetime | None = None,
    ) -> int:
        """解封指定会话并写入审计日志，返回解封的记录条数。"""
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id 不能为空")
        current = now or _utc_now()
        ts_iso = _iso_utc(current)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    UPDATE session_blocks
                    SET status = 'unblocked', unblocked_at = ?, unblocked_by = ?
                    WHERE session_id = ? AND status = 'blocked'
                    """,
                    (ts_iso, str(operator or "admin"), sid),
                )
                updated = int(cur.rowcount)
                if updated > 0:
                    self._write_audit_locked(
                        conn,
                        action="unblock_session",
                        target_type="session",
                        target_id=sid,
                        operator=str(operator or "admin"),
                        reason=str(reason or ""),
                        created_at=ts_iso,
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return updated

    def quarantine_token(
        self,
        token_id: str,
        *,
        reason: str = "",
        operator: str = "admin",
        expires_in_s: int | None = None,
        policy_id: str = "manual",
        policy_version: int = 1,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """仅隔离单个 token_id（写入 actor_id=''，避免误伤同用户其他设备），并记录审计日志。"""
        tid = str(token_id or "").strip()
        if not tid:
            raise ValueError("token_id 不能为空")
        current = now or _utc_now()
        created_iso = _iso_utc(current)
        exp_iso = self._resolve_expires_at(now=current, ttl_seconds=expires_in_s)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    INSERT INTO actor_quarantines (
                        actor_id, token_id, policy_id, policy_version,
                        reason, status, created_at, expires_at, released_at, released_by
                    )
                    VALUES ('', ?, ?, ?, ?, 'quarantined', ?, ?, NULL, NULL)
                    """,
                    (
                        tid,
                        str(policy_id or "manual"),
                        int(policy_version),
                        str(reason or ""),
                        created_iso,
                        exp_iso,
                    ),
                )
                row_id = int(cur.lastrowid)
                self._write_audit_locked(
                    conn,
                    action="quarantine_token",
                    target_type="token",
                    target_id=tid,
                    operator=str(operator or "admin"),
                    reason=str(reason or ""),
                    created_at=created_iso,
                )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM actor_quarantines WHERE id = ?", (row_id,)).fetchone()
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        assert row is not None
        return _row_to_actor_quarantine(row)

    def release_token_quarantine(
        self,
        token_id: str,
        *,
        operator: str = "admin",
        reason: str = "",
        now: datetime | None = None,
    ) -> int:
        """解除单个 token_id 的隔离记录并写入审计日志，返回解除的记录条数。"""
        tid = str(token_id or "").strip()
        if not tid:
            raise ValueError("token_id 不能为空")
        current = now or _utc_now()
        ts_iso = _iso_utc(current)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    UPDATE actor_quarantines
                    SET status = 'released', released_at = ?, released_by = ?
                    WHERE token_id != '' AND token_id = ? AND status = 'quarantined'
                    """,
                    (ts_iso, str(operator or "admin"), tid),
                )
                updated = int(cur.rowcount)
                if updated > 0:
                    self._write_audit_locked(
                        conn,
                        action="release_token_quarantine",
                        target_type="token",
                        target_id=tid,
                        operator=str(operator or "admin"),
                        reason=str(reason or ""),
                        created_at=ts_iso,
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return updated

    def release_quarantine(
        self,
        actor_id: str,
        *,
        operator: str = "admin",
        reason: str = "",
        now: datetime | None = None,
    ) -> int:
        """解除指定主体隔离并写入审计日志，返回解除的记录条数。"""
        aid = str(actor_id or "").strip()
        if not aid:
            raise ValueError("actor_id 不能为空")
        current = now or _utc_now()
        ts_iso = _iso_utc(current)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN")
                cur = conn.execute(
                    """
                    UPDATE actor_quarantines
                    SET status = 'released', released_at = ?, released_by = ?
                    WHERE actor_id != '' AND actor_id = ? AND status = 'quarantined'
                    """,
                    (ts_iso, str(operator or "admin"), aid),
                )
                updated = int(cur.rowcount)
                if updated > 0:
                    self._write_audit_locked(
                        conn,
                        action="release_quarantine",
                        target_type="actor",
                        target_id=aid,
                        operator=str(operator or "admin"),
                        reason=str(reason or ""),
                        created_at=ts_iso,
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return updated

    def list_audit_logs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """按时间倒序返回封禁/隔离/解封审计日志。"""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM enforcement_audit_log
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
            finally:
                conn.close()
        return [_row_to_audit_log(r) for r in rows]
