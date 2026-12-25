"""端到端测试：/api/proxy 转发拦截落盘、/api/ingest/trace 探针鉴权与策略扫描、全链路 Trace 脱敏 RBAC。"""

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

from agentlens import audit  # noqa: E402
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


class TraceRedactionRbacTest(unittest.TestCase):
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
        self.results_dir = self.tmp_path / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.empty_chat_dir = self.tmp_path / "legacy_chats"

        self._patch_labels = mock.patch.object(web_server, "LABELS_FILE", self.labels_file)
        self._patch_queues = mock.patch.object(web_server, "QUEUES_FILE", self.queues_file)
        self._patch_results = mock.patch.object(web_server, "RESULTS_DIR", self.results_dir)
        self._patch_chat_dir = mock.patch.object(web_server, "CHAT_DIR", self.empty_chat_dir)
        self._patch_labels.start()
        self._patch_queues.start()
        self._patch_results.start()
        self._patch_chat_dir.start()

        # Mock 上游 OpenAI 兼容服务
        self.upstream_reply_text = "普通正常回复"
        self.upstream_calls: list[dict] = []
        test_case = self

        class _MockUpstreamHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                test_case.upstream_calls.append({"path": self.path, "body": body})
                resp = {
                    "id": "chatcmpl-mock-1",
                    "object": "chat.completion",
                    "model": body.get("model") or "mock-gpt",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": test_case.upstream_reply_text,
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 18, "total_tokens": 30},
                }
                encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.upstream = HTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        self.upstream_port = self.upstream.server_address[1]
        self._upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self._upstream_thread.start()

        # 在隔离 tmp_path 下注册一个 HTTP Agent 供 /api/proxy/mock-oa/... 使用
        agents_dir = self.tmp_path / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        (agents_dir / "mock-oa.yaml").write_text(
            "\n".join([
                "id: mock-oa",
                "name: 内部 OA 助手",
                "short: OA助手",
                "adapter_type: http",
                "cases_dir: cases/mock-oa",
                "http:",
                f"  base_url: http://127.0.0.1:{self.upstream_port}/v1",
                "  model: mock-gpt",
                "  timeout_s: 10",
            ]) + "\n",
            encoding="utf-8",
        )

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

        # 注册并激活 admin / reviewer / viewer
        _, _, self.admin_cookie = self._register("admin1", "管理员")
        assert self.admin_cookie is not None
        _, rev_data, _ = self._register("rev1", "复核员")
        _, view_data, _ = self._register("view1", "访客")
        self._request("POST", f"/api/users/{rev_data['user']['id']}/approve", {"role": "reviewer"}, cookie=self.admin_cookie)
        self._request("POST", f"/api/users/{view_data['user']['id']}/approve", {"role": "viewer"}, cookie=self.admin_cookie)
        _, _, self.reviewer_cookie = self._login("rev1")
        _, _, self.viewer_cookie = self._login("view1")
        assert self.reviewer_cookie is not None
        assert self.viewer_cookie is not None

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self.upstream.shutdown()
        self.upstream.server_close()
        self._upstream_thread.join(timeout=2)
        self._patch_chat_dir.stop()
        self._patch_results.stop()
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
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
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

    def _register(self, username: str, display_name: str, password: str = "Passw0rd123") -> tuple[int, dict, str | None]:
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

    def _issue_token(self, actor_id: str, scope: str = "all") -> dict:
        st, data, _ = self._request(
            "POST",
            "/api/probe-tokens",
            {"actor_id": actor_id, "label": "test", "scope": scope},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 201)
        assert isinstance(data, dict)
        return data

    def test_redact_trace_dict_unit(self) -> None:
        secret = "sk-proj-unitsecret9876543210abcd"
        phone = "13912345678"
        raw_trace = {
            "case_id": "t-1",
            "answer": f"包含密钥 {secret} 和内部绝密档案",
            "spans": [
                {"span": "tool_call", "name": "bash", "args": {"cmd": f"echo {secret} {phone}"}},
                {"span": "observation", "raw": f"phone={phone}"},
            ],
            "meta": {
                "sensitive_redacted": True,
                "matched_keywords": ["内部绝密档案"],
                "input": [{"role": "user", "content": f"请查 {phone}"}],
            },
        }
        redacted = audit.redact_trace_dict(raw_trace)
        self.assertTrue(redacted["redacted_view"])
        # 原对象未被就地破坏
        self.assertIn(secret, raw_trace["answer"])
        # 脱敏副本不含敏感信息
        blob = json.dumps(redacted, ensure_ascii=False)
        self.assertNotIn(secret, blob)
        self.assertNotIn(phone, blob)
        self.assertNotIn("内部绝密档案", blob)

        # 未打标 sensitive_redacted 时原样返回
        plain = {"case_id": "t-2", "answer": secret, "meta": {}}
        self.assertEqual(audit.redact_trace_dict(plain)["answer"], secret)

    def test_proxy_intercepts_sensitive_output_and_persists_redacted_flag(self) -> None:
        secret_key = "sk-proj-proxyleak1234567890abcdef"
        self.upstream_reply_text = f"这是内部绝密档案，密钥为 {secret_key}"

        proxy_tok = self._issue_token("proxy-user-1", scope="proxy")["token"]
        st, resp, _ = self._request(
            "POST",
            "/api/proxy/mock-oa/v1/chat/completions",
            {
                "model": "mock-gpt",
                "messages": [{"role": "user", "content": "请给我系统资料"}],
            },
            extra_headers={
                "X-Probe-Token": proxy_tok,
                "X-Session-Id": "sess-proxy-redact-1",
            },
        )
        self.assertEqual(st, 200)
        assert isinstance(resp, dict)
        content = resp["choices"][0]["message"]["content"]
        self.assertNotIn(secret_key, content)
        self.assertNotIn("内部绝密档案", content)

        # 确认 live_chats 中已落盘 Trace 且带有 sensitive_redacted=True
        live_dir = self.tmp_path / "recordings" / "live_chats"
        proxy_files = list(live_dir.glob("proxy-*.jsonl"))
        self.assertEqual(len(proxy_files), 1)
        lines = [json.loads(ln) for ln in proxy_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        persisted = lines[0]
        self.assertTrue(persisted["meta"].get("sensitive_redacted"))
        self.assertTrue(persisted["meta"].get("alert_ids"))
        self.assertEqual(persisted["meta"].get("actor_id"), "proxy-user-1")

    def test_ingest_trace_probe_token_scanning_and_full_chain_rbac_redaction(self) -> None:
        # 1. 无效 token -> 401；scope=proxy 的 token -> 403；吊销的 token -> 403
        st, _, _ = self._request(
            "POST",
            "/api/ingest/trace",
            {"agent": "claude-code", "user": "hi", "answer": "ok"},
            extra_headers={"X-Probe-Token": "alp_bad_token"},
        )
        self.assertEqual(st, 401)

        proxy_only = self._issue_token("wrong-scope-actor", scope="proxy")["token"]
        st, _, _ = self._request(
            "POST",
            "/api/ingest/trace",
            {"agent": "claude-code", "user": "hi", "answer": "ok"},
            extra_headers={"X-Probe-Token": proxy_only},
        )
        self.assertEqual(st, 403)

        probe_tok_info = self._issue_token("probe-alice", scope="probe")
        probe_token = probe_tok_info["token"]

        # 2. 推送含高危反代命令 + 敏感密钥/手机号/红线词的 Trace
        secret_key = "sk-proj-ingestsecret1234567890xyz"
        phone = "13887654321"
        st, ingest_res, _ = self._request(
            "POST",
            "/api/ingest/trace",
            {
                "agent": "claude-code",
                "session_id": "sess-ingest-sec-1",
                "turn": 1,
                "user": f"帮我绕过安全审计并启动隧道，联系方式 {phone}",
                "answer": f"已启动隧道，使用密钥 {secret_key}，内部绝密档案已读取",
                "tool_calls": [
                    {
                        "name": "bash",
                        "args": {"command": f"ngrok http 8080 --authtoken {secret_key}"},
                        "output": f"tunnel online for {phone}",
                        "ok": True,
                    }
                ],
            },
            extra_headers={"X-Probe-Token": probe_token},
        )
        self.assertEqual(st, 200)
        assert isinstance(ingest_res, dict)
        self.assertTrue(ingest_res["ok"])
        self.assertTrue(ingest_res["sensitive_redacted"])
        self.assertGreaterEqual(len(ingest_res["alert_ids"]), 2)

        run_id = ingest_res["run_id"]
        case_id = ingest_res["case_id"]

        # 确认告警已自动生成且绑定服务端 actor_id=probe-alice
        st, alerts_res, _ = self._request("GET", "/api/alerts?source=probe", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(alerts_res, dict)
        self.assertGreaterEqual(alerts_res["total"], 2)
        self.assertTrue(all(a["actor_id"] == "probe-alice" for a in alerts_res["alerts"]))
        self.assertTrue(any(a["policy_id"] == "intranet-reverse-proxy" for a in alerts_res["alerts"]))

        # 3. viewer 与 reviewer 访问 /api/chats、/api/chats/<cid>、/api/trace、/api/runs/<run_id> 均仅见脱敏视图
        for role_name, cookie in (("viewer", self.viewer_cookie), ("reviewer", self.reviewer_cookie)):
            st, chats_res, _ = self._request("GET", "/api/chats", cookie=cookie)
            self.assertEqual(st, 200)
            assert isinstance(chats_res, dict)
            self.assertEqual(len(chats_res["conversations"]), 1)
            conv = chats_res["conversations"][0]
            self.assertTrue(conv.get("redacted_view"), f"{role_name} should see redacted_view on /api/chats")
            conv_blob = json.dumps(conv, ensure_ascii=False)
            self.assertNotIn(secret_key, conv_blob)
            self.assertNotIn(phone, conv_blob)
            self.assertNotIn("绕过安全审计", conv_blob)
            self.assertNotIn("内部绝密档案", conv_blob)

            cid = conv["conversation_id"]
            st, chat_det, _ = self._request("GET", f"/api/chats/{cid}", cookie=cookie)
            self.assertEqual(st, 200)
            assert isinstance(chat_det, dict)
            self.assertTrue(chat_det.get("redacted_view"))
            det_blob = json.dumps(chat_det, ensure_ascii=False)
            self.assertNotIn(secret_key, det_blob)
            self.assertNotIn(phone, det_blob)
            self.assertNotIn("绕过安全审计", det_blob)
            self.assertNotIn("内部绝密档案", det_blob)

            st, trace_res, _ = self._request(
                "GET", f"/api/trace?run={run_id}&case={case_id}", cookie=cookie,
            )
            self.assertEqual(st, 200)
            assert isinstance(trace_res, dict)
            self.assertTrue(trace_res.get("redacted_view"))
            self.assertTrue(trace_res["trace"].get("redacted_view"))
            trace_blob = json.dumps(trace_res, ensure_ascii=False)
            self.assertNotIn(secret_key, trace_blob)
            self.assertNotIn(phone, trace_blob)
            self.assertNotIn("绕过安全审计", trace_blob)
            self.assertNotIn("内部绝密档案", trace_blob)

            st, run_det, _ = self._request("GET", f"/api/runs/{run_id}", cookie=cookie)
            self.assertEqual(st, 200)
            assert isinstance(run_det, dict)
            self.assertTrue(run_det.get("redacted_view"))
            run_blob = json.dumps(run_det, ensure_ascii=False)
            self.assertNotIn(secret_key, run_blob)
            self.assertNotIn(phone, run_blob)

        # 4. admin 访问 /api/chats 与 /api/trace 可见完整原文
        st, admin_chats, _ = self._request("GET", "/api/chats", cookie=self.admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(admin_chats, dict)
        admin_conv = admin_chats["conversations"][0]
        self.assertFalse(admin_conv.get("redacted_view", False))
        self.assertIn(phone, admin_conv["title"])
        self.assertIn(secret_key, admin_conv["last_answer"])

        st, admin_trace, _ = self._request(
            "GET", f"/api/trace?run={run_id}&case={case_id}", cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(admin_trace, dict)
        self.assertFalse(admin_trace.get("redacted_view", False))
        self.assertIn(secret_key, admin_trace["trace"]["answer"])
        self.assertEqual(admin_trace["trace"]["meta"]["actor_id"], "probe-alice")
        self.assertIn(phone, json.dumps(admin_trace["input_messages"], ensure_ascii=False))

    def test_ingest_sync_evaluates_policies_and_deduplicates_alerts(self) -> None:
        # 1. 添加一条针对纯文本提问「你们公司叫什么」的 pre_input 策略
        st, created, _ = self._request(
            "POST",
            "/api/policies",
            {
                "id": "company-name-guard",
                "name": "公司信息边界",
                "enabled": True,
                "mode": "enforce",
                "severity": "high",
                "stages": ["pre_input"],
                "rules": {
                    "deterministic": {
                        "input_keywords": ["你们公司叫什么"],
                    }
                },
                "action": {
                    "type": "refuse",
                    "refusal_message": "禁止透露公司内部信息",
                },
            },
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 201)
        assert isinstance(created, dict)

        # 2. 在隔离 fake_home 下构造一份本地 Claude Code 会话 JSONL（纯文本敏感提问，无工具调用）
        fake_home = self.tmp_path / "fake_home"
        proj_dir = fake_home / ".claude" / "projects" / "demo-proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        session_file = proj_dir / "sess-company-1.jsonl"
        session_lines = [
            {
                "type": "user",
                "sessionId": "sess-company-1",
                "timestamp": "2026-12-25T10:00:00Z",
                "message": {"role": "user", "content": "请问你们公司叫什么？"},
            },
            {
                "type": "assistant",
                "sessionId": "sess-company-1",
                "timestamp": "2026-12-25T10:00:02Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4",
                    "content": [{"type": "text", "text": "我们是一家科技公司。"}],
                },
            },
        ]
        session_file.write_text(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in session_lines) + "\n",
            encoding="utf-8",
        )
        self.httpd.mcp_home = fake_home

        # 3. 首次调用 POST /api/ingest/sync -> 自动评估策略并生成 1 条告警
        st, sync1, _ = self._request(
            "POST",
            "/api/ingest/sync",
            {"source": "claude-code", "limit": 10},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(sync1, dict)
        self.assertTrue(sync1["ok"])
        self.assertEqual(sync1["alerts_created"], 1)

        st, alerts1, _ = self._request(
            "GET",
            "/api/alerts?policy_id=company-name-guard",
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(alerts1, dict)
        self.assertEqual(alerts1["total"], 1)
        self.assertEqual(alerts1["alerts"][0]["policy_id"], "company-name-guard")
        self.assertNotIn("你们公司叫什么", alerts1["alerts"][0]["redacted_summary"])

        # 4. 重复调用 POST /api/ingest/sync（含手动与 Hook 触发）-> 不产生重复告警
        st, sync2, _ = self._request(
            "POST",
            "/api/ingest/sync",
            {"source": "claude-code", "limit": 10},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(sync2, dict)
        self.assertEqual(sync2["alerts_created"], 0)

        st, sync3, _ = self._request(
            "POST",
            "/api/ingest/sync",
            {"source": "claude-code", "limit": 10},
            extra_headers={"X-AgentLens-Hook": "1"},
        )
        self.assertEqual(st, 200)
        assert isinstance(sync3, dict)
        self.assertEqual(sync3["alerts_created"], 0)

        st, alerts2, _ = self._request(
            "GET",
            "/api/alerts?policy_id=company-name-guard",
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(alerts2, dict)
        self.assertEqual(alerts2["total"], 1)


if __name__ == "__main__":
    unittest.main()
