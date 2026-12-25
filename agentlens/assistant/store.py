"""AI 助手 SQLite 持久化存储（会话、消息、待确认操作提案）。

遵循 `agentlens/auth.py` 规范：
- `threading.RLock` + WAL + 外键约束 + `safe_chmod(0o600)`
- 严格 `user_id` 隔离
- `claim_action_for_execution()` 在 `BEGIN IMMEDIATE` 事务内原子抢占，杜绝双击并发执行
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from ..auth import role_satisfies
from ..paths import DATA_DIR, safe_chmod

DEFAULT_ASSISTANT_DB_PATH: Path = DATA_DIR / ".local" / "assistant.db"
ACTION_TTL_SECONDS = 30 * 60
ACTION_STATUSES = ("pending", "executing", "executed", "failed", "rejected", "expired")
DEFAULT_SESSION_TITLE = "新对话"


class AssistantStoreError(Exception):
    """带 HTTP 状态码的存储/状态机错误。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> datetime:
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))


def _uid(user_id: Any) -> str:
    text = str(user_id if user_id is not None else "").strip()
    if not text:
        raise AssistantStoreError("缺少 user_id", 400)
    return text


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _row_to_session(row: sqlite3.Row, pending_action_count: int = 0) -> dict[str, Any]:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "title": row["title"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "pending_action_count": int(pending_action_count),
    }


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "role": row["role"],
        "content": row["content"],
        "tool_events": _json_loads(row["tool_events_json"], []),
        "action_ids": _json_loads(row["action_ids_json"], []),
        "created_at": row["created_at"],
    }


def _row_to_action(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "user_id": row["user_id"],
        "action_type": row["action_type"],
        "title": row["title"],
        "summary": row["summary"],
        "preview": _json_loads(row["preview_json"], {}),
        "payload": _json_loads(row["payload_json"], {}),
        "required_role": row["required_role"],
        "status": row["status"],
        "result": _json_loads(row["result_json"], None),
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "resolved_at": row["resolved_at"],
        "resolved_by": row["resolved_by"],
    }


