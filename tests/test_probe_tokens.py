"""独立终端/代理凭证（Probe & Proxy Token）单元测试。"""

from __future__ import annotations

import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.auth import AuthError, AuthStore  # noqa: E402


class ProbeTokensTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "auth.db"
        self.store = AuthStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_stores_only_sha256_hash_and_returns_plaintext_once(self) -> None:
        created = self.store.create_probe_token(
            actor_id="emp-001",
            label="MacBook Pro 终端",
            scope="all",
            created_by="admin",
        )
        raw_token = created["token"]
        self.assertTrue(raw_token.startswith("alp_"))
        self.assertGreater(len(raw_token), 24)
        self.assertEqual(created["actor_id"], "emp-001")
        self.assertEqual(created["label"], "MacBook Pro 终端")
        self.assertEqual(created["scope"], "all")
        self.assertEqual(created["status"], "active")
        self.assertEqual(created["created_by"], "admin")
        self.assertIsNotNone(created["created_at"])
        self.assertIsNone(created["revoked_at"])
        self.assertEqual(created["quarantine_reason"], "")
        self.assertNotIn("token_hash", created)

        # 验证数据库内仅存 SHA-256 哈希，不存明文
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                "SELECT token_id, token_hash FROM probe_tokens WHERE token_id = ?",
                (created["token_id"],),
            ).fetchone()
            self.assertIsNotNone(row)
            expected_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            self.assertEqual(row[1], expected_hash)
            self.assertNotEqual(row[1], raw_token)
        finally:
            conn.close()

        # 列表和校验接口绝不返回 token_hash 或明文 token
        listed = self.store.list_probe_tokens()
        self.assertEqual(len(listed), 1)
        self.assertNotIn("token", listed[0])
        self.assertNotIn("token_hash", listed[0])

        authed = self.store.authenticate_probe_token(raw_token)
        self.assertIsNotNone(authed)
        assert authed is not None
        self.assertEqual(authed["token_id"], created["token_id"])
        self.assertNotIn("token", authed)
        self.assertNotIn("token_hash", authed)

        inspected = self.store.inspect_probe_token(raw_token)
        self.assertIsNotNone(inspected)
        assert inspected is not None
        self.assertEqual(inspected["status"], "active")
        self.assertNotIn("token", inspected)
        self.assertNotIn("token_hash", inspected)

    def test_create_validation_errors(self) -> None:
        with self.assertRaises(AuthError) as ctx:
            self.store.create_probe_token(actor_id="   ", scope="all")
        self.assertEqual(ctx.exception.status_code, 400)

        with self.assertRaises(AuthError) as ctx:
            self.store.create_probe_token(actor_id="emp-001", scope="invalid_scope")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_authenticate_and_scope_filtering(self) -> None:
        tok_probe = self.store.create_probe_token("alice", label="hook", scope="probe")["token"]
        tok_proxy = self.store.create_probe_token("alice", label="gw", scope="proxy")["token"]
        tok_all = self.store.create_probe_token("alice", label="both", scope="all")["token"]

        # probe-only token
        self.assertIsNotNone(self.store.authenticate_probe_token(tok_probe))
        self.assertIsNotNone(self.store.authenticate_probe_token(tok_probe, required_scope="probe"))
        self.assertIsNone(self.store.authenticate_probe_token(tok_probe, required_scope="proxy"))
        self.assertIsNone(self.store.authenticate_probe_token(tok_probe, required_scope="all"))

        # proxy-only token
        self.assertIsNotNone(self.store.authenticate_probe_token(tok_proxy))
        self.assertIsNotNone(self.store.authenticate_probe_token(tok_proxy, required_scope="proxy"))
        self.assertIsNone(self.store.authenticate_probe_token(tok_proxy, required_scope="probe"))
        self.assertIsNone(self.store.authenticate_probe_token(tok_proxy, required_scope="all"))

        # all-scope token
        for req in (None, "probe", "proxy", "all"):
            res = self.store.authenticate_probe_token(tok_all, required_scope=req)
            self.assertIsNotNone(res, f"all token should match required_scope={req!r}")

        # invalid token / unknown scope
        self.assertIsNone(self.store.authenticate_probe_token("alp_nonexistent"))
        self.assertIsNone(self.store.authenticate_probe_token(""))
        self.assertIsNone(self.store.authenticate_probe_token(None))
        self.assertIsNone(self.store.authenticate_probe_token(tok_all, required_scope="admin"))
        self.assertIsNone(self.store.inspect_probe_token("alp_nonexistent"))
        self.assertIsNone(self.store.inspect_probe_token(""))
        self.assertIsNone(self.store.inspect_probe_token(None))

    def test_quarantine_and_unquarantine_do_not_restore_revoked(self) -> None:
        t_active_1 = self.store.create_probe_token("bob", label="laptop", scope="probe")
        t_active_2 = self.store.create_probe_token("bob", label="desktop", scope="proxy")
        t_revoked = self.store.create_probe_token("bob", label="old-key", scope="all")
        t_other = self.store.create_probe_token("carol", label="other-user", scope="all")

        # 先手动吊销其中一个 token
        self.assertTrue(self.store.revoke_probe_token(t_revoked["token_id"]))

        # 隔离 bob 的凭证：仅影响 active 的 2 个，不影响 revoked 与其他 actor
        affected = self.store.quarantine_actor_tokens("bob", reason="触发高危反代规则升级隔离")
        self.assertEqual(affected, 2)

        # bob 的 2 个 token 认证失败，但 inspect 可区分 quarantined vs invalid
        for tok in (t_active_1["token"], t_active_2["token"]):
            self.assertIsNone(self.store.authenticate_probe_token(tok))
            info = self.store.inspect_probe_token(tok)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["status"], "quarantined")
            self.assertEqual(info["quarantine_reason"], "触发高危反代规则升级隔离")

        # 已吊销的保持 revoked
        rev_info = self.store.inspect_probe_token(t_revoked["token"])
        self.assertIsNotNone(rev_info)
        assert rev_info is not None
        self.assertEqual(rev_info["status"], "revoked")
        self.assertIsNotNone(rev_info["revoked_at"])

        # 其他 actor 不受影响
        self.assertIsNotNone(self.store.authenticate_probe_token(t_other["token"]))

        # 解除隔离：仅恢复 2 个 quarantined，绝不恢复手动 revoked 的
        restored = self.store.unquarantine_actor_tokens("bob")
        self.assertEqual(restored, 2)

        for tok in (t_active_1["token"], t_active_2["token"]):
            authed = self.store.authenticate_probe_token(tok)
            self.assertIsNotNone(authed)
            assert authed is not None
            self.assertEqual(authed["status"], "active")
            self.assertEqual(authed["quarantine_reason"], "")

        # revoked 仍为 revoked 且不可通过鉴权
        self.assertIsNone(self.store.authenticate_probe_token(t_revoked["token"]))
        rev_info_after = self.store.inspect_probe_token(t_revoked["token"])
        assert rev_info_after is not None
        self.assertEqual(rev_info_after["status"], "revoked")

    def test_manual_revoke_and_list_filter(self) -> None:
        t1 = self.store.create_probe_token("alice", label="k1", scope="probe")
        t2 = self.store.create_probe_token("alice", label="k2", scope="proxy")
        t3 = self.store.create_probe_token("bob", label="k3", scope="all")

        alice_tokens = self.store.list_probe_tokens(actor_id="alice")
        self.assertEqual({t["token_id"] for t in alice_tokens}, {t1["token_id"], t2["token_id"]})
        all_tokens = self.store.list_probe_tokens()
        self.assertEqual(len(all_tokens), 3)

        # 吊销 active token
        self.assertTrue(self.store.revoke_probe_token(t1["token_id"]))
        # 重复吊销返回 False
        self.assertFalse(self.store.revoke_probe_token(t1["token_id"]))
        # 不存在的 token_id 返回 False
        self.assertFalse(self.store.revoke_probe_token("ptk_not_exists"))
        self.assertFalse(self.store.revoke_probe_token(""))

        # 也可以直接吊销处于 quarantined 状态的 token
        self.assertEqual(self.store.quarantine_actor_tokens("bob", reason="test"), 1)
        self.assertTrue(self.store.revoke_probe_token(t3["token_id"]))
        self.assertEqual(self.store.unquarantine_actor_tokens("bob"), 0)
        info_t3 = self.store.inspect_probe_token(t3["token"])
        assert info_t3 is not None
        self.assertEqual(info_t3["status"], "revoked")

    def test_backward_compatible_with_existing_auth_db(self) -> None:
        # 模拟已有旧版 auth.db（不含 probe_tokens 表）
        legacy_db = Path(self._tmp.name) / "legacy_auth.db"
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    display_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL,
                    status TEXT NOT NULL,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    approved_by INTEGER,
                    approved_at TEXT
                );
                """
            )
        finally:
            conn.close()

        # 使用 AuthStore 打开旧库后自动补建 probe_tokens 表且功能正常
        store = AuthStore(legacy_db)
        created = store.create_probe_token("legacy-actor", label="migrated", scope="probe")
        self.assertIsNotNone(store.authenticate_probe_token(created["token"], required_scope="probe"))


if __name__ == "__main__":
    unittest.main()
