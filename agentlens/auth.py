"""AgentLens 审计台账号与会话管理（纯标准库 SQLite + scrypt + 服务端 Session）。

提供用户注册/审核/角色管理、密码哈希校验与服务端会话生命周期管理。
默认数据库位于项目根目录 `.local/auth.db`（已加入 .gitignore，绝不入库）。

CLI 初始化管理员示例：
    .venv/bin/python -m agentlens.auth create-admin --username admin --display-name 管理员
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import re
import secrets
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROLES = ("viewer", "reviewer", "admin")
ROLE_LEVEL: dict[str, int] = {"viewer": 1, "reviewer": 2, "admin": 3}
STATUSES = ("pending", "active", "disabled")
SESSION_TTL_SECONDS = 7 * 24 * 3600
USERNAME_RE = re.compile(r"^[a-z0-9._-]{2,32}$")
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


class AuthError(Exception):
    """带 HTTP 状态码的认证/鉴权业务错误。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def normalize_username(raw: Any) -> str:
    username = str(raw or "").strip().lower()
    if not USERNAME_RE.match(username):
        raise AuthError("用户名只能包含小写字母、数字和 . _ -，长度 2~32 位", 400)
    return username


def normalize_display_name(raw: Any) -> str:
    name = str(raw or "").strip()
    if not name or len(name) > 40:
        raise AuthError("显示名不能为空且最长 40 个字符", 400)
    return name


