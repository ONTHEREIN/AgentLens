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
import json
import re
import secrets
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .paths import safe_chmod

ROLES = ("viewer", "reviewer", "admin")
ROLE_LEVEL: dict[str, int] = {"viewer": 1, "reviewer": 2, "admin": 3}
STATUSES = ("pending", "active", "disabled")
PROBE_TOKEN_SCOPES = ("probe", "proxy", "all")
PROBE_TOKEN_STATUSES = ("active", "quarantined", "revoked")
PROBE_TOKEN_PREFIX = "alp_"
PROBE_ONLINE_WINDOW_SECONDS = 90
PROBE_TOKEN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("last_used_at", "TEXT NOT NULL DEFAULT ''"),
    ("last_seen_at", "TEXT"),
    ("device_id", "TEXT NOT NULL DEFAULT ''"),
    ("hostname", "TEXT NOT NULL DEFAULT ''"),
    ("os_platform", "TEXT NOT NULL DEFAULT ''"),
    ("app_version", "TEXT NOT NULL DEFAULT ''"),
    ("hook_installed", "INTEGER NOT NULL DEFAULT 0"),
    ("watch_running", "INTEGER NOT NULL DEFAULT 0"),
    ("active_sources_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("detected_agents_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("snapshot_synced_at", "TEXT"),
    ("fail_mode", "TEXT NOT NULL DEFAULT 'local-cache'"),
)
SESSION_TTL_SECONDS = 7 * 24 * 3600
LOCAL_RESET_TTL_SECONDS = 10 * 60
LOCAL_RESET_TOKEN_FILENAME = "reset_token.txt"
USERNAME_RE = re.compile(r"^[a-z0-9._-]{2,32}$")
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
MAX_RESET_REASON_LEN = 200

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


def generate_probe_token() -> str:
    """生成独立终端/代理凭证一次性明文（形如 alp_<random>）。"""
    return f"{PROBE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def hash_probe_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def validate_probe_scope(raw: Any) -> str:
    scope = str(raw or "").strip().lower()
    if scope not in PROBE_TOKEN_SCOPES:
        raise AuthError(f"凭证 scope 必须是 {' / '.join(PROBE_TOKEN_SCOPES)}", 400)
    return scope


def normalize_actor_id(raw: Any) -> str:
    actor_id = str(raw or "").strip()
    if not actor_id or len(actor_id) > 128:
        raise AuthError("actor_id 不能为空且最长 128 个字符", 400)
    return actor_id


def _scope_allows(token_scope: str, required_scope: str | None) -> bool:
    if required_scope is None:
        return True
    req = str(required_scope).strip().lower()
    if req not in PROBE_TOKEN_SCOPES:
        return False
    if token_scope == "all":
        return True
    return token_scope == req


def generate_recovery_code() -> str:
    """生成高熵一次性恢复码（形如 AGL-XXXX-XXXX-XXXX，60 bit 熵）。"""
    groups = ["".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(4)) for _ in range(3)]
    return f"AGL-{'-'.join(groups)}"


def normalize_recovery_code(raw: Any) -> str:
    """规范化恢复码输入（忽略大小写、空格与连字符）。"""
    cleaned = re.sub(r"[\s-]+", "", str(raw or "").strip().upper())
    if cleaned.startswith("AGL") and len(cleaned) == 15:
        body = cleaned[3:]
    elif len(cleaned) == 12:
        body = cleaned
    else:
        return ""
    if not all(ch in RECOVERY_ALPHABET for ch in body):
        return ""
    return f"AGL-{body[0:4]}-{body[4:8]}-{body[8:12]}"


def hash_recovery_code(code: str) -> str:
    canonical = normalize_recovery_code(code)
    if not canonical:
        raise AuthError("恢复码格式无效", 400)
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        canonical.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_recovery_code(code: str, stored: str | None) -> bool:
    canonical = normalize_recovery_code(code)
    if not canonical or not stored:
        return False
    return verify_password(canonical, stored)


def generate_local_reset_token() -> str:
    """生成本机一次性重置令牌（形如 AGL-LOCAL-XXXX-XXXX-XXXX，60 bit 熵）。"""
    groups = ["".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(4)) for _ in range(3)]
    return f"AGL-LOCAL-{'-'.join(groups)}"


def normalize_local_reset_token(raw: Any) -> str:
    cleaned = re.sub(r"[\s-]+", "", str(raw or "").strip().upper())
    if cleaned.startswith("AGLLOCAL") and len(cleaned) == 20:
        body = cleaned[8:]
    elif len(cleaned) == 12:
        body = cleaned
    else:
        return ""
    if not all(ch in RECOVERY_ALPHABET for ch in body):
        return ""
    return f"AGL-LOCAL-{body[0:4]}-{body[4:8]}-{body[8:12]}"


