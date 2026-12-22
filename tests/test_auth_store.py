"""agentlens.auth 单元测试：注册引导、审核流程、密码哈希、会话吊销与最后一个管理员保护。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.auth import AuthError, AuthStore, hash_password, verify_password  # noqa: E402


class AuthStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "auth.db"
        self.store = AuthStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_password_hash_and_verify(self) -> None:
        h1 = hash_password("secret-pass-1")
        h2 = hash_password("secret-pass-1")
        self.assertNotEqual(h1, h2)
        self.assertTrue(verify_password("secret-pass-1", h1))
        self.assertFalse(verify_password("wrong-pass", h1))
        with self.assertRaises(AuthError):
            hash_password("short")

    def test_first_user_becomes_active_admin_and_second_is_pending(self) -> None:
        self.assertTrue(self.store.needs_setup())
        admin = self.store.register("Alice", "爱丽丝", "password123")
        self.assertEqual(admin["username"], "alice")
        self.assertEqual(admin["role"], "admin")
        self.assertEqual(admin["status"], "active")
        self.assertFalse(self.store.needs_setup())

        bob = self.store.register("bob", "鲍勃", "password123")
        self.assertEqual(bob["role"], "viewer")
        self.assertEqual(bob["status"], "pending")
        self.assertEqual(self.store.pending_count(), 1)

        with self.assertRaises(AuthError) as ctx:
            self.store.authenticate("bob", "password123")
        self.assertEqual(ctx.exception.status_code, 403)

        approved = self.store.approve_user(bob["id"], "reviewer", admin["id"])
        self.assertEqual(approved["status"], "active")
        self.assertEqual(approved["role"], "reviewer")
        self.assertEqual(approved["approved_by"], admin["id"])
        self.assertEqual(self.store.pending_count(), 0)

        authed = self.store.authenticate("bob", "password123")
        self.assertEqual(authed["id"], bob["id"])

    def test_duplicate_username_rejected_case_insensitively(self) -> None:
        self.store.register("Alice", "爱丽丝", "password123")
        with self.assertRaises(AuthError) as ctx:
            self.store.register("ALICE", "另一个", "password123")
        self.assertEqual(ctx.exception.status_code, 409)

    def test_session_lifecycle_and_instant_revocation_on_disable_or_reset(self) -> None:
        admin = self.store.register("admin", "管理员", "password123")
        bob = self.store.register("bob", "鲍勃", "password123")
        self.store.approve_user(bob["id"], "reviewer", admin["id"])

        tok = self.store.create_session(bob["id"])
        user = self.store.get_user_by_session(tok)
        self.assertIsNotNone(user)
        self.assertEqual(user["role"], "reviewer")

        # 改角色即时生效
        self.store.update_role(bob["id"], "viewer")
        self.assertEqual(self.store.get_user_by_session(tok)["role"], "viewer")

        # 禁用后立刻踢下线
        self.store.update_status(bob["id"], "disabled")
        self.assertIsNone(self.store.get_user_by_session(tok))

        # 重新启用并登录后，重置密码应踢下线并置 must_change_password
        self.store.update_status(bob["id"], "active")
        tok2 = self.store.create_session(bob["id"])
        self.assertIsNotNone(self.store.get_user_by_session(tok2))
        reset = self.store.reset_password(bob["id"], "newpass999")
        self.assertTrue(reset["must_change_password"])
        self.assertIsNone(self.store.get_user_by_session(tok2))

        # 自行改密保留当前会话、踢掉其他会话
        t_keep = self.store.create_session(bob["id"])
        t_other = self.store.create_session(bob["id"])
        changed = self.store.change_password(bob["id"], "newpass999", "myfinalpass", keep_token=t_keep)
        self.assertFalse(changed["must_change_password"])
        self.assertIsNotNone(self.store.get_user_by_session(t_keep))
        self.assertIsNone(self.store.get_user_by_session(t_other))

    def test_cannot_disable_or_demote_last_active_admin(self) -> None:
        admin = self.store.register("admin", "管理员", "password123")
        with self.assertRaises(AuthError):
            self.store.update_status(admin["id"], "disabled")
        with self.assertRaises(AuthError):
            self.store.update_role(admin["id"], "reviewer")

        # 再提拔一个管理员后，第一个就可以降权或禁用
        bob = self.store.register("bob", "鲍勃", "password123")
        self.store.approve_user(bob["id"], "admin", admin["id"])
        demoted = self.store.update_role(admin["id"], "reviewer")
        self.assertEqual(demoted["role"], "reviewer")

    def test_reject_pending_removes_record_for_reregister(self) -> None:
        self.store.register("admin", "管理员", "password123")
        bob = self.store.register("bob", "鲍勃", "password123")
        self.store.reject_user(bob["id"])
        bob2 = self.store.register("bob", "鲍勃二号", "password123")
        self.assertEqual(bob2["display_name"], "鲍勃二号")
        self.assertEqual(bob2["status"], "pending")


if __name__ == "__main__":
    unittest.main()