def validate_password(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AuthError("密码必须是字符串", 400)
    if len(raw) < MIN_PASSWORD_LEN or len(raw) > MAX_PASSWORD_LEN:
        raise AuthError(f"密码长度需为 {MIN_PASSWORD_LEN}~{MAX_PASSWORD_LEN} 位", 400)
    return raw


def validate_role(raw: Any) -> str:
    role = str(raw or "").strip().lower()
    if role not in ROLE_LEVEL:
        raise AuthError(f"角色必须是 {' / '.join(ROLES)}", 400)
    return role


def hash_password(password: str) -> str:
    pw = validate_password(password)
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        pw.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if not isinstance(password, str) or not stored:
        return False
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
    return hmac.compare_digest(dk, expected)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def role_satisfies(role: str, min_role: str) -> bool:
    return ROLE_LEVEL.get(role, 0) >= ROLE_LEVEL[min_role]


def _row_to_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"],
        "status": row["status"],
        "must_change_password": bool(row["must_change_password"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "approved_by": row["approved_by"],
        "approved_at": row["approved_at"],
    }


class AuthStore:
    """线程安全的 SQLite 账号与会话存储。"""

    def __init__(self, db_path: Path, session_ttl: int = SESSION_TTL_SECONDS) -> None:
        self.db_path = Path(db_path)
        self.session_ttl = int(session_ttl)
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
                    CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT UNIQUE NOT NULL,
                        display_name TEXT NOT NULL,
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL CHECK (role IN ('viewer', 'reviewer', 'admin')),
                        status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'disabled')),
                        must_change_password INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        approved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                        approved_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS sessions (
                        token_hash TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
                    CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions(expires_at);
                    """
                )
            finally:
                conn.close()

    def needs_setup(self) -> bool:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
                return int(row["cnt"]) == 0
            finally:
                conn.close()

    def pending_count(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE status = 'pending'").fetchone()
                return int(row["cnt"])
            finally:
                conn.close()

    def register(self, username: str, display_name: str, password: str) -> dict[str, Any]:
        """自助注册：数据库为空时首个账号自动成为活跃 admin，后续均为 pending viewer。"""
        uname = normalize_username(username)
        dname = normalize_display_name(display_name)
        pw_hash = hash_password(password)
        now = _iso_utc(_utc_now())

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cnt = int(conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"])
                role = "admin" if cnt == 0 else "viewer"
                status = "active" if cnt == 0 else "pending"
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO users (username, display_name, password_hash, role, status, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (uname, dname, pw_hash, role, status, now, now),
                    )
                except sqlite3.IntegrityError as exc:
                    conn.execute("ROLLBACK")
                    raise AuthError(f"用户名「{uname}」已被占用", 409) from exc
                row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def create_admin(self, username: str, display_name: str, password: str) -> dict[str, Any]:
        """CLI 辅助：直接创建一个活跃管理员账号。"""
        uname = normalize_username(username)
        dname = normalize_display_name(display_name)
        pw_hash = hash_password(password)
        now = _iso_utc(_utc_now())

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO users (username, display_name, password_hash, role, status, created_at, updated_at)
                        VALUES (?, ?, ?, 'admin', 'active', ?, ?)
                        """,
                        (uname, dname, pw_hash, now, now),
                    )
                except sqlite3.IntegrityError as exc:
                    conn.execute("ROLLBACK")
                    raise AuthError(f"用户名「{uname}」已存在", 409) from exc
                row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def authenticate(self, username: str, password: str) -> dict[str, Any]:
        uname = str(username or "").strip().lower()
        if not uname or not isinstance(password, str) or not password:
            raise AuthError("用户名和密码不能为空", 400)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
                if row is None or not verify_password(password, row["password_hash"]):
                    raise AuthError("用户名或密码错误", 401)
                if row["status"] == "pending":
                    raise AuthError("账号正在等待管理员审核，通过后方可登录", 403)
                if row["status"] == "disabled":
                    raise AuthError("账号已被禁用，请联系管理员", 403)
                return _row_to_user(row)
            finally:
                conn.close()

    def create_session(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        token_hash = hash_session_token(token)
        now = _utc_now()
        now_iso = _iso_utc(now)
        exp_iso = _iso_utc(now + timedelta(seconds=self.session_ttl))

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_iso,))
                conn.execute(
                    "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                    (token_hash, int(user_id), now_iso, exp_iso),
                )
                conn.execute("COMMIT")
                return token
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_user_by_session(self, token: str | None) -> dict[str, Any] | None:
        if not token or not isinstance(token, str):
            return None
        token_hash = hash_session_token(token)
        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT u.*, s.expires_at AS session_expires_at
                    FROM sessions s
                    JOIN users u ON u.id = s.user_id
                    WHERE s.token_hash = ?
                    """,
                    (token_hash,),
                ).fetchone()
                if row is None:
                    return None
                if _parse_iso_utc(row["session_expires_at"]) <= now:
                    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
                    return None
                if row["status"] != "active":
                    return None
                return _row_to_user(row)
            finally:
                conn.close()

    def delete_session(self, token: str | None) -> None:
        if not token:
            return
        token_hash = hash_session_token(token)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            finally:
                conn.close()

    def revoke_user_sessions(self, user_id: int, keep_token: str | None = None) -> None:
        with self._lock:
            conn = self._connect()
            try:
                if keep_token:
                    conn.execute(
                        "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                        (int(user_id), hash_session_token(keep_token)),
                    )
                else:
                    conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
            finally:
                conn.close()

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                return _row_to_user(row) if row is not None else None
            finally:
                conn.close()

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM users
                    ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, id ASC
                    """
                ).fetchall()
                return [_row_to_user(r) for r in rows]
            finally:
                conn.close()

    def _ensure_not_last_active_admin(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        if row["role"] == "admin" and row["status"] == "active":
            cnt = int(
                conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND status = 'active'"
                ).fetchone()["cnt"]
            )
            if cnt <= 1:
                raise AuthError("至少需要保留一个启用状态的管理员，不能禁用或降权最后一个管理员", 400)

    def approve_user(self, user_id: int, role: str, approver_id: int) -> dict[str, Any]:
        target_role = validate_role(role)
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404)
                if row["status"] != "pending":
                    raise AuthError("该用户不是待审核状态", 400)
                conn.execute(
                    """
                    UPDATE users
                    SET status = 'active', role = ?, approved_by = ?, approved_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (target_role, int(approver_id), now, now, int(user_id)),
                )
                updated = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def reject_user(self, user_id: int) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404)
                if row["status"] != "pending":
                    raise AuthError("只能拒绝待审核状态的申请", 400)
                conn.execute("DELETE FROM users WHERE id = ?", (int(user_id),))
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_role(self, user_id: int, role: str) -> dict[str, Any]:
        target_role = validate_role(role)
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404)
                if row["status"] == "pending":
                    raise AuthError("待审核用户请先通过审核并指定角色", 400)
                if target_role != "admin":
                    self._ensure_not_last_active_admin(conn, row)
                conn.execute(
                    "UPDATE users SET role = ?, updated_at = ? WHERE id = ?",
                    (target_role, now, int(user_id)),
                )
                updated = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_status(self, user_id: int, status: str) -> dict[str, Any]:
        target_status = str(status or "").strip().lower()
        if target_status not in ("active", "disabled"):
            raise AuthError("状态只能设为 active 或 disabled", 400)
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404)
                if row["status"] == "pending":
                    raise AuthError("待审核用户请使用审核通过或拒绝操作", 400)
                if target_status == "disabled":
                    self._ensure_not_last_active_admin(conn, row)
                conn.execute(
                    "UPDATE users SET status = ?, updated_at = ? WHERE id = ?",
                    (target_status, now, int(user_id)),
                )
                if target_status == "disabled":
                    conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
                updated = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def reset_password(self, user_id: int, new_password: str) -> dict[str, Any]:
        pw_hash = hash_password(new_password)
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404)
                conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = 1, updated_at = ? WHERE id = ?",
                    (pw_hash, now, int(user_id)),
                )
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
                updated = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def change_password(
        self,
        user_id: int,
        old_password: str,
        new_password: str,
        keep_token: str | None = None,
    ) -> dict[str, Any]:
        pw_hash = hash_password(new_password)
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404)
                if not verify_password(old_password, row["password_hash"]):
                    raise AuthError("当前密码不正确", 400)
                conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = 0, updated_at = ? WHERE id = ?",
                    (pw_hash, now, int(user_id)),
                )
                if keep_token:
                    conn.execute(
                        "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                        (int(user_id), hash_session_token(keep_token)),
                    )
                else:
                    conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
                updated = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()


def main(argv: list[str] | None = None) -> int:
    from .paths import data_dir

    root = data_dir()
    parser = argparse.ArgumentParser(description="AgentLens 账号管理工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_admin = sub.add_parser("create-admin", help="创建一个活跃的管理员账号")
    p_admin.add_argument("--db", type=Path, default=root / ".local" / "auth.db", help="账号库路径")
    p_admin.add_argument("--username", required=True, help="登录用户名")
    p_admin.add_argument("--display-name", required=True, help="展示姓名")
    p_admin.add_argument("--password", default="", help="初始密码（不传则交互输入）")

    args = parser.parse_args(argv)
    if args.cmd == "create-admin":
        password = args.password or getpass.getpass("管理员密码（至少 8 位）: ")
        store = AuthStore(args.db)
        try:
            user = store.create_admin(args.username, args.display_name, password)
        except AuthError as exc:
            print(f"创建失败：{exc}", file=sys.stderr)
            return 2
        print(f"已创建管理员：{user['display_name']} (@{user['username']}) → {args.db}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