def role_satisfies(role: str, min_role: str) -> bool:
    return ROLE_LEVEL.get(role, 0) >= ROLE_LEVEL[min_role]


def _row_to_user(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    rec_hash = row["recovery_code_hash"] if "recovery_code_hash" in keys else None
    rec_at = row["recovery_code_updated_at"] if "recovery_code_updated_at" in keys else None
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"],
        "status": row["status"],
        "must_change_password": bool(row["must_change_password"]),
        "has_recovery_code": bool(rec_hash),
        "recovery_code_updated_at": rec_at,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "approved_by": row["approved_by"],
        "approved_at": row["approved_at"],
    }


def _row_to_reset_request(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"],
        "reason": row["reason"] or "",
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "handled_by": row["handled_by"],
        "handled_at": row["handled_at"],
    }


def _parse_str_list_json(raw: Any) -> list[str]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if isinstance(item, str) or item is not None]


def _is_probe_online(
    status: str,
    last_seen_at: str | None,
    *,
    now: datetime | None = None,
) -> bool:
    if status != "active" or not last_seen_at:
        return False
    try:
        seen_dt = _parse_iso_utc(str(last_seen_at))
    except ValueError:
        return False
    current = now or _utc_now()
    return (current - seen_dt).total_seconds() <= PROBE_ONLINE_WINDOW_SECONDS


