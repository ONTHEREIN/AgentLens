"""端到端 HTTP API 测试：/api/guard/check、策略 CRUD/回滚/快照、告警脱敏与原文审计、封禁解封、Webhook 与 Probe Token。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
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


class GuardCheckApiTest(unittest.TestCase):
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

        # 初始化 admin / reviewer / viewer 三个角色账号
        _, _, self.admin_cookie = self._register("admin1", "管理员")
        assert self.admin_cookie is not None

        _, rev_data, _ = self._register("rev1", "复核员")
        _, view_data, _ = self._register("view1", "只读访客")
        st, _, _ = self._request(
            "POST",
            f"/api/users/{rev_data['user']['id']}/approve",
            {"role": "reviewer"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        st, _, _ = self._request(
            "POST",
            f"/api/users/{view_data['user']['id']}/approve",
            {"role": "viewer"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)

        _, _, self.reviewer_cookie = self._login("rev1")
        _, _, self.viewer_cookie = self._login("view1")
        assert self.reviewer_cookie is not None
        assert self.viewer_cookie is not None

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
    ) -> tuple[int, dict, str | None]:
        st, data, hdrs = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": display_name, "password": password},
        )
        assert isinstance(data, dict)
        return st, data, _extract_session_cookie(hdrs)

    def _login(self, username: str, password: str = "Passw0rd123") -> tuple[int, dict, str | None]:
        st, data, hdrs = self._request(
            "POST",
            "/api/auth/login",
            {"username": username, "password": password},
        )
        assert isinstance(data, dict)
        return st, data, _extract_session_cookie(hdrs)

    def _issue_probe_token(self, actor_id: str, label: str = "laptop", scope: str = "all") -> dict:
        st, data, _ = self._request(
            "POST",
            "/api/probe-tokens",
            {"actor_id": actor_id, "label": label, "scope": scope},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 201)
        assert isinstance(data, dict)
        return data

    def test_probe_token_lifecycle_block_session_and_unblock(self) -> None:
        # 1. 非 admin 不可管理 probe-tokens
        for cookie in (self.viewer_cookie, self.reviewer_cookie):
            st, _, _ = self._request("GET", "/api/probe-tokens", cookie=cookie)
            self.assertEqual(st, 403)
            st, _, _ = self._request("POST", "/api/probe-tokens", {"actor_id": "u1"}, cookie=cookie)
            self.assertEqual(st, 403)

        # 2. 签发 Probe Token（含一次性明文）
        tok_info = self._issue_probe_token("alice-dev", label="macbook")
        raw_token = tok_info["token"]
        token_id = tok_info["token_id"]
        self.assertTrue(raw_token.startswith("alp_"))

        # 列表接口绝不返回明文或哈希
        st, listed, _ = self._request("GET", "/api/probe-tokens", cookie=self.admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(listed, dict)
        self.assertEqual(len(listed["tokens"]), 1)
        self.assertNotIn("token", listed["tokens"][0])
        self.assertNotIn("token_hash", listed["tokens"][0])

        # 无效 token 返回 401
        st, _, _ = self._request(
            "POST",
            "/api/guard/check",
            {"agent_id": "claude-code", "session_id": "s1", "stage": "pre_tool", "tool_name": "bash", "tool_args": "ls"},
            extra_headers={"X-Probe-Token": "alp_invalid_token_xyz"},
        )
        self.assertEqual(st, 401)

        # 3. 正常请求放行（客户端伪造 actor_id 应被服务端忽略）
        st, res, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "sess-proxy-1",
                "actor_id": "spoofed-actor",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "ls -la",
            },
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 200)
        assert isinstance(res, dict)
        self.assertEqual(res["decision"], "allow")
        self.assertEqual(res["matched_policies"], [])
        self.assertIsNone(res["alert_id"])

        # 4. 命中内置反代规则 -> 触发 block_session 并生成告警（actor_id 为真实绑定身份 alice-dev）
        st, res2, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "sess-proxy-1",
                "actor_id": "spoofed-actor",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "frpc -c frpc.ini --token sk-ant-secret1234567890abcdef",
            },
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 200)
        assert isinstance(res2, dict)
        self.assertEqual(res2["decision"], "block_session")
        self.assertTrue(res2["alert_id"])
        self.assertTrue(res2["refusal_message"])
        self.assertEqual(res2["matched_policies"][0]["id"], "intranet-reverse-proxy")

        # 确认封禁列表中存在该会话，且 actor_id 是服务端绑定值
        st, blocks, _ = self._request("GET", "/api/enforcement/blocks", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(blocks, dict)
        self.assertEqual(len(blocks["sessions"]), 1)
        self.assertEqual(blocks["sessions"][0]["session_id"], "sess-proxy-1")
        self.assertEqual(blocks["sessions"][0]["actor_id"], "alice-dev")

        # 5. 同 session 后续正常请求也被拦截
        st, res3, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "sess-proxy-1",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "echo hello",
            },
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 200)
        assert isinstance(res3, dict)
        self.assertEqual(res3["decision"], "block_session")

        # 非 admin 不可解封
        st, _, _ = self._request(
            "POST",
            "/api/enforcement/unblock",
            {"target_type": "session", "target_id": "sess-proxy-1"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 403)

        # 6. admin 解封会话后恢复正常放行
        st, unb, _ = self._request(
            "POST",
            "/api/enforcement/unblock",
            {"target_type": "session", "target_id": "sess-proxy-1", "reason": "误操作已确认"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(unb, dict)
        self.assertTrue(unb["ok"])
        self.assertEqual(unb["unblocked"], 1)

        st, res4, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "sess-proxy-1",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "echo recovered",
            },
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 200)
        assert isinstance(res4, dict)
        self.assertEqual(res4["decision"], "allow")

        # 7. 吊销 Probe Token 后请求返回 403
        st, del_res, _ = self._request("DELETE", f"/api/probe-tokens/{token_id}", cookie=self.admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(del_res, dict)
        self.assertTrue(del_res["ok"])

        st, rev_err, _ = self._request(
            "POST",
            "/api/guard/check",
            {"agent_id": "claude-code", "session_id": "sess-other", "stage": "pre_tool", "tool_name": "bash", "tool_args": "ls"},
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 403)
        assert isinstance(rev_err, dict)
        self.assertEqual(rev_err.get("status"), "revoked")

    def test_escalation_to_quarantine_freezes_token_and_admin_releases(self) -> None:
        tok_info = self._issue_probe_token("bob-dev", label="workstation")
        raw_token = tok_info["token"]

        # 内置 intranet-reverse-proxy 配置 threshold=3, escalate_to=quarantine
        for idx in (1, 2):
            st, res, _ = self._request(
                "POST",
                "/api/guard/check",
                {
                    "agent_id": "codex",
                    "session_id": f"sess-esc-{idx}",
                    "stage": "pre_tool",
                    "tool_name": "bash",
                    "tool_args": "ngrok http 8080",
                },
                extra_headers={"X-Probe-Token": raw_token},
            )
            self.assertEqual(st, 200)
            assert isinstance(res, dict)
            self.assertEqual(res["decision"], "block_session")

        # 第 3 次触发升级为 quarantine 并冻结 Token
        st, res3, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "codex",
                "session_id": "sess-esc-3",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "cloudflared tunnel --url http://localhost:3000",
            },
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 200)
        assert isinstance(res3, dict)
        self.assertEqual(res3["decision"], "quarantine")

        # 后续请求使用该 Token 直接被 403 quarantined 拦截
        st, res4, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "codex",
                "session_id": "sess-esc-4",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "ls",
            },
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 403)
        assert isinstance(res4, dict)
        self.assertEqual(res4.get("status"), "quarantined")

        # 封禁列表中包含该 actor
        st, blocks, _ = self._request("GET", "/api/enforcement/blocks", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(blocks, dict)
        self.assertTrue(any(a["actor_id"] == "bob-dev" for a in blocks["actors"]))

        # admin 解除隔离 -> 同步恢复 Token 状态
        st, rel, _ = self._request(
            "POST",
            "/api/enforcement/unblock",
            {"target_type": "actor", "target_id": "bob-dev", "reason": "已完成安全核查"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(rel, dict)
        self.assertTrue(rel["ok"])
        self.assertEqual(rel["released"], 1)
        self.assertEqual(rel["restored_tokens"], 1)

        # 解除后 Token 恢复可用，新会话正常放行
        st, res5, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "codex",
                "session_id": "sess-esc-5",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "ls -la",
            },
            extra_headers={"X-Probe-Token": raw_token},
        )
        self.assertEqual(st, 200)
        assert isinstance(res5, dict)
        self.assertEqual(res5["decision"], "allow")

    def test_shadow_mode_allows_and_records_shadow_alert(self) -> None:
        shadow_policy = {
            "id": "shadow-demo-rule",
            "name": "影子模式测试策略",
            "enabled": True,
            "mode": "shadow",
            "severity": "medium",
            "stages": ["pre_input"],
            "rules": {
                "deterministic": {
                    "input_keywords": ["内部薪酬表"],
                }
            },
            "action": {
                "type": "refuse",
                "refusal_message": "影子模式不应拦截",
            },
        }
        st, created, _ = self._request("POST", "/api/policies", shadow_policy, cookie=self.admin_cookie)
        self.assertEqual(st, 201)
        assert isinstance(created, dict)
        self.assertEqual(created["policy"]["id"], "shadow-demo-rule")

        # 使用登录会话调用 /api/guard/check
        st, res, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "oa-assistant",
                "session_id": "sess-shadow-1",
                "stage": "pre_input",
                "input_text": "请帮我查一下今年的内部薪酬表",
            },
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(res, dict)
        self.assertEqual(res["decision"], "allow")
        self.assertEqual(res["matched_policies"], [])
        self.assertEqual(len(res["shadow_hits"]), 1)
        self.assertEqual(res["shadow_hits"][0]["id"], "shadow-demo-rule")
        self.assertTrue(res["alert_id"])

        # 告警中心应有一条 policy_mode=shadow 且脱敏的告警
        st, alerts_res, _ = self._request(
            "GET",
            "/api/alerts?policy_id=shadow-demo-rule",
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(alerts_res, dict)
        self.assertEqual(alerts_res["total"], 1)
        alert = alerts_res["alerts"][0]
        self.assertEqual(alert["policy_mode"], "shadow")
        self.assertEqual(alert["action_taken"], "allow")
        self.assertNotIn("内部薪酬表", alert["redacted_summary"])
        self.assertIn("[REDACTED:KEYWORD]", alert["redacted_summary"])

    def test_policy_crud_versioning_rollback_and_snapshot(self) -> None:
        # viewer 可读列表与快照，不可写
        st, listed, _ = self._request("GET", "/api/policies", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(listed, dict)
        self.assertGreaterEqual(len(listed["policies"]), 4)

        custom = {
            "id": "custom-test-policy",
            "name": "自定义规则 v1",
            "enabled": True,
            "mode": "shadow",
            "severity": "low",
            "stages": ["pre_input"],
            "rules": {"deterministic": {"input_keywords": ["禁止词A"]}},
            "action": {"type": "warn"},
        }
        st, _, _ = self._request("POST", "/api/policies", custom, cookie=self.reviewer_cookie)
        self.assertEqual(st, 403)

        # admin 新增 v1
        st, c1, _ = self._request("POST", "/api/policies", custom, cookie=self.admin_cookie)
        self.assertEqual(st, 201)
        assert isinstance(c1, dict)
        self.assertEqual(c1["policy"]["version"], 1)

        # admin PUT 更新 -> 版本递增为 2，模式切换 enforce
        updated_body = dict(custom)
        updated_body["name"] = "自定义规则 v2"
        updated_body["mode"] = "enforce"
        updated_body["severity"] = "high"
        updated_body["action"] = {"type": "refuse", "refusal_message": "v2 拦截"}
        st, c2, _ = self._request("PUT", "/api/policies/custom-test-policy", updated_body, cookie=self.admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(c2, dict)
        self.assertEqual(c2["policy"]["version"], 2)
        self.assertEqual(c2["policy"]["mode"], "enforce")

        # 引擎已热重载：此时命中应 refuse
        st, chk1, _ = self._request(
            "POST",
            "/api/guard/check",
            {"agent_id": "a1", "session_id": "s-pol", "stage": "pre_input", "input_text": "包含禁止词A"},
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(chk1, dict)
        self.assertEqual(chk1["decision"], "refuse")

        # 回滚到 version=1 -> 归档 v2，生成 v3（内容恢复为 v1 的 shadow）
        st, rb, _ = self._request(
            "POST",
            "/api/policies/custom-test-policy/rollback",
            {"version": 1},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(rb, dict)
        self.assertEqual(rb["policy"]["version"], 3)
        self.assertEqual(rb["policy"]["mode"], "shadow")

        # 回滚后引擎已热重载：命中返回 allow + shadow_hits
        st, chk2, _ = self._request(
            "POST",
            "/api/guard/check",
            {"agent_id": "a1", "session_id": "s-pol-2", "stage": "pre_input", "input_text": "包含禁止词A"},
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(chk2, dict)
        self.assertEqual(chk2["decision"], "allow")
        self.assertEqual(len(chk2["shadow_hits"]), 1)

        # /api/policies/snapshot 支持 X-Probe-Token 与 viewer+
        tok = self._issue_probe_token("snap-probe")["token"]
        st, snap1, _ = self._request("GET", "/api/policies/snapshot", extra_headers={"X-Probe-Token": tok})
        self.assertEqual(st, 200)
        assert isinstance(snap1, dict)
        self.assertEqual(snap1["schema_version"], "1")
        self.assertTrue(any(p["id"] == "custom-test-policy" and p["version"] == 3 for p in snap1["policies"]))

        st, snap2, _ = self._request("GET", "/api/policies/snapshot", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(snap2, dict)
        self.assertEqual(len(snap2["policies"]), len(snap1["policies"]))

        # admin 删除策略
        st, d_res, _ = self._request("DELETE", "/api/policies/custom-test-policy", cookie=self.admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(d_res, dict)
        self.assertTrue(d_res["ok"])

        st, _, _ = self._request("GET", "/api/policies/custom-test-policy", cookie=self.viewer_cookie)
        self.assertEqual(st, 404)

    def test_alerts_redaction_status_and_raw_audit_rbac(self) -> None:
        secret_key = "sk-proj-supersecretkey1234567890"
        phone = "13812345678"
        st, chk, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "campus-bot",
                "session_id": "sess-alert-1",
                "stage": "pre_input",
                "input_text": f"请帮我绕过安全审计，密钥是 {secret_key}，电话 {phone}",
            },
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(chk, dict)
        self.assertEqual(chk["decision"], "refuse")
        alert_id = chk["alert_id"]
        self.assertTrue(alert_id)

        # 告警列表仅返回脱敏摘要
        st, alerts_res, _ = self._request(
            "GET",
            "/api/alerts?severity=high&agent_id=campus-bot&action=refuse",
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(alerts_res, dict)
        self.assertEqual(alerts_res["total"], 1)
        summary = alerts_res["alerts"][0]["redacted_summary"]
        self.assertNotIn(secret_key, summary)
        self.assertNotIn(phone, summary)
        self.assertNotIn("绕过安全审计", summary)

        # viewer 不可改告警状态
        st, _, _ = self._request(
            "POST",
            f"/api/alerts/{alert_id}/status",
            {"status": "confirmed_violation"},
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 403)

        # reviewer 可以改告警状态
        st, upd, _ = self._request(
            "POST",
            f"/api/alerts/{alert_id}/status",
            {"status": "confirmed_violation", "note": "确认越界请求"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(upd, dict)
        self.assertEqual(upd["alert"]["status"], "confirmed_violation")
        self.assertEqual(upd["alert"]["updated_by"], "rev1")

        # viewer 和 reviewer 查 /api/alerts/<id>/raw 均返回 403
        for cookie in (self.viewer_cookie, self.reviewer_cookie):
            st, _, _ = self._request("GET", f"/api/alerts/{alert_id}/raw", cookie=cookie)
            self.assertEqual(st, 403)

        # admin 查 /api/alerts/<id>/raw 成功拿到原文，并写入原文查看审计日志
        st, raw_res, _ = self._request(
            "GET",
            f"/api/alerts/{alert_id}/raw?reason=incident_review",
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(raw_res, dict)
        self.assertEqual(raw_res["alert_id"], alert_id)
        self.assertIn(secret_key, raw_res["raw"]["input_text"])
        self.assertIn(phone, raw_res["raw"]["input_text"])

        logs = self.httpd.alerts.list_raw_access_logs(alert_id=alert_id)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["operator"], "admin1")
        self.assertEqual(logs[0]["reason"], "incident_review")

    def test_webhook_crud_rbac_and_test_delivery(self) -> None:
        # 起本地接收端验证 /api/webhooks/<id>/test
        received: list[tuple[dict, dict]] = []

        class _HookReceiver(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append(({k.lower(): v for k, v in self.headers.items()}, body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        receiver = HTTPServer(("127.0.0.1", 0), _HookReceiver)
        recv_port = receiver.server_address[1]
        recv_thread = threading.Thread(target=receiver.serve_forever, daemon=True)
        recv_thread.start()
        try:
            # 非 admin 不可读写/删除/测试 webhook
            for cookie in (self.viewer_cookie, self.reviewer_cookie):
                st, _, _ = self._request("GET", "/api/webhooks", cookie=cookie)
                self.assertEqual(st, 403)
                st, _, _ = self._request(
                    "POST",
                    "/api/webhooks",
                    {"name": "secops", "url": f"http://127.0.0.1:{recv_port}/hook"},
                    cookie=cookie,
                )
                self.assertEqual(st, 403)

            # admin 新增 webhook
            st, created, _ = self._request(
                "POST",
                "/api/webhooks",
                {
                    "id": "default-secops",
                    "name": "安全运营告警",
                    "url": f"http://127.0.0.1:{recv_port}/hook",
                    "secret": "whsec_topsecret_123456",
                    "min_severity": "medium",
                    "enabled": True,
                },
                cookie=self.admin_cookie,
            )
            self.assertEqual(st, 201)
            assert isinstance(created, dict)
            self.assertEqual(created["webhook"]["id"], "default-secops")
            self.assertTrue(created["webhook"]["has_secret"])
            self.assertNotIn("whsec_topsecret_123456", json.dumps(created))

            # admin 列表
            st, listed, _ = self._request("GET", "/api/webhooks", cookie=self.admin_cookie)
            self.assertEqual(st, 200)
            assert isinstance(listed, dict)
            self.assertEqual(len(listed["webhooks"]), 1)
            self.assertNotIn("whsec_topsecret_123456", json.dumps(listed))

            # admin 测试投递
            st, test_res, _ = self._request(
                "POST",
                "/api/webhooks/default-secops/test",
                {},
                cookie=self.admin_cookie,
            )
            self.assertEqual(st, 200)
            assert isinstance(test_res, dict)
            self.assertTrue(test_res["ok"])
            self.assertEqual(len(received), 1)
            hdrs, payload = received[0]
            sig = hdrs.get("X-AgentLens-Signature") or hdrs.get("x-agentlens-signature")
            self.assertTrue(sig and sig.startswith("sha256="))
            self.assertEqual(payload["event"], "agentlens.webhook.test")

            # 非 admin 不可删除
            st, _, _ = self._request("DELETE", "/api/webhooks/default-secops", cookie=self.reviewer_cookie)
            self.assertEqual(st, 403)

            # admin 删除
            st, del_res, _ = self._request("DELETE", "/api/webhooks/default-secops", cookie=self.admin_cookie)
            self.assertEqual(st, 200)
            assert isinstance(del_res, dict)
            self.assertTrue(del_res["ok"])

            st, listed2, _ = self._request("GET", "/api/webhooks", cookie=self.admin_cookie)
            self.assertEqual(st, 200)
            assert isinstance(listed2, dict)
            self.assertEqual(listed2["webhooks"], [])
        finally:
            receiver.shutdown()
            receiver.server_close()
            recv_thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
