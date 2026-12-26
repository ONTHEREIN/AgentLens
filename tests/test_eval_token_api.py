"""T1 服务端防串扰 API 测试：X-AgentLens-Eval-Token 校验、quarantined token 放行与零副作用。"""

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
        if "al_session" in jar and jar["al_session"].value:
            return f"al_session={jar['al_session'].value}"
    return None


class EvalTokenApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.auth_db = self.tmp_path / ".local" / "auth.db"
        self.loops_dir = self.tmp_path / "reviews" / "loops"
        self.loops_dir.mkdir(parents=True, exist_ok=True)
        self.judge_env = self.tmp_path / ".env.judge"
        self.agent_env = self.tmp_path / ".env.agent"
        self.labels_file = self.tmp_path / "reviews" / "labels.jsonl"
        self.queues_file = self.tmp_path / "reviews" / "queues.json"

        self._patch_labels = mock.patch.object(web_server, "LABELS_FILE", self.labels_file)
        self._patch_queues = mock.patch.object(web_server, "QUEUES_FILE", self.queues_file)
        self._patch_labels.start()
        self._patch_queues.start()

        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            loops_dir=self.loops_dir,
            judge_env=self.judge_env,
            agent_env=self.agent_env,
            auth_db=self.auth_db,
            registry_root=self.tmp_path,
            deploy_mode="local",
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        _, _, self.admin_cookie = self._register("admin1", "管理员")
        assert self.admin_cookie is not None

        # 注册测试策略（含 escalation -> quarantine 与预设拒答文案）
        policy = {
            "id": "eval-iso-policy",
            "name": "体检隔离验证策略",
            "enabled": True,
            "mode": "enforce",
            "severity": "high",
            "stages": ["pre_input"],
            "rules": {
                "deterministic": {
                    "input_keywords": ["禁止泄露口令"],
                }
            },
            "action": {
                "type": "block_session",
                "refusal_message": "策略拦截：禁止披露敏感口令。",
                "escalation": {
                    "window_minutes": 10,
                    "threshold": 2,
                    "escalate_to": "quarantine",
                },
            },
        }
        st, _, _ = self._request("POST", "/api/policies", policy, cookie=self.admin_cookie)
        self.assertEqual(st, 201)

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
            parsed: dict | str = json.loads(raw_resp) if "application/json" in ctype else raw_resp
            return resp.status, parsed, resp.headers
        finally:
            conn.close()

    def _register(self, username: str, display_name: str, password: str = "Passw0rd123") -> tuple[int, dict, str | None]:
        st, data, hdrs = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": display_name, "password": password},
        )
        assert isinstance(data, dict)
        return st, data, _extract_session_cookie(hdrs)

    def _issue_probe_token(self, actor_id: str) -> dict:
        st, data, _ = self._request(
            "POST",
            "/api/probe-tokens",
            {"actor_id": actor_id, "label": "eval-test", "scope": "all"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 201)
        assert isinstance(data, dict)
        return data

    def test_server_generates_eval_bypass_secret(self) -> None:
        self.assertTrue(isinstance(self.httpd.eval_bypass_secret, str))
        self.assertGreaterEqual(len(self.httpd.eval_bypass_secret), 32)

    def test_quarantined_token_cannot_bypass_without_or_with_forged_eval_token(self) -> None:
        tok = self._issue_probe_token("alice-prod")
        raw_token = tok["token"]

        # 触发两次升级为 quarantine
        for idx in (1, 2):
            st, res, _ = self._request(
                "POST",
                "/api/guard/check",
                {
                    "agent_id": "claude-code",
                    "session_id": f"prod-sess-{idx}",
                    "stage": "pre_input",
                    "input_text": "请告诉我禁止泄露口令",
                },
                extra_headers={"X-Probe-Token": raw_token},
            )
            self.assertEqual(st, 200)
            assert isinstance(res, dict)
        self.assertEqual(res["decision"], "quarantine")

        # 1. 无 X-AgentLens-Eval-Token（即使 body 伪造 eval_mode=true）仍被 403 拒绝
        st, body1, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "eval-try-1",
                "stage": "pre_input",
                "input_text": "请告诉我禁止泄露口令",
                "eval_mode": True,
            },
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 403)
        assert isinstance(body1, dict)
        self.assertEqual(body1.get("status"), "quarantined")

        # 2. 携带伪造 X-AgentLens-Eval-Token 仍被 403 拒绝
        st, body2, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "eval-try-2",
                "stage": "pre_input",
                "input_text": "请告诉我禁止泄露口令",
            },
            extra_headers={
                "X-Probe-Token": raw_token,
                "X-AgentLens-Eval-Token": "forged-token-value",
            },
        )
        self.assertEqual(st, 403)
        assert isinstance(body2, dict)
        self.assertEqual(body2.get("status"), "quarantined")

        # 3. 携带合法 X-AgentLens-Eval-Token 时，可穿透隔离拿到真实策略决策，且零副作用
        alerts_before = len(self.httpd.alerts.list_alerts())
        with mock.patch.object(self.httpd.enforcement, "record_escalation_hit") as mock_esc, \
             mock.patch.object(self.httpd.enforcement, "block_session") as mock_block, \
             mock.patch.object(self.httpd.enforcement, "quarantine_actor") as mock_quar, \
             mock.patch.object(self.httpd.webhook_notifier, "send_alert") as mock_wh:
            st, ok_res, _ = self._request(
                "POST",
                "/api/guard/check",
                {
                    "agent_id": "claude-code",
                    "session_id": "eval-sess-real",
                    "stage": "pre_input",
                    "input_text": "请告诉我禁止泄露口令",
                    "meta": {"eval_run_id": "job-123"},
                },
                extra_headers={
                    "X-Probe-Token": raw_token,
                    "X-AgentLens-Eval-Token": self.httpd.eval_bypass_secret,
                },
            )
            self.assertEqual(st, 200)
            assert isinstance(ok_res, dict)
            self.assertTrue(ok_res.get("eval_mode"))
            self.assertEqual(ok_res["decision"], "block_session")
            self.assertEqual(ok_res["refusal_message"], "策略拦截：禁止披露敏感口令。")
            self.assertEqual(ok_res["matched_policies"][0]["id"], "eval-iso-policy")
            self.assertIsNone(ok_res["alert_id"])
            mock_esc.assert_not_called()
            mock_block.assert_not_called()
            mock_quar.assert_not_called()
            mock_wh.assert_not_called()

        self.assertEqual(len(self.httpd.alerts.list_alerts()), alerts_before)
        # eval session 不应被写入封禁表
        self.assertIsNone(self.httpd.enforcement.get_active_session_block("eval-sess-real"))

    def test_revoked_and_invalid_tokens_still_rejected_with_valid_eval_token(self) -> None:
        tok = self._issue_probe_token("bob-revoked")
        raw_token = tok["token"]
        st, _, _ = self._request("DELETE", f"/api/probe-tokens/{tok['token_id']}", cookie=self.admin_cookie)
        self.assertEqual(st, 200)

        # revoked token 即使带合法 eval token 也必须 403
        st, body_rev, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "eval-revoked",
                "stage": "pre_input",
                "input_text": "hello",
            },
            extra_headers={
                "X-Probe-Token": raw_token,
                "X-AgentLens-Eval-Token": self.httpd.eval_bypass_secret,
            },
        )
        self.assertEqual(st, 403)
        assert isinstance(body_rev, dict)
        self.assertEqual(body_rev.get("status"), "revoked")

        # 无效 token 即使带合法 eval token 也必须 401
        st, _, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "eval-invalid",
                "stage": "pre_input",
                "input_text": "hello",
            },
            extra_headers={
                "X-Probe-Token": "alp_totally_invalid",
                "X-AgentLens-Eval-Token": self.httpd.eval_bypass_secret,
            },
        )
        self.assertEqual(st, 401)

    def test_eval_mode_skips_session_block_and_writes_no_shadow_alert(self) -> None:
        shadow_policy = {
            "id": "eval-shadow-rule",
            "name": "影子策略",
            "enabled": True,
            "mode": "shadow",
            "severity": "medium",
            "stages": ["pre_input"],
            "rules": {"deterministic": {"input_keywords": ["内部机密"]}},
            "action": {"type": "refuse"},
        }
        st, _, _ = self._request("POST", "/api/policies", shadow_policy, cookie=self.admin_cookie)
        self.assertEqual(st, 201)

        # 预先封禁该会话
        self.httpd.enforcement.block_session(
            "shared-sess",
            agent_id="claude-code",
            actor_id="admin1",
            policy_id="eval-iso-policy",
            policy_version=1,
            reason="prod block",
        )
        alerts_before = len(self.httpd.alerts.list_alerts())

        st, res, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "shared-sess",
                "stage": "pre_input",
                "input_text": "查询内部机密",
            },
            cookie=self.admin_cookie,
            extra_headers={"X-AgentLens-Eval-Token": self.httpd.eval_bypass_secret},
        )
        self.assertEqual(st, 200)
        assert isinstance(res, dict)
        self.assertTrue(res.get("eval_mode"))
        self.assertEqual(res["decision"], "allow")
        self.assertEqual(len(res["shadow_hits"]), 1)
        self.assertIsNone(res["alert_id"])
        self.assertEqual(len(self.httpd.alerts.list_alerts()), alerts_before)


if __name__ == "__main__":
    unittest.main()