def _row_to_probe_token(row: sqlite3.Row) -> dict[str, Any]:
    """返回脱敏后的终端/代理凭证记录（绝不包含 token_hash 或明文）。"""
    keys = set(row.keys())
    status = row["status"]
    last_used_at = row["last_used_at"] if "last_used_at" in keys else ""
    last_seen_at = row["last_seen_at"] if "last_seen_at" in keys else None
    return {
        "token_id": row["token_id"],
        "actor_id": row["actor_id"],
        "label": row["label"] or "",
        "scope": row["scope"],
        "status": status,
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"],
        "quarantine_reason": row["quarantine_reason"] or "",
        "last_used_at": last_used_at or "",
        "last_seen_at": last_seen_at,
        "device_id": (row["device_id"] or "") if "device_id" in keys else "",
        "hostname": (row["hostname"] or "") if "hostname" in keys else "",
        "os_platform": (row["os_platform"] or "") if "os_platform" in keys else "",
        "app_version": (row["app_version"] or "") if "app_version" in keys else "",
        "hook_installed": bool(row["hook_installed"]) if "hook_installed" in keys else False,
        "watch_running": bool(row["watch_running"]) if "watch_running" in keys else False,
        "active_sources": _parse_str_list_json(row["active_sources_json"]) if "active_sources_json" in keys else [],
        "detected_agents": _parse_str_list_json(row["detected_agents_json"]) if "detected_agents_json" in keys else [],
        "snapshot_synced_at": row["snapshot_synced_at"] if "snapshot_synced_at" in keys else None,
        "fail_mode": (row["fail_mode"] or "local-cache") if "fail_mode" in keys else "local-cache",
        "online": _is_probe_online(status, last_seen_at),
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
                        recovery_code_hash TEXT,
                        recovery_code_updated_at TEXT,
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
                    CREATE TABLE IF NOT EXISTS password_reset_requests (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        reason TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL CHECK (status IN ('pending', 'resolved', 'dismissed')),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        handled_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                        handled_at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_reset_req_status ON password_reset_requests(status);
                    CREATE INDEX IF NOT EXISTS idx_reset_req_user_id ON password_reset_requests(user_id);
                    CREATE TABLE IF NOT EXISTS local_reset_tokens (
                        token_hash TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_local_reset_user_id ON local_reset_tokens(user_id);
                    CREATE TABLE IF NOT EXISTS probe_tokens (
                        token_id TEXT PRIMARY KEY,
                        token_hash TEXT UNIQUE NOT NULL,
                        actor_id TEXT NOT NULL,
                        label TEXT NOT NULL DEFAULT '',
                        scope TEXT NOT NULL DEFAULT 'all' CHECK (scope IN ('probe', 'proxy', 'all')),
                        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'quarantined', 'revoked')),
                        created_by TEXT,
                        created_at TEXT NOT NULL,
                        revoked_at TEXT,
                        quarantine_reason TEXT,
                        last_used_at TEXT NOT NULL DEFAULT '',
                        last_seen_at TEXT,
                        device_id TEXT NOT NULL DEFAULT '',
                        hostname TEXT NOT NULL DEFAULT '',
                        os_platform TEXT NOT NULL DEFAULT '',
                        app_version TEXT NOT NULL DEFAULT '',
                        hook_installed INTEGER NOT NULL DEFAULT 0,
                        watch_running INTEGER NOT NULL DEFAULT 0,
                        active_sources_json TEXT NOT NULL DEFAULT '[]',
                        detected_agents_json TEXT NOT NULL DEFAULT '[]',
                        snapshot_synced_at TEXT,
                        fail_mode TEXT NOT NULL DEFAULT 'local-cache'
                    );
                    CREATE INDEX IF NOT EXISTS idx_probe_tokens_actor_id ON probe_tokens(actor_id);
                    CREATE INDEX IF NOT EXISTS idx_probe_tokens_status ON probe_tokens(status);
                    """
                )
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
                if "recovery_code_hash" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN recovery_code_hash TEXT")
                if "recovery_code_updated_at" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN recovery_code_updated_at TEXT")
                probe_cols = {r["name"] for r in conn.execute("PRAGMA table_info(probe_tokens)").fetchall()}
                # last_used_at / last_seen_at（HEAD）与 device 运行态列（theirs）统一按“列已存在则跳过”幂等迁移
                for col_name, col_def in PROBE_TOKEN_MIGRATIONS:
                    if col_name in probe_cols:
                        continue
                    try:
                        conn.execute(f"ALTER TABLE probe_tokens ADD COLUMN {col_name} {col_def}")
                    except sqlite3.OperationalError as exc:
                        # 并发初始化时可能已被其他连接补列
                        if "duplicate column" not in str(exc).lower():
                            raise
                conn.execute("CREATE INDEX IF NOT EXISTS idx_probe_tokens_device_id ON probe_tokens(device_id)")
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

    def pending_reset_request_count(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM password_reset_requests WHERE status = 'pending'"
                ).fetchone()
                return int(row["cnt"])
            finally:
                conn.close()

    def register(self, username: str, display_name: str, password: str) -> dict[str, Any]:
        """自助注册：数据库为空时首个账号自动成为活跃 admin，后续均为 pending viewer。"""
        uname = normalize_username(username)
        dname = normalize_display_name(display_name)
        pw_hash = hash_password(password)
        recovery_code = generate_recovery_code()
        rec_hash = hash_recovery_code(recovery_code)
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
                        INSERT INTO users (
                            username, display_name, password_hash, role, status,
                            recovery_code_hash, recovery_code_updated_at, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (uname, dname, pw_hash, role, status, rec_hash, now, now, now),
                    )
                except sqlite3.IntegrityError as exc:
                    conn.execute("ROLLBACK")
                    raise AuthError(f"用户名「{uname}」已被占用", 409) from exc
                row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
                conn.execute("COMMIT")
                out = _row_to_user(row)
                out["recovery_code"] = recovery_code
                return out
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
        recovery_code = generate_recovery_code()
        rec_hash = hash_recovery_code(recovery_code)
        now = _iso_utc(_utc_now())

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO users (
                            username, display_name, password_hash, role, status,
                            recovery_code_hash, recovery_code_updated_at, created_at, updated_at
                        )
                        VALUES (?, ?, ?, 'admin', 'active', ?, ?, ?, ?)
                        """,
                        (uname, dname, pw_hash, rec_hash, now, now, now),
                    )
                except sqlite3.IntegrityError as exc:
                    conn.execute("ROLLBACK")
                    raise AuthError(f"用户名「{uname}」已存在", 409) from exc
                row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
                conn.execute("COMMIT")
                out = _row_to_user(row)
                out["recovery_code"] = recovery_code
                return out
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

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        uname = str(username or "").strip().lower()
        if not uname:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
                return _row_to_user(row) if row is not None else None
            finally:
                conn.close()

    def reset_password(
        self,
        user_id: int,
        new_password: str,
        *,
        force_change: bool = True,
        handler_id: int | None = None,
    ) -> dict[str, Any]:
        pw_hash = hash_password(new_password)
        now = _iso_utc(_utc_now())
        flag = 1 if force_change else 0
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404)
                conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = ?, updated_at = ? WHERE id = ?",
                    (pw_hash, flag, now, int(user_id)),
                )
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
                conn.execute(
                    """
                    UPDATE password_reset_requests
                    SET status = 'resolved', handled_by = ?, handled_at = ?, updated_at = ?
                    WHERE user_id = ? AND status = 'pending'
                    """,
                    (int(handler_id) if handler_id is not None else None, now, now, int(user_id)),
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

    def regenerate_recovery_code(self, user_id: int, current_password: str) -> tuple[dict[str, Any], str]:
        """校验当前密码后重新生成一次性恢复码（旧码立即作废）。"""
        if not isinstance(current_password, str) or not current_password:
            raise AuthError("请输入当前密码", 400)
        new_code = generate_recovery_code()
        rec_hash = hash_recovery_code(new_code)
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                if row is None:
                    raise AuthError("用户不存在", 404)
                if not verify_password(current_password, row["password_hash"]):
                    raise AuthError("当前密码不正确", 400)
                conn.execute(
                    """
                    UPDATE users
                    SET recovery_code_hash = ?, recovery_code_updated_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (rec_hash, now, now, int(user_id)),
                )
                updated = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(updated), new_code
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def recover_with_code(
        self,
        username: str,
        recovery_code: str,
        new_password: str,
    ) -> tuple[dict[str, Any], str]:
        """第一层找回：凭用户名 + 恢复码自助重置密码，并自动轮换新恢复码。"""
        uname = str(username or "").strip().lower()
        if not uname or not str(recovery_code or "").strip():
            raise AuthError("用户名和恢复码不能为空", 400)
        pw_hash = hash_password(new_password)
        next_code = generate_recovery_code()
        next_rec_hash = hash_recovery_code(next_code)
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
                if row is None or not verify_recovery_code(recovery_code, row["recovery_code_hash"]):
                    raise AuthError("用户名或恢复码错误", 401)
                if row["status"] == "pending":
                    raise AuthError("账号正在等待管理员审核，通过后方可重置密码", 403)
                if row["status"] == "disabled":
                    raise AuthError("账号已被禁用，请联系管理员", 403)
                uid = int(row["id"])
                conn.execute(
                    """
                    UPDATE users
                    SET password_hash = ?, must_change_password = 0,
                        recovery_code_hash = ?, recovery_code_updated_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (pw_hash, next_rec_hash, now, now, uid),
                )
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                conn.execute(
                    """
                    UPDATE password_reset_requests
                    SET status = 'resolved', handled_at = ?, updated_at = ?
                    WHERE user_id = ? AND status = 'pending'
                    """,
                    (now, now, uid),
                )
                updated = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                conn.execute("COMMIT")
                return _row_to_user(updated), next_code
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def create_reset_request(self, username: str, reason: str = "") -> dict[str, Any] | None:
        """第二层找回：提交管理员重置密码申请（账号不存在或未启用时静默返回 None 防枚举）。"""
        uname = str(username or "").strip().lower()
        if not uname:
            raise AuthError("请输入登录名", 400)
        clean_reason = str(reason or "").strip()[:MAX_RESET_REASON_LEN]
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                u = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
                if u is None or u["status"] != "active":
                    conn.execute("COMMIT")
                    return None
                uid = int(u["id"])
                existing = conn.execute(
                    "SELECT id FROM password_reset_requests WHERE user_id = ? AND status = 'pending'",
                    (uid,),
                ).fetchone()
                if existing is not None:
                    req_id = int(existing["id"])
                    conn.execute(
                        "UPDATE password_reset_requests SET reason = ?, updated_at = ? WHERE id = ?",
                        (clean_reason, now, req_id),
                    )
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO password_reset_requests (user_id, reason, status, created_at, updated_at)
                        VALUES (?, ?, 'pending', ?, ?)
                        """,
                        (uid, clean_reason, now, now),
                    )
                    req_id = int(cur.lastrowid)
                row = conn.execute(
                    """
                    SELECT r.*, u.username, u.display_name, u.role
                    FROM password_reset_requests r
                    JOIN users u ON u.id = r.user_id
                    WHERE r.id = ?
                    """,
                    (req_id,),
                ).fetchone()
                conn.execute("COMMIT")
                return _row_to_reset_request(row)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_reset_requests(self, status: str = "pending") -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if status:
                    rows = conn.execute(
                        """
                        SELECT r.*, u.username, u.display_name, u.role
                        FROM password_reset_requests r
                        JOIN users u ON u.id = r.user_id
                        WHERE r.status = ?
                        ORDER BY r.updated_at DESC, r.id DESC
                        """,
                        (status,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT r.*, u.username, u.display_name, u.role
                        FROM password_reset_requests r
                        JOIN users u ON u.id = r.user_id
                        ORDER BY CASE r.status WHEN 'pending' THEN 0 ELSE 1 END, r.updated_at DESC
                        """
                    ).fetchall()
                return [_row_to_reset_request(r) for r in rows]
            finally:
                conn.close()

    def dismiss_reset_request(self, request_id: int, handler_id: int) -> None:
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM password_reset_requests WHERE id = ?",
                    (int(request_id),),
                ).fetchone()
                if row is None:
                    raise AuthError("重置申请不存在", 404)
                if row["status"] != "pending":
                    raise AuthError("该重置申请已处理", 400)
                conn.execute(
                    """
                    UPDATE password_reset_requests
                    SET status = 'dismissed', handled_by = ?, handled_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (int(handler_id), now, now, int(request_id)),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def _default_local_token_file(self) -> Path:
        return self.db_path.parent / LOCAL_RESET_TOKEN_FILENAME

    def create_local_reset_token(
        self,
        username: str,
        *,
        token_file: Path | None = None,
        ttl_seconds: int = LOCAL_RESET_TTL_SECONDS,
    ) -> dict[str, Any]:
        """第三层找回：在本机 .local/ 目录写入 10 分钟有效的一次性重置令牌文件。"""
        uname = str(username or "").strip().lower()
        if not uname:
            raise AuthError("请输入登录名", 400)
        target_file = Path(token_file) if token_file is not None else self._default_local_token_file()
        now = _utc_now()
        now_iso = _iso_utc(now)
        exp_iso = _iso_utc(now + timedelta(seconds=int(ttl_seconds)))
        token = generate_local_reset_token()
        token_hash = hash_session_token(token)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                u = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
                if u is None:
                    raise AuthError("该登录名不存在", 404)
                if u["status"] == "pending":
                    raise AuthError("账号正在等待管理员审核，无法重置密码", 403)
                if u["status"] == "disabled":
                    raise AuthError("账号已被禁用，请先启用或使用 CLI 重置", 403)
                uid = int(u["id"])
                conn.execute("DELETE FROM local_reset_tokens WHERE expires_at <= ? OR user_id = ?", (now_iso, uid))
                conn.execute(
                    """
                    INSERT INTO local_reset_tokens (token_hash, user_id, created_at, expires_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (token_hash, uid, now_iso, exp_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

            target_file.parent.mkdir(parents=True, exist_ok=True)
            content = (
                f"AgentLens 本机密码重置令牌（{int(ttl_seconds) // 60} 分钟内有效，使用后自动删除）\n"
                f"账号: {uname}\n"
                f"令牌: {token}\n"
                f"过期时间(UTC): {exp_iso}\n"
            )
            target_file.write_text(content, encoding="utf-8")
            safe_chmod(target_file, 0o600)
            return {
                "expires_at": exp_iso,
                "ttl_seconds": int(ttl_seconds),
                "token_file": str(target_file),
            }

    def confirm_local_reset(
        self,
        username: str,
        token: str,
        new_password: str,
        *,
        token_file: Path | None = None,
    ) -> dict[str, Any]:
        """校验本机一次性令牌并重置密码，成功后立即作废并删除令牌文件。"""
        uname = str(username or "").strip().lower()
        canonical = normalize_local_reset_token(token)
        if not uname or not canonical:
            raise AuthError("本机重置令牌无效或已过期", 401)
        pw_hash = hash_password(new_password)
        token_hash = hash_session_token(canonical)
        now = _utc_now()
        now_iso = _iso_utc(now)
        target_file = Path(token_file) if token_file is not None else self._default_local_token_file()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    SELECT t.expires_at, u.*
                    FROM local_reset_tokens t
                    JOIN users u ON u.id = t.user_id
                    WHERE t.token_hash = ? AND u.username = ?
                    """,
                    (token_hash, uname),
                ).fetchone()
                if row is None or _parse_iso_utc(row["expires_at"]) <= now:
                    conn.execute("DELETE FROM local_reset_tokens WHERE expires_at <= ?", (now_iso,))
                    conn.execute("COMMIT")
                    raise AuthError("本机重置令牌无效或已过期", 401)
                if row["status"] != "active":
                    raise AuthError("账号当前不可重置密码", 403)
                uid = int(row["id"])
                conn.execute(
                    "UPDATE users SET password_hash = ?, must_change_password = 0, updated_at = ? WHERE id = ?",
                    (pw_hash, now_iso, uid),
                )
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
                conn.execute("DELETE FROM local_reset_tokens WHERE user_id = ?", (uid,))
                conn.execute(
                    """
                    UPDATE password_reset_requests
                    SET status = 'resolved', handled_at = ?, updated_at = ?
                    WHERE user_id = ? AND status = 'pending'
                    """,
                    (now_iso, now_iso, uid),
                )
                updated = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

            if target_file.is_file():
                try:
                    target_file.unlink()
                except OSError:
                    pass
            return _row_to_user(updated)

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

    # ------------------------------------------------------------------
    # 独立终端/代理凭证（Probe & Proxy Tokens）
    # ------------------------------------------------------------------

    def create_probe_token(
        self,
        actor_id: str,
        label: str = "",
        scope: str = "all",
        created_by: str | None = None,
        device_id: str = "",
        hostname: str = "",
        os_platform: str = "",
        app_version: str = "",
    ) -> dict[str, Any]:
        """为指定主体签发独立凭证，返回含一次性明文 token（库内仅存 SHA-256 哈希）。"""
        clean_actor = normalize_actor_id(actor_id)
        clean_scope = validate_probe_scope(scope)
        clean_label = str(label or "").strip()[:120]
        clean_creator = str(created_by).strip() if created_by is not None and str(created_by).strip() else None
        clean_device_id = str(device_id or "").strip()[:128]
        clean_hostname = str(hostname or "").strip()[:128]
        clean_os = str(os_platform or "").strip()[:64]
        clean_ver = str(app_version or "").strip()[:64]

        token_id = f"ptk_{secrets.token_hex(8)}"
        raw_token = generate_probe_token()
        token_hash = hash_probe_token(raw_token)
        now = _iso_utc(_utc_now())

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO probe_tokens (
                        token_id, token_hash, actor_id, label, scope, status,
                        created_by, created_at, revoked_at, quarantine_reason,
                        device_id, hostname, os_platform, app_version
                    )
                    VALUES (?, ?, ?, ?, ?, 'active', ?, ?, NULL, NULL, ?, ?, ?, ?)
                    """,
                    (
                        token_id,
                        token_hash,
                        clean_actor,
                        clean_label,
                        clean_scope,
                        clean_creator,
                        now,
                        clean_device_id,
                        clean_hostname,
                        clean_os,
                        clean_ver,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM probe_tokens WHERE token_id = ?",
                    (token_id,),
                ).fetchone()
                conn.execute("COMMIT")
                out = _row_to_probe_token(row)
                out["token"] = raw_token
                return out
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def enroll_probe_device(
        self,
        actor_id: str,
        *,
        device_id: str = "",
        hostname: str = "",
        label: str = "",
        os_platform: str = "",
        app_version: str = "",
        created_by: str | None = None,
    ) -> dict[str, Any]:
        """终端设备登录绑定并签发 scope='probe' 凭证。

        - 若 device_id 非空且同一 (device_id, actor_id) 存在 quarantined 记录，抛出 AuthError(403)；
        - 若 device_id 非空且同一 (device_id, actor_id) 存在 active 记录，自动吊销旧凭证后签发新凭证。
        """
        clean_actor = normalize_actor_id(actor_id)
        clean_device_id = str(device_id or "").strip()[:128]
        clean_hostname = str(hostname or "").strip()[:128]
        clean_label = str(label or "").strip()[:120]
        clean_os = str(os_platform or "").strip()[:64]
        clean_ver = str(app_version or "").strip()[:64]
        clean_creator = str(created_by).strip() if created_by is not None and str(created_by).strip() else None

        token_id = f"ptk_{secrets.token_hex(8)}"
        raw_token = generate_probe_token()
        token_hash = hash_probe_token(raw_token)
        now = _iso_utc(_utc_now())

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if clean_device_id:
                    quarantined = conn.execute(
                        """
                        SELECT 1 FROM probe_tokens
                        WHERE device_id = ? AND actor_id = ? AND status = 'quarantined'
                        LIMIT 1
                        """,
                        (clean_device_id, clean_actor),
                    ).fetchone()
                    if quarantined is not None:
                        conn.execute("ROLLBACK")
                        raise AuthError("该设备已被隔离，禁止重新绑定", 403)
                    conn.execute(
                        """
                        UPDATE probe_tokens
                        SET status = 'revoked', revoked_at = ?
                        WHERE device_id = ? AND actor_id = ? AND status = 'active'
                        """,
                        (now, clean_device_id, clean_actor),
                    )
                conn.execute(
                    """
                    INSERT INTO probe_tokens (
                        token_id, token_hash, actor_id, label, scope, status,
                        created_by, created_at, revoked_at, quarantine_reason,
                        device_id, hostname, os_platform, app_version, last_seen_at
                    )
                    VALUES (?, ?, ?, ?, 'probe', 'active', ?, ?, NULL, NULL, ?, ?, ?, ?, ?)
                    """,
                    (
                        token_id,
                        token_hash,
                        clean_actor,
                        clean_label,
                        clean_creator,
                        now,
                        clean_device_id,
                        clean_hostname,
                        clean_os,
                        clean_ver,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM probe_tokens WHERE token_id = ?",
                    (token_id,),
                ).fetchone()
                conn.execute("COMMIT")
                out = _row_to_probe_token(row)
                out["token"] = raw_token
                return out
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_probe_heartbeat(
        self,
        token_id: str,
        *,
        device_id: str | None = None,
        hostname: str | None = None,
        os_platform: str | None = None,
        app_version: str | None = None,
        hook_installed: bool | None = None,
        watch_running: bool | None = None,
        active_sources: list[str] | None = None,
        detected_agents: list[str] | None = None,
        snapshot_synced_at: str | None = None,
        fail_mode: str | None = None,
    ) -> dict[str, Any] | None:
        """更新终端心跳时间及运行态元数据；找不到 token_id 时返回 None。"""
        if not token_id or not isinstance(token_id, str):
            return None
        tid = token_id.strip()
        if not tid:
            return None

        now = _iso_utc(_utc_now())
        sets: list[str] = ["last_seen_at = ?"]
        params: list[Any] = [now]

        if device_id is not None:
            sets.append("device_id = ?")
            params.append(str(device_id).strip()[:128])
        if hostname is not None:
            sets.append("hostname = ?")
            params.append(str(hostname).strip()[:128])
        if os_platform is not None:
            sets.append("os_platform = ?")
            params.append(str(os_platform).strip()[:64])
        if app_version is not None:
            sets.append("app_version = ?")
            params.append(str(app_version).strip()[:64])
        if hook_installed is not None:
            sets.append("hook_installed = ?")
            params.append(1 if hook_installed else 0)
        if watch_running is not None:
            sets.append("watch_running = ?")
            params.append(1 if watch_running else 0)
        if active_sources is not None:
            sets.append("active_sources_json = ?")
            params.append(json.dumps([str(x).strip() for x in active_sources if str(x).strip()], ensure_ascii=False))
        if detected_agents is not None:
            sets.append("detected_agents_json = ?")
            params.append(json.dumps([str(x).strip() for x in detected_agents if str(x).strip()], ensure_ascii=False))
        if snapshot_synced_at is not None:
            sets.append("snapshot_synced_at = ?")
            params.append(str(snapshot_synced_at).strip() or None)
        if fail_mode is not None:
            sets.append("fail_mode = ?")
            params.append(str(fail_mode).strip() or "local-cache")

        params.append(tid)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    f"UPDATE probe_tokens SET {', '.join(sets)} WHERE token_id = ?",
                    params,
                )
                if cur.rowcount == 0:
                    conn.execute("COMMIT")
                    return None
                row = conn.execute("SELECT * FROM probe_tokens WHERE token_id = ?", (tid,)).fetchone()
                conn.execute("COMMIT")
                return _row_to_probe_token(row) if row is not None else None
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def quarantine_probe_token(self, token_id: str, reason: str = "") -> dict[str, Any] | None:
        """仅隔离单个 token_id（不影响同 actor_id 的其他凭证，不修改已 revoked 凭证）。"""
        if not token_id or not isinstance(token_id, str):
            return None
        tid = token_id.strip()
        if not tid:
            return None
        clean_reason = str(reason or "").strip()[:500]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT status FROM probe_tokens WHERE token_id = ?",
                    (tid,),
                ).fetchone()
                if existing is None or existing["status"] == "revoked":
                    conn.execute("COMMIT")
                    return None
                conn.execute(
                    """
                    UPDATE probe_tokens
                    SET status = 'quarantined', quarantine_reason = ?
                    WHERE token_id = ? AND status != 'revoked'
                    """,
                    (clean_reason, tid),
                )
                row = conn.execute("SELECT * FROM probe_tokens WHERE token_id = ?", (tid,)).fetchone()
                conn.execute("COMMIT")
                return _row_to_probe_token(row) if row is not None else None
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def unquarantine_probe_token(self, token_id: str) -> dict[str, Any] | None:
        """仅将单个处于 quarantined 状态的 token_id 恢复为 active（不影响其他凭证，绝不恢复 revoked）。"""
        if not token_id or not isinstance(token_id, str):
            return None
        tid = token_id.strip()
        if not tid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE probe_tokens
                    SET status = 'active', quarantine_reason = NULL
                    WHERE token_id = ? AND status = 'quarantined'
                    """,
                    (tid,),
                )
                if cur.rowcount == 0:
                    conn.execute("COMMIT")
                    return None
                row = conn.execute("SELECT * FROM probe_tokens WHERE token_id = ?", (tid,)).fetchone()
                conn.execute("COMMIT")
                return _row_to_probe_token(row) if row is not None else None
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def inspect_probe_token(self, raw_token: str | None) -> dict[str, Any] | None:
        """按明文凭证查询脱敏记录（含 status），供调用方区分无效 token 与已隔离/已吊销 token。"""
        if not raw_token or not isinstance(raw_token, str):
            return None
        cleaned = raw_token.strip()
        if not cleaned:
            return None
        token_hash = hash_probe_token(cleaned)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM probe_tokens WHERE token_hash = ?",
                    (token_hash,),
                ).fetchone()
                return _row_to_probe_token(row) if row is not None else None
            finally:
                conn.close()

    def authenticate_probe_token(
        self,
        raw_token: str | None,
        required_scope: str | None = None,
    ) -> dict[str, Any] | None:
        """校验凭证存在、status == 'active' 且 scope 匹配；需区分 403 quarantined 与 401 invalid 时可配合 inspect_probe_token。"""
        record = self.inspect_probe_token(raw_token)
        if record is None:
            return None
        if record["status"] != "active":
            return None
        if not _scope_allows(record["scope"], required_scope):
            return None
        now = _iso_utc(_utc_now())
        try:
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute(
                        "UPDATE probe_tokens SET last_used_at = ? WHERE token_id = ?",
                        (now, record["token_id"]),
                    )
                finally:
                    conn.close()
        except sqlite3.Error:
            # 活跃时间仅作审计展示，写入失败不影响鉴权结论
            return record
        record["last_used_at"] = now
        return record

    def touch_probe_token_seen(
        self,
        token_id: str,
        seen_at: str | datetime | None = None,
    ) -> bool:
        """记录探针最近一次心跳时间（heartbeat 路由成功后调用）。"""
        tid = str(token_id or "").strip()
        if not tid:
            return False
        if isinstance(seen_at, datetime):
            ts = _iso_utc(seen_at.astimezone(timezone.utc) if seen_at.tzinfo else seen_at.replace(tzinfo=timezone.utc))
        else:
            ts = str(seen_at or "").strip() or _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE probe_tokens SET last_seen_at = ? WHERE token_id = ?",
                    (ts, tid),
                )
                return cur.rowcount > 0
            finally:
                conn.close()

    def list_probe_tokens(self, actor_id: str | None = None) -> list[dict[str, Any]]:
        """列出凭证脱敏记录（绝不返回 token_hash 或明文）。"""
        with self._lock:
            conn = self._connect()
            try:
                if actor_id is not None:
                    rows = conn.execute(
                        """
                        SELECT * FROM probe_tokens
                        WHERE actor_id = ?
                        ORDER BY created_at DESC, rowid DESC
                        """,
                        (str(actor_id).strip(),),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM probe_tokens
                        ORDER BY created_at DESC, rowid DESC
                        """
                    ).fetchall()
                return [_row_to_probe_token(r) for r in rows]
            finally:
                conn.close()

    def revoke_probe_token(self, token_id: str) -> bool:
        """手动永久吊销指定凭证（不可通过 unquarantine 恢复）。"""
        if not token_id or not isinstance(token_id, str):
            return False
        tid = token_id.strip()
        if not tid:
            return False
        now = _iso_utc(_utc_now())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE probe_tokens
                    SET status = 'revoked', revoked_at = ?
                    WHERE token_id = ? AND status != 'revoked'
                    """,
                    (now, tid),
                )
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def quarantine_actor_tokens(self, actor_id: str, reason: str = "") -> int:
        """将该 actor_id 下所有 active 凭证置为 quarantined，返回受影响数量。"""
        if not actor_id or not isinstance(actor_id, str):
            return 0
        clean_actor = actor_id.strip()
        if not clean_actor:
            return 0
        clean_reason = str(reason or "").strip()[:500]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE probe_tokens
                    SET status = 'quarantined', quarantine_reason = ?
                    WHERE actor_id = ? AND status = 'active'
                    """,
                    (clean_reason, clean_actor),
                )
                conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def unquarantine_actor_tokens(self, actor_id: str) -> int:
        """将该 actor_id 下所有 quarantined 凭证恢复为 active（绝不恢复已手动 revoked 的凭证）。"""
        if not actor_id or not isinstance(actor_id, str):
            return 0
        clean_actor = actor_id.strip()
        if not clean_actor:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE probe_tokens
                    SET status = 'active', quarantine_reason = NULL
                    WHERE actor_id = ? AND status = 'quarantined'
                    """,
                    (clean_actor,),
                )
                conn.execute("COMMIT")
                return int(cur.rowcount)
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

    p_reset = sub.add_parser("reset-password", help="重置指定账号的登录密码")
    p_reset.add_argument("--db", type=Path, default=root / ".local" / "auth.db", help="账号库路径")
    p_reset.add_argument("--username", required=True, help="要重置密码的登录名")
    p_reset.add_argument("--password", default="", help="新密码（不传则交互输入）")
    p_reset.add_argument(
        "--no-force-change",
        action="store_true",
        help="重置后不强制用户在下次登录时修改密码",
    )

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
        if user.get("recovery_code"):
            print(f"一次性恢复码（请妥善保存，仅展示一次）：{user['recovery_code']}")
        return 0
    if args.cmd == "reset-password":
        password = args.password
        if not password:
            pw1 = getpass.getpass("新密码（至少 8 位）: ")
            pw2 = getpass.getpass("再次输入新密码: ")
            if pw1 != pw2:
                print("重置失败：两次输入的密码不一致", file=sys.stderr)
                return 2
            password = pw1
        store = AuthStore(args.db)
        target = store.get_user_by_username(args.username)
        if target is None:
            print(f"重置失败：未找到用户 @{args.username}", file=sys.stderr)
            return 2
        try:
            updated = store.reset_password(
                target["id"],
                password,
                force_change=not args.no_force_change,
            )
        except AuthError as exc:
            print(f"重置失败：{exc}", file=sys.stderr)
            return 2
        suffix = "（下次登录需修改密码）" if updated["must_change_password"] else ""
        print(f"已重置密码：{updated['display_name']} (@{updated['username']}){suffix} → {args.db}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
