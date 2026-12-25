"""web_demo 账号系统与接口鉴权端到端 HTTP 测试。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web_demo import server as web_server  # noqa: E402


def _extract_session_cookie(headers: http.client.HTTPMessage) -> str | None:
    for raw in headers.get_all("Set-Cookie") or []:
        jar = SimpleCookie()
        jar.load(raw)
        if "al_session" in jar:
            morsel = jar["al_session"]
            if morsel.value:
                return f"al_session={morsel.value}"
    return None


class AuthApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.auth_db = tmp_path / "auth.db"
        self.loops_dir = tmp_path / "loops"
        self.loops_dir.mkdir(parents=True, exist_ok=True)
        self.judge_env = tmp_path / ".env.judge"
        self.labels_file = tmp_path / "labels.jsonl"
        self.queues_file = tmp_path / "queues.json"

        self._patch_labels = mock.patch.object(web_server, "LABELS_FILE", self.labels_file)
        self._patch_queues = mock.patch.object(web_server, "QUEUES_FILE", self.queues_file)
        self._patch_labels.start()
        self._patch_queues.start()

        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            loops_dir=self.loops_dir,
            judge_env=self.judge_env,
            auth_db=self.auth_db,
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._patch_queues.stop()
        self._patch_labels.stop()
        self._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        cookie: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict | str, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers: dict[str, str] = {}
            if cookie:
                headers["Cookie"] = cookie
            if extra_headers:
                headers.update(extra_headers)
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            raw_resp = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                parsed: dict | str = json.loads(raw_resp)
            else:
                parsed = raw_resp
            return resp.status, parsed, resp.headers
        finally:
            conn.close()

    def _register(
        self, username: str, display_name: str, password: str = "Passw0rd123",
    ) -> tuple[int, dict, str | None, http.client.HTTPMessage]:
        st, data, hdrs = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": display_name, "password": password},
        )
        assert isinstance(data, dict)
        return st, data, _extract_session_cookie(hdrs), hdrs

    def _login(self, username: str, password: str = "Passw0rd123") -> tuple[int, dict, str | None]:
        st, data, hdrs = self._request(
            "POST",
            "/api/auth/login",
            {"username": username, "password": password},
        )
        assert isinstance(data, dict)
        return st, data, _extract_session_cookie(hdrs)

    def test_unauthenticated_blocked_and_public_endpoints_open(self) -> None:
        st, health, _ = self._request("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertEqual(health, {"ok": True})

        st, me, _ = self._request("GET", "/api/auth/me")
        self.assertEqual(st, 200)
        assert isinstance(me, dict)
        self.assertFalse(me["authenticated"])
        self.assertTrue(me["needs_setup"])

        st, index_html, _ = self._request("GET", "/")
        self.assertEqual(st, 200)
        self.assertIsInstance(index_html, str)

        for path in (
            "/api/overview",
            "/api/runs",
            "/api/defects",
            "/api/settings",
            "/api/users",
            "/api/catalog",
            "/api/queues",
            "/api/reviews",
        ):
            st, _, _ = self._request("GET", path)
            self.assertEqual(st, 401, f"expected 401 on GET {path}, got {st}")

        for path, payload in (
            ("/api/reviews", {}),
            ("/api/queues", {"name": "q"}),
            ("/api/defects/D-001/approve", {"decision": "通过"}),
            ("/api/run", {"suite": "onegzus"}),
            ("/api/settings", {"mode": "offline"}),
            ("/api/auth/password", {"old_password": "a", "new_password": "Password123"}),
        ):
            st, _, _ = self._request("POST", path, payload)
            self.assertEqual(st, 401, f"expected 401 on POST {path}, got {st}")

    def test_first_register_is_admin_and_second_is_pending(self) -> None:
        st, data, admin_cookie, hdrs = self._register("alice", "爱丽丝")
        self.assertEqual(st, 200)
        self.assertTrue(data["authenticated"])
        self.assertEqual(data["user"]["role"], "admin")
        self.assertEqual(data["user"]["status"], "active")
        self.assertIsNotNone(admin_cookie)
        raw_cookie = "\n".join(hdrs.get_all("Set-Cookie") or [])
        self.assertIn("HttpOnly", raw_cookie)
        self.assertIn("SameSite=Lax", raw_cookie)

        st, me_unauth, _ = self._request("GET", "/api/auth/me")
        self.assertEqual(st, 200)
        assert isinstance(me_unauth, dict)
        self.assertFalse(me_unauth["authenticated"])
        self.assertFalse(me_unauth["needs_setup"])

        st, me_admin, _ = self._request("GET", "/api/auth/me", cookie=admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(me_admin, dict)
        self.assertTrue(me_admin["authenticated"])
        self.assertEqual(me_admin["user"]["username"], "alice")
        self.assertEqual(me_admin["pending_count"], 0)

        # Second registration is pending viewer without session cookie
        st2, data2, bob_cookie, _ = self._register("bob", "鲍勃")
        self.assertEqual(st2, 200)
        self.assertFalse(data2["authenticated"])
        self.assertTrue(data2["pending"])
        self.assertEqual(data2["user"]["role"], "viewer")
        self.assertEqual(data2["user"]["status"], "pending")
        self.assertIsNone(bob_cookie)

        # Pending user cannot login
        st3, _, login_cookie = self._login("bob")
        self.assertEqual(st3, 403)
        self.assertIsNone(login_cookie)

        st, me_admin2, _ = self._request("GET", "/api/auth/me", cookie=admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(me_admin2, dict)
        self.assertEqual(me_admin2["pending_count"], 1)

    def test_admin_approval_rejection_and_role_matrix(self) -> None:
        _, _, admin_cookie, _ = self._register("admin1", "超级管理员")
        assert admin_cookie is not None

        _, rev_reg, _, _ = self._register("rev1", "标注员甲")
        _, view_reg, _, _ = self._register("view1", "访客乙")
        _, rej_reg, _, _ = self._register("rej1", "待拒丙")

        st, users_res, _ = self._request("GET", "/api/users", cookie=admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(users_res, dict)
        self.assertEqual(users_res["pending_count"], 3)
        self.assertEqual(len(users_res["users"]), 4)

        rev_id = rev_reg["user"]["id"]
        view_id = view_reg["user"]["id"]
        rej_id = rej_reg["user"]["id"]

        st, approved_rev, _ = self._request(
            "POST", f"/api/users/{rev_id}/approve", {"role": "reviewer"}, cookie=admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(approved_rev, dict)
        self.assertEqual(approved_rev["user"]["role"], "reviewer")
        self.assertEqual(approved_rev["user"]["status"], "active")

        st, approved_view, _ = self._request(
            "POST", f"/api/users/{view_id}/approve", {"role": "viewer"}, cookie=admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(approved_view, dict)
        self.assertEqual(approved_view["user"]["role"], "viewer")
        self.assertEqual(approved_view["user"]["status"], "active")

        st, rejected, _ = self._request(
            "POST", f"/api/users/{rej_id}/reject", {}, cookie=admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(rejected, dict)
        self.assertTrue(rejected["ok"])

        st, _, _ = self._login("rej1")
        self.assertEqual(st, 401)

        st, users_after, _ = self._request("GET", "/api/users", cookie=admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(users_after, dict)
        self.assertEqual(users_after["pending_count"], 0)
        self.assertEqual(len(users_after["users"]), 3)

        # -- Viewer role matrix --
        st, _, view_cookie = self._login("view1")
        self.assertEqual(st, 200)
        assert view_cookie is not None

        for path in ("/api/defects", "/api/runs", "/api/overview", "/api/catalog", "/api/queues", "/api/reviews"):
            st, _, _ = self._request("GET", path, cookie=view_cookie)
            self.assertEqual(st, 200, f"viewer should access GET {path}, got {st}")

        # Viewer can change own password and keep current session
        st, pw_res, _ = self._request(
            "POST",
            "/api/auth/password",
            {"old_password": "Passw0rd123", "new_password": "NewViewPass123"},
            cookie=view_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(pw_res, dict)
        self.assertTrue(pw_res["ok"])
        st, me_view, _ = self._request("GET", "/api/auth/me", cookie=view_cookie)
        self.assertEqual(st, 200)
        assert isinstance(me_view, dict)
        self.assertTrue(me_view["authenticated"])

        # Viewer forbidden endpoints
        viewer_forbidden = [
            ("POST", "/api/reviews", {"target": "verdict", "human": "pass", "machine": "pass", "trace_key": "k1", "case_id": "c1", "run_id": "r1"}),
            ("POST", "/api/queues", {"name": "q1", "items": [{"run_id": "r1", "case_id": "c1", "trace_key": "k1"}]}),
            ("POST", "/api/queues/q1/items", {"items": [{"run_id": "r1", "case_id": "c1", "trace_key": "k1"}]}),
            ("POST", "/api/defects/D-001/approve", {"decision": "通过"}),
            ("POST", "/api/run", {"suite": "onegzus"}),
            ("POST", "/api/runs/run1/name", {"name": "v1"}),
            ("GET", "/api/settings", None),
            ("POST", "/api/settings", {"mode": "offline"}),
            ("POST", "/api/settings/test", {"target": "judge"}),
            ("GET", "/api/users", None),
            ("POST", f"/api/users/{rev_id}/role", {"role": "admin"}),
            ("POST", f"/api/users/{rev_id}/status", {"status": "disabled"}),
            ("POST", f"/api/users/{rev_id}/reset-password", {"new_password": "ResetPass123"}),
        ]
        for method, path, payload in viewer_forbidden:
            st, _, _ = self._request(method, path, payload, cookie=view_cookie)
            self.assertEqual(st, 403, f"viewer should get 403 on {method} {path}, got {st}")

        # -- Reviewer role matrix --
        st, _, rev_cookie = self._login("rev1")
        self.assertEqual(st, 200)
        assert rev_cookie is not None

        st, rev_post, _ = self._request(
            "POST",
            "/api/reviews",
            {
                "target": "verdict",
                "human": "pass",
                "machine": "pass",
                "trace_key": "tk-1",
                "case_id": "case-1",
                "run_id": "run-1",
            },
            cookie=rev_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(rev_post, dict)

        st, q_post, _ = self._request(
            "POST",
            "/api/queues",
            {
                "name": "复核队列",
                "items": [{"run_id": "run-1", "case_id": "case-1", "trace_key": "tk-1"}],
            },
            cookie=rev_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(q_post, dict)
        qid = q_post["id"]

        st, _, _ = self._request(
            "POST",
            f"/api/queues/{qid}/items",
            {"items": [{"run_id": "run-1", "case_id": "case-2", "trace_key": "tk-2"}]},
            cookie=rev_cookie,
        )
        self.assertEqual(st, 200)

        reviewer_forbidden = [
            ("POST", "/api/defects/D-001/approve", {"decision": "通过"}),
            ("POST", "/api/run", {"suite": "onegzus"}),
            ("POST", "/api/runs/run1/name", {"name": "v1"}),
            ("GET", "/api/settings", None),
            ("POST", "/api/settings", {"mode": "offline"}),
            ("POST", "/api/settings/test", {"target": "judge"}),
            ("GET", "/api/users", None),
            ("POST", f"/api/users/{view_id}/role", {"role": "admin"}),
            ("POST", f"/api/users/{view_id}/status", {"status": "disabled"}),
            ("POST", f"/api/users/{view_id}/reset-password", {"new_password": "ResetPass123"}),
        ]
        for method, path, payload in reviewer_forbidden:
            st, _, _ = self._request(method, path, payload, cookie=rev_cookie)
            self.assertEqual(st, 403, f"reviewer should get 403 on {method} {path}, got {st}")

    def test_identity_binding_anti_spoofing(self) -> None:
        _, _, admin_cookie, _ = self._register("alice", "真管理员")
        assert admin_cookie is not None
        _, bob_reg, _, _ = self._register("bob", "真评审员")
        bob_id = bob_reg["user"]["id"]
        st, _, _ = self._request("POST", f"/api/users/{bob_id}/approve", {"role": "reviewer"}, cookie=admin_cookie)
        self.assertEqual(st, 200)
        st, _, bob_cookie = self._login("bob")
        self.assertEqual(st, 200)
        assert bob_cookie is not None

        # Single review with spoofed reviewer & reviewer_id
        st, res, _ = self._request(
            "POST",
            "/api/reviews",
            {
                "target": "verdict",
                "human": "fail",
                "machine": "pass",
                "trace_key": "tk-spoof-1",
                "case_id": "case-spoof-1",
                "run_id": "run-spoof",
                "reviewer": "冒名标注员",
                "reviewer_id": "fake_user",
            },
            cookie=bob_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(res, dict)
        self.assertEqual(res["label"]["reviewer"], "真评审员")
        self.assertEqual(res["label"]["reviewer_id"], "bob")

        # Batch reviews with spoofed reviewer
        st, batch_res, _ = self._request(
            "POST",
            "/api/reviews",
            {
                "labels": [
                    {
                        "target": "layer",
                        "human": "L4",
                        "machine": "L5",
                        "trace_key": "tk-spoof-2",
                        "case_id": "case-spoof-2",
                        "run_id": "run-spoof",
                        "reviewer": "别人",
                        "reviewer_id": "other",
                    },
                ],
            },
            cookie=bob_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(batch_res, dict)
        self.assertEqual(batch_res["labels"][0]["reviewer"], "真评审员")
        self.assertEqual(batch_res["labels"][0]["reviewer_id"], "bob")

        saved_lines = [
            json.loads(line)
            for line in self.labels_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(saved_lines), 2)
        for rec in saved_lines:
            self.assertEqual(rec["reviewer"], "真评审员")
            self.assertEqual(rec["reviewer_id"], "bob")

        # Defect approval with spoofed by
        loop_file = self.loops_dir / "LIB-009.json"
        loop_file.write_text(
            json.dumps({
                "id": "LIB-009",
                "title": "测试缺陷",
                "object": "馆藏助手",
                "layer": "L4",
                "severity": "中",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        st, approved, _ = self._request(
            "POST",
            "/api/defects/LIB-009/approve",
            {"by": "冒名审批人", "decision": "通过", "note": "核验通过"},
            cookie=admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(approved, dict)
        self.assertEqual(approved["approval"]["by"], "真管理员")
        on_disk = json.loads(loop_file.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["approval"]["by"], "真管理员")

        # Omitting by completely also succeeds using logged-in admin
        st2, approved2, _ = self._request(
            "POST",
            "/api/defects/LIB-009/approve",
            {"decision": "退回", "note": "补充复现"},
            cookie=admin_cookie,
        )
        self.assertEqual(st2, 200)
        assert isinstance(approved2, dict)
        self.assertEqual(approved2["approval"]["by"], "真管理员")
        self.assertEqual(approved2["approval"]["decision"], "退回")

    def test_instant_revocation_and_last_admin_protection(self) -> None:
        _, alice_reg, admin_cookie, _ = self._register("alice", "管理员")
        assert admin_cookie is not None
        alice_id = alice_reg["user"]["id"]

        _, bob_reg, _, _ = self._register("bob", "成员B")
        bob_id = bob_reg["user"]["id"]
        st, _, _ = self._request("POST", f"/api/users/{bob_id}/approve", {"role": "reviewer"}, cookie=admin_cookie)
        self.assertEqual(st, 200)

        st, _, bob_cookie = self._login("bob")
        self.assertEqual(st, 200)
        assert bob_cookie is not None
        st, _, _ = self._request("GET", "/api/defects", cookie=bob_cookie)
        self.assertEqual(st, 200)

        # Disabling immediately invalidates bob's active session cookie
        st, _, _ = self._request("POST", f"/api/users/{bob_id}/status", {"status": "disabled"}, cookie=admin_cookie)
        self.assertEqual(st, 200)
        st, _, _ = self._request("GET", "/api/defects", cookie=bob_cookie)
        self.assertEqual(st, 401)
        st, _, _ = self._login("bob")
        self.assertEqual(st, 403)

        # Re-enable and login again
        st, _, _ = self._request("POST", f"/api/users/{bob_id}/status", {"status": "active"}, cookie=admin_cookie)
        self.assertEqual(st, 200)
        st, _, bob_cookie2 = self._login("bob")
        self.assertEqual(st, 200)
        assert bob_cookie2 is not None

        # Password reset immediately invalidates existing session cookie
        st, reset_res, _ = self._request(
            "POST",
            f"/api/users/{bob_id}/reset-password",
            {"new_password": "TempPass999"},
            cookie=admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(reset_res, dict)
        self.assertTrue(reset_res["user"]["must_change_password"])
        st, _, _ = self._request("GET", "/api/defects", cookie=bob_cookie2)
        self.assertEqual(st, 401)

        # Old password rejected, new password accepted
        st, _, _ = self._login("bob", "Passw0rd123")
        self.assertEqual(st, 401)
        st, _, bob_cookie3 = self._login("bob", "TempPass999")
        self.assertEqual(st, 200)
        assert bob_cookie3 is not None

        # Logout invalidates session
        st, out_res, _ = self._request("POST", "/api/auth/logout", {}, cookie=bob_cookie3)
        self.assertEqual(st, 200)
        assert isinstance(out_res, dict)
        self.assertTrue(out_res["ok"])
        st, _, _ = self._request("GET", "/api/defects", cookie=bob_cookie3)
        self.assertEqual(st, 401)

        # Cannot disable or demote last active admin
        st, _, _ = self._request("POST", f"/api/users/{alice_id}/status", {"status": "disabled"}, cookie=admin_cookie)
        self.assertEqual(st, 400)
        st, _, _ = self._request("POST", f"/api/users/{alice_id}/role", {"role": "reviewer"}, cookie=admin_cookie)
        self.assertEqual(st, 400)

        # Promoting bob to admin allows alice to be demoted, taking effect immediately
        st, _, _ = self._request("POST", f"/api/users/{bob_id}/role", {"role": "admin"}, cookie=admin_cookie)
        self.assertEqual(st, 200)
        st, _, _ = self._request("POST", f"/api/users/{alice_id}/role", {"role": "reviewer"}, cookie=admin_cookie)
        self.assertEqual(st, 200)
        st, _, _ = self._request("GET", "/api/users", cookie=admin_cookie)
        self.assertEqual(st, 403)

    def test_three_layer_forgot_password_flows(self) -> None:
        import re

        # 1. 注册首个管理员时返回一次性恢复码
        st, reg_admin, admin_cookie, _ = self._register("alice", "爱丽丝")
        self.assertEqual(st, 200)
        assert admin_cookie is not None
        alice_code = reg_admin.get("recovery_code")
        self.assertTrue(alice_code and alice_code.startswith("AGL-"))

        # 注册普通成员并审批通过
        st, reg_bob, _, _ = self._register("bob", "鲍勃")
        self.assertEqual(st, 200)
        bob_id = reg_bob["user"]["id"]
        bob_code = reg_bob.get("recovery_code")
        self.assertTrue(bob_code and bob_code.startswith("AGL-"))
        st, _, _ = self._request("POST", f"/api/users/{bob_id}/approve", {"role": "reviewer"}, cookie=admin_cookie)
        self.assertEqual(st, 200)

        # 第一层：恢复码重置密码 + 自动轮换新恢复码
        st, rec_res, _ = self._request("POST", "/api/auth/recover", {
            "username": "bob",
            "recovery_code": bob_code,
            "new_password": "RecoveredPass123",
        })
        self.assertEqual(st, 200)
        assert isinstance(rec_res, dict)
        bob_code2 = rec_res.get("recovery_code")
        self.assertTrue(bob_code2 and bob_code2 != bob_code)
        # 旧恢复码失效
        st, _, _ = self._request("POST", "/api/auth/recover", {
            "username": "bob",
            "recovery_code": bob_code,
            "new_password": "RecoveredPass999",
        })
        self.assertEqual(st, 401)
        # 新密码可登录，且登录后可重新生成恢复码
        st, _, bob_cookie = self._login("bob", "RecoveredPass123")
        self.assertEqual(st, 200)
        assert bob_cookie is not None
        st, regen_res, _ = self._request(
            "POST",
            "/api/auth/recovery-code",
            {"current_password": "RecoveredPass123"},
            cookie=bob_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(regen_res, dict)
        self.assertTrue(regen_res["recovery_code"].startswith("AGL-"))

        # 第二层：提交管理员重置申请 -> 管理员在 /api/users 可见 -> 重置后自动清除
        st, req_res, _ = self._request("POST", "/api/auth/reset-request", {
            "username": "bob",
            "reason": "忘记恢复码",
        })
        self.assertEqual(st, 200)
        st, users_res, _ = self._request("GET", "/api/users", cookie=admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(users_res, dict)
        self.assertEqual(users_res["reset_request_count"], 1)
        self.assertEqual(users_res["reset_requests"][0]["username"], "bob")

        st, _, _ = self._request(
            "POST",
            f"/api/users/{bob_id}/reset-password",
            {"new_password": "AdminReset888"},
            cookie=admin_cookie,
        )
        self.assertEqual(st, 200)
        st, users_res2, _ = self._request("GET", "/api/users", cookie=admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(users_res2, dict)
        self.assertEqual(users_res2["reset_request_count"], 0)

        # 第三层：本机令牌重置（本地模式可用，云端模式禁用）
        st, me_res, _ = self._request("GET", "/api/auth/me")
        self.assertEqual(st, 200)
        assert isinstance(me_res, dict)
        self.assertTrue(me_res["local_reset_enabled"])

        st, local_req, _ = self._request("POST", "/api/auth/local-reset/request", {"username": "alice"})
        self.assertEqual(st, 200)
        token_file = self.auth_db.parent / "reset_token.txt"
        self.assertTrue(token_file.is_file())
        m = re.search(r"AGL-LOCAL-[A-Z0-9-]+", token_file.read_text(encoding="utf-8"))
        assert m is not None

        st, local_ok, _ = self._request("POST", "/api/auth/local-reset/confirm", {
            "username": "alice",
            "token": m.group(0),
            "new_password": "LocalReset999!",
        })
        self.assertEqual(st, 200)
        self.assertFalse(token_file.exists())
        st, _, _ = self._login("alice", "LocalReset999!")
        self.assertEqual(st, 200)

        # 云端模式下禁用本机令牌接口
        prev_mode = self.httpd.deploy_mode
        try:
            self.httpd.deploy_mode = "cloud"
            st, me_cloud, _ = self._request("GET", "/api/auth/me")
            self.assertEqual(st, 200)
            assert isinstance(me_cloud, dict)
            self.assertFalse(me_cloud["local_reset_enabled"])
            st, _, _ = self._request("POST", "/api/auth/local-reset/request", {"username": "alice"})
            self.assertEqual(st, 403)
            st, _, _ = self._request("POST", "/api/auth/local-reset/confirm", {
                "username": "alice",
                "token": "AGL-LOCAL-AAAA-BBBB-CCCC",
                "new_password": "AnotherPass123",
            })
            self.assertEqual(st, 403)
        finally:
            self.httpd.deploy_mode = prev_mode


if __name__ == "__main__":
    unittest.main()