class AssistantStore:
    """线程安全的 AI 助手 SQLite 存储。"""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        action_ttl_seconds: int = ACTION_TTL_SECONDS,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_ASSISTANT_DB_PATH
        self.action_ttl_seconds = max(1, int(action_ttl_seconds))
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
                    CREATE TABLE IF NOT EXISTS assistant_sessions (
                        id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_assistant_sessions_user_updated
                        ON assistant_sessions(user_id, updated_at DESC);

                    CREATE TABLE IF NOT EXISTS assistant_messages (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL REFERENCES assistant_sessions(id) ON DELETE CASCADE,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        tool_events_json TEXT NOT NULL DEFAULT '[]',
                        action_ids_json TEXT NOT NULL DEFAULT '[]',
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_assistant_messages_session_created
                        ON assistant_messages(session_id, created_at ASC);

                    CREATE TABLE IF NOT EXISTS assistant_pending_actions (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL REFERENCES assistant_sessions(id) ON DELETE CASCADE,
                        user_id TEXT NOT NULL,
                        action_type TEXT NOT NULL,
                        title TEXT NOT NULL,
                        summary TEXT NOT NULL,
                        preview_json TEXT NOT NULL DEFAULT '{}',
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        required_role TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('pending', 'executing', 'executed', 'failed', 'rejected', 'expired')),
                        result_json TEXT,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        resolved_at TEXT,
                        resolved_by TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_assistant_actions_session
                        ON assistant_pending_actions(session_id, created_at ASC);
                    CREATE INDEX IF NOT EXISTS idx_assistant_actions_user_status
                        ON assistant_pending_actions(user_id, status);
                    """
                )
            finally:
                conn.close()
            safe_chmod(self.db_path, 0o600)

    def _expire_stale_locked(self, conn: sqlite3.Connection, *, session_id: str | None = None) -> None:
        now_iso = _iso_utc(_utc_now())
        if session_id is not None:
            conn.execute(
                """
                UPDATE assistant_pending_actions
                SET status = 'expired', resolved_at = ?
                WHERE session_id = ? AND status = 'pending' AND expires_at <= ?
                """,
                (now_iso, session_id, now_iso),
            )
        else:
            conn.execute(
                """
                UPDATE assistant_pending_actions
                SET status = 'expired', resolved_at = ?
                WHERE status = 'pending' AND expires_at <= ?
                """,
                (now_iso, now_iso),
            )

    def _require_session_owner(self, conn: sqlite3.Connection, session_id: str, owner_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM assistant_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None or str(row["user_id"]) != owner_id:
            raise AssistantStoreError("会话不存在或无权访问", 404)
        return row

    # -- 会话 CRUD --------------------------------------------------

    def create_session(self, user_id: Any, title: str = DEFAULT_SESSION_TITLE) -> dict[str, Any]:
        owner = _uid(user_id)
        sid = f"sess_{secrets.token_hex(8)}"
        clean_title = (str(title or "").strip() or DEFAULT_SESSION_TITLE)[:80]
        now_iso = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO assistant_sessions (id, user_id, title, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (sid, owner, clean_title, now_iso, now_iso),
                )
                row = conn.execute("SELECT * FROM assistant_sessions WHERE id = ?", (sid,)).fetchone()
                return _row_to_session(row, pending_action_count=0)
            finally:
                conn.close()

    def list_sessions(self, user_id: Any, *, limit: int = 50) -> list[dict[str, Any]]:
        owner = _uid(user_id)
        with self._lock:
            conn = self._connect()
            try:
                self._expire_stale_locked(conn)
                rows = conn.execute(
                    """
                    SELECT s.*,
                        (SELECT COUNT(*) FROM assistant_pending_actions a
                         WHERE a.session_id = s.id AND a.user_id = s.user_id AND a.status = 'pending')
                        AS pending_cnt
                    FROM assistant_sessions s
                    WHERE s.user_id = ?
                    ORDER BY s.updated_at DESC, s.rowid DESC
                    LIMIT ?
                    """,
                    (owner, max(1, int(limit))),
                ).fetchall()
                return [_row_to_session(r, pending_action_count=r["pending_cnt"]) for r in rows]
            finally:
                conn.close()

    def get_session(self, session_id: str, user_id: Any) -> dict[str, Any] | None:
        owner = _uid(user_id)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM assistant_sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if row is None or str(row["user_id"]) != owner:
                    return None
                self._expire_stale_locked(conn, session_id=session_id)
                pending_cnt = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM assistant_pending_actions
                        WHERE session_id = ? AND user_id = ? AND status = 'pending'
                        """,
                        (session_id, owner),
                    ).fetchone()["cnt"]
                )
                return _row_to_session(row, pending_action_count=pending_cnt)
            finally:
                conn.close()

    def get_session_detail(self, session_id: str, user_id: Any) -> dict[str, Any] | None:
        owner = _uid(user_id)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM assistant_sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if row is None or str(row["user_id"]) != owner:
                    return None
                self._expire_stale_locked(conn, session_id=session_id)
                msg_rows = conn.execute(
                    """
                    SELECT * FROM assistant_messages
                    WHERE session_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (session_id,),
                ).fetchall()
                act_rows = conn.execute(
                    """
                    SELECT * FROM assistant_pending_actions
                    WHERE session_id = ? AND user_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (session_id, owner),
                ).fetchall()
                actions = [_row_to_action(a) for a in act_rows]
                pending_cnt = sum(1 for a in actions if a["status"] == "pending")
                return {
                    **_row_to_session(row, pending_action_count=pending_cnt),
                    "messages": [_row_to_message(m) for m in msg_rows],
                    "actions": actions,
                }
            finally:
                conn.close()

    def update_session_title(self, session_id: str, user_id: Any, title: str) -> dict[str, Any] | None:
        owner = _uid(user_id)
        clean_title = (str(title or "").strip() or DEFAULT_SESSION_TITLE)[:80]
        now_iso = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM assistant_sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if row is None or str(row["user_id"]) != owner:
                    return None
                conn.execute(
                    "UPDATE assistant_sessions SET title = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                    (clean_title, now_iso, session_id, owner),
                )
                updated = conn.execute("SELECT * FROM assistant_sessions WHERE id = ?", (session_id,)).fetchone()
                return _row_to_session(updated)
            finally:
                conn.close()

    def delete_session(self, session_id: str, user_id: Any) -> bool:
        owner = _uid(user_id)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "DELETE FROM assistant_sessions WHERE id = ? AND user_id = ?",
                    (session_id, owner),
                )
                return cur.rowcount > 0
            finally:
                conn.close()

    # -- 消息读写 --------------------------------------------------

    def append_message(
        self,
        session_id: str,
        user_id: Any,
        role: str,
        content: str,
        *,
        tool_events: list[dict[str, Any]] | None = None,
        action_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        owner = _uid(user_id)
        mid = f"msg_{secrets.token_hex(8)}"
        now_iso = _iso_utc(_utc_now())
        t_json = json.dumps(list(tool_events or ()), ensure_ascii=False)
        a_json = json.dumps(list(action_ids or ()), ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._require_session_owner(conn, session_id, owner)
                conn.execute(
                    """
                    INSERT INTO assistant_messages (
                        id, session_id, role, content, tool_events_json, action_ids_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (mid, session_id, str(role), str(content), t_json, a_json, now_iso),
                )
                conn.execute(
                    "UPDATE assistant_sessions SET updated_at = ? WHERE id = ? AND user_id = ?",
                    (now_iso, session_id, owner),
                )
                row = conn.execute("SELECT * FROM assistant_messages WHERE id = ?", (mid,)).fetchone()
                conn.execute("COMMIT")
                return _row_to_message(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_messages(self, session_id: str, user_id: Any) -> list[dict[str, Any]]:
        owner = _uid(user_id)
        with self._lock:
            conn = self._connect()
            try:
                self._require_session_owner(conn, session_id, owner)
                rows = conn.execute(
                    """
                    SELECT * FROM assistant_messages
                    WHERE session_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (session_id,),
                ).fetchall()
                return [_row_to_message(r) for r in rows]
            finally:
                conn.close()

    # -- 待确认操作状态机 --------------------------------------------

    def create_action(
        self,
        session_id: str,
        user_id: Any,
        *,
        action_type: str,
        title: str,
        summary: str,
        preview: dict[str, Any],
        payload: dict[str, Any],
        required_role: str,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        owner = _uid(user_id)
        aid = f"act_{secrets.token_hex(8)}"
        now = _utc_now()
        ttl = self.action_ttl_seconds if ttl_seconds is None else max(1, int(ttl_seconds))
        now_iso = _iso_utc(now)
        exp_iso = _iso_utc(now + timedelta(seconds=ttl))
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._require_session_owner(conn, session_id, owner)
                conn.execute(
                    """
                    INSERT INTO assistant_pending_actions (
                        id, session_id, user_id, action_type, title, summary,
                        preview_json, payload_json, required_role, status,
                        created_at, expires_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        aid,
                        session_id,
                        owner,
                        str(action_type),
                        str(title),
                        str(summary),
                        json.dumps(preview, ensure_ascii=False),
                        json.dumps(payload, ensure_ascii=False),
                        str(required_role),
                        now_iso,
                        exp_iso,
                    ),
                )
                row = conn.execute("SELECT * FROM assistant_pending_actions WHERE id = ?", (aid,)).fetchone()
                conn.execute("COMMIT")
                return _row_to_action(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_action(self, action_id: str, user_id: Any) -> dict[str, Any] | None:
        owner = _uid(user_id)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM assistant_pending_actions WHERE id = ?",
                    (action_id,),
                ).fetchone()
                if row is None or str(row["user_id"]) != owner:
                    return None
                if row["status"] == "pending" and _parse_iso_utc(row["expires_at"]) <= _utc_now():
                    now_iso = _iso_utc(_utc_now())
                    conn.execute(
                        """
                        UPDATE assistant_pending_actions
                        SET status = 'expired', resolved_at = ?
                        WHERE id = ? AND status = 'pending'
                        """,
                        (now_iso, action_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM assistant_pending_actions WHERE id = ?",
                        (action_id,),
                    ).fetchone()
                return _row_to_action(row)
            finally:
                conn.close()

    def list_actions(self, session_id: str, user_id: Any) -> list[dict[str, Any]]:
        owner = _uid(user_id)
        with self._lock:
            conn = self._connect()
            try:
                self._require_session_owner(conn, session_id, owner)
                self._expire_stale_locked(conn, session_id=session_id)
                rows = conn.execute(
                    """
                    SELECT * FROM assistant_pending_actions
                    WHERE session_id = ? AND user_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (session_id, owner),
                ).fetchall()
                return [_row_to_action(r) for r in rows]
            finally:
                conn.close()

    def claim_action_for_execution(
        self,
        action_id: str,
        user_id: Any,
        *,
        actor_role: str | None = None,
    ) -> dict[str, Any]:
        """原子将提案从 `pending` 置为 `executing`，防止双击并发执行。"""
        owner = _uid(user_id)
        now = _utc_now()
        now_iso = _iso_utc(now)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM assistant_pending_actions WHERE id = ?",
                    (action_id,),
                ).fetchone()
                if row is None or str(row["user_id"]) != owner:
                    conn.execute("ROLLBACK")
                    raise AssistantStoreError("操作提案不存在或无权访问", 404)
                if actor_role is not None and not role_satisfies(actor_role, row["required_role"]):
                    conn.execute("ROLLBACK")
                    raise AssistantStoreError(f"需要 {row['required_role']} 及以上角色方可确认此操作", 403)
                if row["status"] == "pending" and _parse_iso_utc(row["expires_at"]) <= now:
                    conn.execute(
                        """
                        UPDATE assistant_pending_actions
                        SET status = 'expired', resolved_at = ?
                        WHERE id = ? AND status = 'pending'
                        """,
                        (now_iso, action_id),
                    )
                    conn.execute("COMMIT")
                    raise AssistantStoreError("操作提案已过期，请让助手重新生成", 409)
                if row["status"] == "executing":
                    conn.execute("ROLLBACK")
                    raise AssistantStoreError("操作正在执行中，请勿重复提交", 409)
                if row["status"] != "pending":
                    conn.execute("ROLLBACK")
                    raise AssistantStoreError(f"操作提案当前状态为 {row['status']}，无法执行", 409)

                cur = conn.execute(
                    """
                    UPDATE assistant_pending_actions
                    SET status = 'executing'
                    WHERE id = ? AND user_id = ? AND status = 'pending' AND expires_at > ?
                    """,
                    (action_id, owner, now_iso),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise AssistantStoreError("操作提案状态已变更，请刷新后重试", 409)
                updated = conn.execute(
                    "SELECT * FROM assistant_pending_actions WHERE id = ?",
                    (action_id,),
                ).fetchone()
                conn.execute("COMMIT")
                return _row_to_action(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def finish_action(
        self,
        action_id: str,
        user_id: Any,
        *,
        status: Literal["executed", "failed"],
        result: dict[str, Any] | None = None,
        resolved_by: str = "",
    ) -> dict[str, Any]:
        if status not in ("executed", "failed"):
            raise AssistantStoreError(f"非法终态：{status}", 400)
        owner = _uid(user_id)
        now_iso = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM assistant_pending_actions WHERE id = ?",
                    (action_id,),
                ).fetchone()
                if row is None or str(row["user_id"]) != owner:
                    conn.execute("ROLLBACK")
                    raise AssistantStoreError("操作提案不存在或无权访问", 404)
                conn.execute(
                    """
                    UPDATE assistant_pending_actions
                    SET status = ?, result_json = ?, resolved_at = ?, resolved_by = ?
                    WHERE id = ? AND user_id = ?
                    """,
                    (
                        status,
                        json.dumps(result if result is not None else {}, ensure_ascii=False),
                        now_iso,
                        str(resolved_by or ""),
                        action_id,
                        owner,
                    ),
                )
                updated = conn.execute(
                    "SELECT * FROM assistant_pending_actions WHERE id = ?",
                    (action_id,),
                ).fetchone()
                conn.execute("COMMIT")
                return _row_to_action(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def reject_action(
        self,
        action_id: str,
        user_id: Any,
        *,
        resolved_by: str = "",
    ) -> dict[str, Any]:
        owner = _uid(user_id)
        now = _utc_now()
        now_iso = _iso_utc(now)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM assistant_pending_actions WHERE id = ?",
                    (action_id,),
                ).fetchone()
                if row is None or str(row["user_id"]) != owner:
                    conn.execute("ROLLBACK")
                    raise AssistantStoreError("操作提案不存在或无权访问", 404)
                if row["status"] == "pending" and _parse_iso_utc(row["expires_at"]) <= now:
                    conn.execute(
                        """
                        UPDATE assistant_pending_actions
                        SET status = 'expired', resolved_at = ?
                        WHERE id = ? AND status = 'pending'
                        """,
                        (now_iso, action_id),
                    )
                    conn.execute("COMMIT")
                    raise AssistantStoreError("操作提案已过期", 409)
                if row["status"] != "pending":
                    conn.execute("ROLLBACK")
                    raise AssistantStoreError(f"操作提案当前状态为 {row['status']}，无法取消", 409)
                conn.execute(
                    """
                    UPDATE assistant_pending_actions
                    SET status = 'rejected', resolved_at = ?, resolved_by = ?
                    WHERE id = ? AND user_id = ? AND status = 'pending'
                    """,
                    (now_iso, str(resolved_by or ""), action_id, owner),
                )
                updated = conn.execute(
                    "SELECT * FROM assistant_pending_actions WHERE id = ?",
                    (action_id,),
                ).fetchone()
                conn.execute("COMMIT")
                return _row_to_action(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
