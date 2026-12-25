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

    def test_recovery_code_register_recover_and_rotate(self) -> None:
        admin = self.store.register("admin", "管理员", "password123")
        code1 = admin.get("recovery_code")
        self.assertTrue(code1 and code1.startswith("AGL-"))
        self.assertTrue(admin["has_recovery_code"])

        tok = self.store.create_session(admin["id"])
        # 支持忽略大小写与连字符输入
        relaxed = code1.lower().replace("-", " ")
        updated, code2 = self.store.recover_with_code("admin", relaxed, "NewPass456!")
        self.assertNotEqual(code1, code2)
        self.assertFalse(updated["must_change_password"])
        self.assertIsNone(self.store.get_user_by_session(tok))

        # 旧恢复码失效，新密码生效
        with self.assertRaises(AuthError) as ctx:
            self.store.recover_with_code("admin", code1, "AnotherPass99")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(self.store.authenticate("admin", "NewPass456!")["id"], admin["id"])

        # 登录后凭当前密码重新生成恢复码
        _, code3 = self.store.regenerate_recovery_code(admin["id"], "NewPass456!")
        self.assertNotEqual(code2, code3)
        with self.assertRaises(AuthError):
            self.store.recover_with_code("admin", code2, "AnotherPass99")
        _, code4 = self.store.recover_with_code("admin", code3, "FinalPass789!")
        self.assertTrue(code4.startswith("AGL-"))

    def test_password_reset_requests_dedup_dismiss_and_auto_resolve(self) -> None:
        admin = self.store.register("admin", "管理员", "password123")
        bob = self.store.register("bob", "鲍勃", "password123")
        self.store.approve_user(bob["id"], "reviewer", admin["id"])

        # 不存在的用户静默返回 None，不泄露用户名
        self.assertIsNone(self.store.create_reset_request("ghost", "hi"))
        self.assertEqual(self.store.pending_reset_request_count(), 0)

        # 重复提交去重更新
        r1 = self.store.create_reset_request("bob", "第一次")
        r2 = self.store.create_reset_request("bob", "第二次更新")
        assert r1 is not None and r2 is not None
        self.assertEqual(r1["id"], r2["id"])
        self.assertEqual(r2["reason"], "第二次更新")
        self.assertEqual(self.store.pending_reset_request_count(), 1)

        # 管理员重置密码后自动标记为已处理
        self.store.reset_password(bob["id"], "TempReset999", handler_id=admin["id"])
        self.assertEqual(self.store.pending_reset_request_count(), 0)

        # 再次提交并忽略
        r3 = self.store.create_reset_request("bob", "又忘了")
        assert r3 is not None
        self.store.dismiss_reset_request(r3["id"], admin["id"])
        self.assertEqual(self.store.pending_reset_request_count(), 0)

    def test_local_reset_token_lifecycle_and_cli_reset(self) -> None:
        import re
        from agentlens.auth import main as auth_main

        admin = self.store.register("admin", "管理员", "password123")
        tok = self.store.create_session(admin["id"])
        info = self.store.create_local_reset_token("admin")
        token_file = Path(info["token_file"])
        self.assertTrue(token_file.is_file())
        m = re.search(r"AGL-LOCAL-[A-Z0-9-]+", token_file.read_text(encoding="utf-8"))
        self.assertIsNotNone(m)
        assert m is not None

        # 错误令牌被拒绝
        with self.assertRaises(AuthError) as ctx:
            self.store.confirm_local_reset("admin", "AGL-LOCAL-AAAA-BBBB-CCCC", "ResetPass123!")
        self.assertEqual(ctx.exception.status_code, 401)

        # 正确令牌成功重置并删除令牌文件
        updated = self.store.confirm_local_reset("admin", m.group(0), "ResetPass123!")
        self.assertFalse(updated["must_change_password"])
        self.assertFalse(token_file.exists())
        self.assertIsNone(self.store.get_user_by_session(tok))
        self.assertEqual(self.store.authenticate("admin", "ResetPass123!")["id"], admin["id"])

        # CLI reset-password
        rc = auth_main([
            "reset-password",
            "--db", str(self.db_path),
            "--username", "admin",
            "--password", "CliPass888!",
            "--no-force-change",
        ])
        self.assertEqual(rc, 0)
        self.assertFalse(self.store.authenticate("admin", "CliPass888!")["must_change_password"])


if __name__ == "__main__":
    unittest.main()
