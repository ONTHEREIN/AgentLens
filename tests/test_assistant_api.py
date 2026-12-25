"""web_demo AI 助手 HTTP/SSE API 与宿主适配器集成测试。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.assistant import AssistantTurn, ToolCall  # noqa: E402
from agentlens.policy.alerts import AlertStore  # noqa: E402
from agentlens.registry import AgentRegistry  # noqa: E402
from web_demo import server as web_server  # noqa: E402

ENV_KEYS = (
    "AGENTLENS_JUDGE_API_KEY",
    "AGENTLENS_JUDGE_MODEL",
    "AGENTLENS_JUDGE_BASE_URL",
    "AGENTLENS_JUDGE_PROTOCOL",
    "AGENTLENS_ASSISTANT_API_KEY",
    "AGENTLENS_ASSISTANT_MODEL",
    "AGENTLENS_ASSISTANT_BASE_URL",
    "AGENTLENS_ASSISTANT_PROTOCOL",
)


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    cur_event = ""
    cur_data: list[str] = []
    for line in raw.splitlines():
        if not line.strip():
            if cur_event:
                joined = "\n".join(cur_data)
                events.append((cur_event, json.loads(joined) if joined else {}))
            cur_event = ""
            cur_data = []
            continue
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            cur_data.append(line.split(":", 1)[1].strip())
    if cur_event:
        joined = "\n".join(cur_data)
        events.append((cur_event, json.loads(joined) if joined else {}))
    return events


def _write_agent_yaml(root: Path, agent_id: str = "demo_bot") -> None:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (root / "cases" / agent_id).mkdir(parents=True, exist_ok=True)
    (agents_dir / f"{agent_id}.yaml").write_text(
        f"""id: {agent_id}
name: Demo Bot
short: Demo
adapter_type: builtin
builtin_adapter: campus_copilot
cases_dir: cases/{agent_id}
enabled: true
""",
        encoding="utf-8",
    )


class AssistantApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.results_dir = self.root / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.labels_file = self.root / "reviews" / "labels.jsonl"
        self.loops_dir = self.root / "reviews" / "loops"
        self.loops_dir.mkdir(parents=True, exist_ok=True)
        self.judge_env = self.root / ".env.judge"
        self.assistant_env = self.root / ".env.assistant"
        self.assistant_db = self.root / ".local" / "assistant.db"
        self.auth_db = self.root / ".local" / "auth.db"
        self.index_db = self.root / ".local" / "index.db"
        _write_agent_yaml(self.root, "demo_bot")

        self._saved_paths = (
            web_server.RESULTS_DIR,
            web_server.LABELS_FILE,
            web_server.LOOPS_DIR,
        )
        web_server.RESULTS_DIR = self.results_dir
        web_server.LABELS_FILE = self.labels_file
        web_server.LOOPS_DIR = self.loops_dir

        self.registry = AgentRegistry(self.root)
        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            None,
            loops_dir=self.loops_dir,
            judge_env=self.judge_env,
            assistant_env=self.assistant_env,
            assistant_db=self.assistant_db,
            auth_db=self.auth_db,
            index_db=self.index_db,
            registry=self.registry,
            registry_root=self.root,
            deploy_mode="local",
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        self.admin_cookie, self.admin_user = self._register_and_login("admin", "管理员", "AdminPassword123")
        self.reviewer_cookie, self.reviewer_user = self._create_user("rev1", "评审员", "RevPassword123", "reviewer")
        self.viewer_cookie, self.viewer_user = self._create_user("view1", "访客", "ViewPassword123", "viewer")

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        (
            web_server.RESULTS_DIR,
            web_server.LABELS_FILE,
            web_server.LOOPS_DIR,
        ) = self._saved_paths
        self._tmp.cleanup()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _extract_cookie(self, headers: http.client.HTTPMessage) -> str | None:
        for hdr in headers.get_all("Set-Cookie") or []:
            jar = SimpleCookie()
            jar.load(hdr)
            if "al_session" in jar and jar["al_session"].value:
                return f"al_session={jar['al_session'].value}"
        return None

    def _request_raw(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        cookie: str | None = None,
    ) -> tuple[int, str, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers: dict[str, str] = {}
            active_cookie = self.admin_cookie if cookie is None else cookie
            if active_cookie:
                headers["Cookie"] = active_cookie
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            text = resp.read().decode("utf-8")
            return resp.status, text, resp.headers
        finally:
            conn.close()

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        cookie: str | None = None,
    ) -> tuple[int, dict]:
        st, text, _ = self._request_raw(method, path, body, cookie=cookie)
        return st, json.loads(text) if text else {}

    def _register_and_login(self, username: str, display_name: str, password: str) -> tuple[str, dict]:
        st, text, hdrs = self._request_raw(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": display_name, "password": password},
            cookie="",
        )
        self.assertEqual(st, 200, text)
        cookie = self._extract_cookie(hdrs)
        assert cookie is not None
        return cookie, json.loads(text)["user"]

    def _create_user(self, username: str, display_name: str, password: str, role: str) -> tuple[str, dict]:
        st, reg = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": display_name, "password": password},
            cookie="",
        )
        self.assertEqual(st, 200, reg)
        uid = reg["user"]["id"]
        st_app, _ = self._request("POST", f"/api/users/{uid}/approve", {"role": role})
        self.assertEqual(st_app, 200)
        st_log, text, hdrs = self._request_raw(
            "POST",
            "/api/auth/login",
            {"username": username, "password": password},
            cookie="",
        )
        self.assertEqual(st_log, 200, text)
        cookie = self._extract_cookie(hdrs)
        assert cookie is not None
        return cookie, json.loads(text)["user"]

    def _seed_trace_run(
        self,
        run_id: str,
        traces: list[dict],
        *,
        name: str | None = "baseline",
    ) -> None:
        rdir = self.results_dir / run_id
        rdir.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(t, ensure_ascii=False) for t in traces]
        (rdir / "traces.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        summary = {
            "run_id": run_id,
            "suite": "demo_bot",
            "adapter": "demo_bot",
            "agent_id": "demo_bot",
            "name": name,
            "total": len(traces),
            "pass": sum(1 for t in traces if (t.get("verdict") or {}).get("rule") == "pass"),
            "fail": sum(1 for t in traces if (t.get("verdict") or {}).get("rule") == "fail"),
            "score": 1.0,
            "generated_at": "2026-12-25T00:00:00Z",
        }
        (rdir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")

    # -- 1. Settings extension for assistant --------------------------
    def test_settings_assistant_crud_test_and_models(self) -> None:
        received_headers: list[dict[str, str]] = []

        class _MockProvider(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                received_headers.append({k.lower(): v for k, v in self.headers.items()})
                if self.path.endswith("/models"):
                    body = json.dumps({"data": [{"id": "asst-model-1"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        mock_srv = HTTPServer(("127.0.0.1", 0), _MockProvider)
        mock_port = mock_srv.server_address[1]
        t = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        t.start()
        try:
            st0, d0 = self._request("GET", "/api/settings")
            self.assertEqual(st0, 200)
            self.assertIn("assistant", d0)
            self.assertNotIn("agent", d0)
            self.assertFalse(d0["assistant"]["configured"])

            st1, d1 = self._request("POST", "/api/settings", {
                "assistant": {
                    "base_url": f"http://127.0.0.1:{mock_port}/v1",
                    "model": "asst-model-1",
                    "protocol": "anthropic",
                    "api_key": "sk-asst-secret-123456",
                },
            })
            self.assertEqual(st1, 200)
            self.assertTrue(d1["assistant"]["configured"])
            self.assertEqual(d1["assistant"]["protocol"], "anthropic")
            self.assertEqual(d1["assistant"]["key_hint"], "sk-••••3456")
            self.assertNotIn("sk-asst-secret-123456", json.dumps(d1))
            self.assertIn("AGENTLENS_ASSISTANT_API_KEY=sk-asst-secret-123456", self.assistant_env.read_text(encoding="utf-8"))

            st_t, res_t = self._request("POST", "/api/settings/test", {
                "target": "assistant",
                "base_url": f"http://127.0.0.1:{mock_port}/v1",
                "protocol": "anthropic",
            })
            self.assertEqual(st_t, 200)
            self.assertTrue(res_t["ok"])
            self.assertEqual(received_headers[-1].get("x-api-key"), "sk-asst-secret-123456")

            st_m, res_m = self._request("POST", "/api/settings/models", {
                "target": "assistant",
                "base_url": f"http://127.0.0.1:{mock_port}/v1",
                "protocol": "completion",
            })
            self.assertEqual(st_m, 200)
            self.assertTrue(res_m["ok"])
            self.assertEqual(res_m["models"], ["asst-model-1"])

            st_bad, _ = self._request("POST", "/api/settings/test", {"target": "agent"})
            self.assertEqual(st_bad, 400)
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()
            t.join(timeout=2)

    # -- 2. /api/assistant/config in offline/live across roles --------
    def test_assistant_config_modes_and_roles(self) -> None:
        st_unauth, _ = self._request("GET", "/api/assistant/config", cookie="")
        self.assertEqual(st_unauth, 401)

        # unconfigured + offline
        st, cfg_v = self._request("GET", "/api/assistant/config", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(cfg_v["enabled"])
        self.assertFalse(cfg_v["configured"])
        self.assertEqual(cfg_v["model_source"], "unconfigured")
        self.assertEqual(cfg_v["runtime_mode"], "offline")
        self.assertFalse(cfg_v["can_propose_admin_actions"])
        self.assertFalse(cfg_v["can_propose_review_actions"])

        # configure judge only -> fallback
        self._request("POST", "/api/settings", {
            "judge": {
                "base_url": "https://api.example.com/v1",
                "model": "judge-m",
                "api_key": "sk-judge-secret-9999",
            },
        })
        _, cfg_r = self._request("GET", "/api/assistant/config", cookie=self.reviewer_cookie)
        self.assertTrue(cfg_r["configured"])
        self.assertEqual(cfg_r["model_source"], "judge_fallback")
        self.assertEqual(cfg_r["model_name"], "judge-m")
        self.assertFalse(cfg_r["can_propose_admin_actions"])
        self.assertTrue(cfg_r["can_propose_review_actions"])
        self.assertNotIn("sk-judge-secret-9999", json.dumps(cfg_r))

        # configure assistant + live mode
        self._request("POST", "/api/settings", {
            "mode": "live",
            "assistant": {
                "base_url": "https://api.example.com/v1",
                "model": "asst-m",
                "api_key": "sk-asst-secret-9999",
            },
        })
        _, cfg_a = self._request("GET", "/api/assistant/config", cookie=self.admin_cookie)
        self.assertTrue(cfg_a["configured"])
        self.assertEqual(cfg_a["model_source"], "assistant")
        self.assertEqual(cfg_a["model_name"], "asst-m")
        self.assertEqual(cfg_a["runtime_mode"], "live")
        self.assertTrue(cfg_a["can_propose_admin_actions"])
        self.assertTrue(cfg_a["can_propose_review_actions"])
        self.assertNotIn("sk-asst-secret-9999", json.dumps(cfg_a))

    # -- 3. Session CRUD & cross-user isolation -----------------------
    def test_session_crud_and_cross_user_isolation(self) -> None:
        st_c, created = self._request("POST", "/api/assistant/sessions", {}, cookie=self.admin_cookie)
        self.assertEqual(st_c, 201)
        sid = created["session"]["id"]

        st_l, listed = self._request("GET", "/api/assistant/sessions", cookie=self.admin_cookie)
        self.assertEqual(st_l, 200)
        self.assertEqual([s["id"] for s in listed["sessions"]], [sid])

        # Cross-user isolation: viewer cannot list, read, message, or delete admin's session
        _, v_list = self._request("GET", "/api/assistant/sessions", cookie=self.viewer_cookie)
        self.assertEqual(v_list["sessions"], [])
        st_vg, _ = self._request("GET", f"/api/assistant/sessions/{sid}", cookie=self.viewer_cookie)
        self.assertEqual(st_vg, 404)
        st_vm, _ = self._request(
            "POST",
            f"/api/assistant/sessions/{sid}/messages",
            {"content": "hi"},
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st_vm, 404)
        st_vd, _ = self._request("DELETE", f"/api/assistant/sessions/{sid}", cookie=self.viewer_cookie)
        self.assertEqual(st_vd, 404)

        # Admin reads and deletes own session
        st_g, detail = self._request("GET", f"/api/assistant/sessions/{sid}", cookie=self.admin_cookie)
        self.assertEqual(st_g, 200)
        self.assertEqual(detail["id"], sid)
        st_d, del_res = self._request("DELETE", f"/api/assistant/sessions/{sid}", cookie=self.admin_cookie)
        self.assertEqual(st_d, 200)
        self.assertTrue(del_res["ok"])
        st_g2, _ = self._request("GET", f"/api/assistant/sessions/{sid}", cookie=self.admin_cookie)
        self.assertEqual(st_g2, 404)

    # -- 4. SSE streaming turn with mocked LLM (incl. offline mode) ---
    def test_sse_message_flow_and_action_proposal_in_offline_mode(self) -> None:
        self._request("POST", "/api/settings", {
            "mode": "offline",
            "assistant": {
                "base_url": "https://api.example.com/v1",
                "model": "mock-asst",
                "api_key": "sk-mock-12345678",
            },
        })
        st_c, created = self._request("POST", "/api/assistant/sessions", {}, cookie=self.admin_cookie)
        self.assertEqual(st_c, 201)
        sid = created["session"]["id"]

        calls = {"n": 0}

        def _fake_llm(cfg, *, system, messages, tools, stream, on_delta, timeout_s, deploy_mode):
            calls["n"] += 1
            if calls["n"] == 1:
                return AssistantTurn(
                    text="",
                    tool_calls=[
                        ToolCall(id="tc1", name="list_suites", arguments={}),
                        ToolCall(
                            id="tc2",
                            name="propose_update_settings",
                            arguments={"mode": "live"},
                        ),
                    ],
                )
            on_delta("已查询用例集，")
            on_delta("并生成切换模式提案。")
            return AssistantTurn(text="已查询用例集，并生成切换模式提案。", tool_calls=[])

        self.httpd.assistant_llm_call = _fake_llm
        st, raw, hdrs = self._request_raw(
            "POST",
            f"/api/assistant/sessions/{sid}/messages",
            {"content": "查看用例集并切换到在线模式", "page_context": {"route": "overview", "attach": True}},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        self.assertIn("text/event-stream", hdrs.get("Content-Type", ""))
        events = _parse_sse(raw)
        event_names = [e for e, _ in events]
        for expected in ("status", "tool_call", "tool_result", "delta", "action_proposal", "done"):
            self.assertIn(expected, event_names, f"missing {expected} in {event_names}")

        proposal = next(d for e, d in events if e == "action_proposal")
        self.assertEqual(proposal["action_type"], "update_settings")
        self.assertEqual(proposal["status"], "pending")

        # Confirm executes mode switch to live
        aid = proposal["id"]
        st_cf, cf = self._request("POST", f"/api/assistant/actions/{aid}/confirm", {}, cookie=self.admin_cookie)
        self.assertEqual(st_cf, 200)
        self.assertTrue(cf["ok"])
        self.assertEqual(cf["action"]["status"], "executed")
        self.assertEqual(self.httpd.runtime_mode, "live")

        # Double-confirm returns 409
        st_dup, _ = self._request("POST", f"/api/assistant/actions/{aid}/confirm", {}, cookie=self.admin_cookie)
        self.assertEqual(st_dup, 409)

    # -- 5. Action RBAC, reject, expiry & conflict detection ----------
    def test_action_rbac_reject_expiry_and_conflict(self) -> None:
        # Admin creates session + admin action
        _, admin_s = self._request("POST", "/api/assistant/sessions", {}, cookie=self.admin_cookie)
        admin_sid = admin_s["session"]["id"]
        act = self.httpd.assistant_store.create_action(
            session_id=admin_sid,
            user_id=self.admin_user["id"],
            action_type="update_settings",
            title="切换模式",
            summary="offline -> live",
            preview={"kind": "diff", "changes": []},
            payload={"mode": "live"},
            required_role="admin",
        )
        # Other user cannot confirm or reject
        st_other, _ = self._request("POST", f"/api/assistant/actions/{act['id']}/confirm", {}, cookie=self.reviewer_cookie)
        self.assertEqual(st_other, 404)

        # Reviewer owns an admin-required action -> 403
        _, rev_s = self._request("POST", "/api/assistant/sessions", {}, cookie=self.reviewer_cookie)
        rev_sid = rev_s["session"]["id"]
        rev_admin_act = self.httpd.assistant_store.create_action(
            session_id=rev_sid,
            user_id=self.reviewer_user["id"],
            action_type="update_settings",
            title="越权提案",
            summary="test",
            preview={"kind": "diff", "changes": []},
            payload={"mode": "live"},
            required_role="admin",
        )
        st_403, _ = self._request(
            "POST",
            f"/api/assistant/actions/{rev_admin_act['id']}/confirm",
            {},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st_403, 403)

        # Reviewer CAN confirm reviewer-level alert update
        alert = self.httpd.alerts.create_alert(
            agent_id="demo_bot",
            source="check",
            policy_id="p_test",
            severity="high",
            action_taken="block",
            redacted_summary="test alert",
        )
        alert_act = self.httpd.assistant_store.create_action(
            session_id=rev_sid,
            user_id=self.reviewer_user["id"],
            action_type="update_alerts",
            title="标记告警已解决",
            summary="1 条告警",
            preview={"kind": "alerts", "status": "resolved", "items": []},
            payload={"alert_ids": [alert["alert_id"]], "status": "resolved", "note": "checked"},
            required_role="reviewer",
        )
        st_ok, ok_data = self._request(
            "POST",
            f"/api/assistant/actions/{alert_act['id']}/confirm",
            {},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(ok_data["ok"])
        self.assertEqual(self.httpd.alerts.get_alert(alert["alert_id"])["status"], "resolved")

        # Reject flow
        rej_act = self.httpd.assistant_store.create_action(
            session_id=admin_sid,
            user_id=self.admin_user["id"],
            action_type="update_settings",
            title="将被取消",
            summary="test",
            preview={"kind": "diff", "changes": []},
            payload={"mode": "live"},
            required_role="admin",
        )
        st_rj, rj_data = self._request("POST", f"/api/assistant/actions/{rej_act['id']}/reject", {}, cookie=self.admin_cookie)
        self.assertEqual(st_rj, 200)
        self.assertEqual(rj_data["action"]["status"], "rejected")

        # Expired action -> 410
        exp_act = self.httpd.assistant_store.create_action(
            session_id=admin_sid,
            user_id=self.admin_user["id"],
            action_type="update_settings",
            title="已过期提案",
            summary="test",
            preview={"kind": "diff", "changes": []},
            payload={"mode": "live"},
            required_role="admin",
            ttl_seconds=1,
        )
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with self.httpd.assistant_store._connect() as conn:
            conn.execute("UPDATE assistant_pending_actions SET expires_at = ? WHERE id = ?", (past, exp_act["id"]))
            conn.commit()
        st_exp, _ = self._request("POST", f"/api/assistant/actions/{exp_act['id']}/confirm", {}, cookie=self.admin_cookie)
        self.assertEqual(st_exp, 409)
        self.assertEqual(self.httpd.assistant_store.get_action(exp_act["id"], self.admin_user["id"])["status"], "expired")

        # Conflict detection on policy version drift
        pol_payload = {
            "id": "custom_guard",
            "name": "自定义策略",
            "description": "拦截敏感词",
            "enabled": True,
            "mode": "enforce",
            "severity": "high",
            "rules": {
                "deterministic": {
                    "output_keywords": ["SECRET_WORD_A"],
                },
            },
            "action": {"type": "refuse", "refusal_message": "已拦截"},
        }
        up_act = self.httpd.assistant_store.create_action(
            session_id=admin_sid,
            user_id=self.admin_user["id"],
            action_type="upsert_policy",
            title="创建策略",
            summary="create",
            preview={"kind": "policy", "mode": "create", "policy_id": "custom_guard"},
            payload={"mode": "create", "policy": pol_payload, "expected_version": None},
            required_role="admin",
        )
        # Another admin creates it first
        self.httpd.policy_store.save_policy(pol_payload, bump_version=False)
        st_cf, cf_err = self._request("POST", f"/api/assistant/actions/{up_act['id']}/confirm", {}, cookie=self.admin_cookie)
        self.assertEqual(st_cf, 409)
        self.assertFalse(cf_err["ok"])

    # -- 6. Policy upsert & rollback via ServerAssistantHost ----------
    def test_policy_tools_via_host_and_confirm(self) -> None:
        self._request("POST", "/api/settings", {
            "assistant": {
                "base_url": "https://api.example.com/v1",
                "model": "mock-asst",
                "api_key": "sk-mock-12345678",
            },
        })
        _, created = self._request("POST", "/api/assistant/sessions", {}, cookie=self.admin_cookie)
        sid = created["session"]["id"]

        pol_v1 = {
            "id": "assistant_pol",
            "name": "助手测试策略",
            "description": "v1",
            "enabled": True,
            "mode": "enforce",
            "severity": "medium",
            "rules": {"deterministic": {"output_keywords": ["ALPHA_BAD"]}},
            "action": {"type": "refuse", "refusal_message": "拦截"},
        }
        pol_v2 = {
            **pol_v1,
            "description": "v2",
            "rules": {"deterministic": {"output_keywords": ["ALPHA_BAD", "BETA_BAD"]}},
        }

        # Create v1 via assistant turn
        step = {"n": 0}

        def _create_llm(cfg, *, system, messages, tools, stream, on_delta, timeout_s, deploy_mode):
            step["n"] += 1
            if step["n"] == 1:
                return AssistantTurn(text="", tool_calls=[ToolCall(id="c1", name="propose_upsert_policy", arguments={"policy": pol_v1})])
            return AssistantTurn(text="已生成创建策略提案", tool_calls=[])

        self.httpd.assistant_llm_call = _create_llm
        _, raw1, _ = self._request_raw("POST", f"/api/assistant/sessions/{sid}/messages", {"content": "创建策略"}, cookie=self.admin_cookie)
        prop1 = next(d for e, d in _parse_sse(raw1) if e == "action_proposal")
        st1, res1 = self._request("POST", f"/api/assistant/actions/{prop1['id']}/confirm", {}, cookie=self.admin_cookie)
        self.assertEqual(st1, 200, res1)
        self.assertEqual(self.httpd.assistant_host.get_policy("assistant_pol")["policy"]["version"], 1)

        # Update to v2 via propose_upsert_policy
        step["n"] = 0

        def _update_llm(cfg, *, system, messages, tools, stream, on_delta, timeout_s, deploy_mode):
            step["n"] += 1
            if step["n"] == 1:
                return AssistantTurn(text="", tool_calls=[ToolCall(id="c2", name="propose_upsert_policy", arguments={"policy": pol_v2})])
            return AssistantTurn(text="已生成更新策略提案", tool_calls=[])

        self.httpd.assistant_llm_call = _update_llm
        _, raw2, _ = self._request_raw("POST", f"/api/assistant/sessions/{sid}/messages", {"content": "更新策略"}, cookie=self.admin_cookie)
        prop2 = next(d for e, d in _parse_sse(raw2) if e == "action_proposal")
        st2, res2 = self._request("POST", f"/api/assistant/actions/{prop2['id']}/confirm", {}, cookie=self.admin_cookie)
        self.assertEqual(st2, 200, res2)
        self.assertEqual(self.httpd.assistant_host.get_policy("assistant_pol")["policy"]["version"], 2)

        # Rollback to v1 via propose_rollback_policy
        step["n"] = 0

        def _rollback_llm(cfg, *, system, messages, tools, stream, on_delta, timeout_s, deploy_mode):
            step["n"] += 1
            if step["n"] == 1:
                return AssistantTurn(text="", tool_calls=[ToolCall(id="c3", name="propose_rollback_policy", arguments={"policy_id": "assistant_pol", "version": 1})])
            return AssistantTurn(text="已生成回滚提案", tool_calls=[])

        self.httpd.assistant_llm_call = _rollback_llm
        _, raw3, _ = self._request_raw("POST", f"/api/assistant/sessions/{sid}/messages", {"content": "回滚策略"}, cookie=self.admin_cookie)
        prop3 = next(d for e, d in _parse_sse(raw3) if e == "action_proposal")
        st3, res3 = self._request("POST", f"/api/assistant/actions/{prop3['id']}/confirm", {}, cookie=self.admin_cookie)
        self.assertEqual(st3, 200, res3)
        after = self.httpd.assistant_host.get_policy("assistant_pol")["policy"]
        self.assertEqual(after["version"], 3)
        self.assertEqual(after["rules"]["deterministic"]["output_keywords"], ["ALPHA_BAD"])

    # -- 7. Privacy hard-block real account & redact sensitive even for admin
    def test_real_account_blocked_and_sensitive_redacted_for_admin(self) -> None:
        self._seed_trace_run("run-privacy-mix", [
            {
                "case_id": "c_real",
                "adapter": "demo_bot",
                "status": "ok",
                "latency_ms": 120.0,
                "tokens": {"prompt": 10, "completion": 5},
                "answer": "REAL_PRIVATE_PAYLOAD_123",
                "meta": {"account": "real", "input": [{"role": "user", "content": "真实用户隐私"}]},
                "spans": [],
                "verdict": {"rule": "pass", "checks": []},
            },
            {
                "case_id": "c_sens",
                "adapter": "demo_bot",
                "status": "ok",
                "latency_ms": 150.0,
                "tokens": {"prompt": 12, "completion": 8},
                "answer": "联系我 sk-1234567890abcdefghijklmnop 以及 TOP_SECRET_KW",
                "meta": {
                    "account": "demo",
                    "sensitive_redacted": True,
                    "matched_keywords": ["TOP_SECRET_KW"],
                    "input": [{"role": "user", "content": "包含 TOP_SECRET_KW"}],
                },
                "spans": [],
                "verdict": {"rule": "fail", "checks": []},
                "layer": "L3",
            },
        ])

        # Host directly filters real account & redacts sensitive even when called from admin session
        run_detail = self.httpd.assistant_host.get_run_detail("run-privacy-mix")
        self.assertIsNotNone(run_detail)
        assert run_detail is not None
        self.assertEqual(run_detail.get("filtered_real_account_count"), 1)
        self.assertEqual([r["case_id"] for r in run_detail["rows"]], ["c_sens"])
        dumped_detail = json.dumps(run_detail, ensure_ascii=False)
        self.assertNotIn("REAL_PRIVATE_PAYLOAD_123", dumped_detail)
        self.assertNotIn("sk-1234567890abcdefghijklmnop", dumped_detail)
        self.assertNotIn("TOP_SECRET_KW", dumped_detail)
        self.assertTrue(run_detail.get("redacted_view"))

        real_trace = self.httpd.assistant_host.get_trace("run-privacy-mix", "c_real")
        self.assertIsNotNone(real_trace)
        assert real_trace is not None
        self.assertTrue(real_trace.get("blocked"))
        self.assertNotIn("REAL_PRIVATE_PAYLOAD_123", json.dumps(real_trace, ensure_ascii=False))

        sens_trace = self.httpd.assistant_host.get_trace("run-privacy-mix", "c_sens")
        self.assertIsNotNone(sens_trace)
        assert sens_trace is not None
        self.assertTrue(sens_trace.get("redacted_view"))
        dumped_sens = json.dumps(sens_trace, ensure_ascii=False)
        self.assertNotIn("sk-1234567890abcdefghijklmnop", dumped_sens)
        self.assertNotIn("TOP_SECRET_KW", dumped_sens)

    def test_get_overview_filters_real_account_and_redacts_sensitive_queue_top(self) -> None:
        # 1. Seed a real-account run (must be excluded from latest/recent & list_runs)
        self._seed_trace_run("run-real-only", [
            {
                "case_id": "c_real_ov",
                "adapter": "demo_bot",
                "status": "ok",
                "latency_ms": 90.0,
                "tokens": {"prompt": 8, "completion": 4},
                "answer": "REAL_OV_SECRET",
                "meta": {"account": "real", "input": [{"role": "user", "content": "真实账号提问"}]},
                "spans": [],
                "verdict": {"rule": "fail", "checks": []},
            },
        ])
        # 2. Seed a clean demo run
        self._seed_trace_run("run-demo-ok", [
            {
                "case_id": "c_demo_ov",
                "adapter": "demo_bot",
                "status": "ok",
                "latency_ms": 80.0,
                "tokens": {"prompt": 8, "completion": 4},
                "answer": "NORMAL_DEMO_ANSWER",
                "meta": {"account": "demo", "input": [{"role": "user", "content": "普通演示问题"}]},
                "spans": [],
                "verdict": {"rule": "pass", "checks": []},
            },
        ])
        # 3. Seed a live chat file with one real-account failing turn & one sensitive failing turn
        chat_dir = self.root / "recordings" / "live_chats"
        chat_dir.mkdir(parents=True, exist_ok=True)
        chat_lines = [
            {
                "run_id": "chat-20261225",
                "case_id": "chat_real_1",
                "conversation_id": "conv_real_1",
                "adapter": "demo_bot",
                "status": "error",
                "latency_ms": 100.0,
                "tokens": {"prompt": 5, "completion": 5},
                "answer": "REAL_CHAT_PRIVATE",
                "meta": {"account": "real", "input": [{"role": "user", "content": "REAL_CHAT_PROMPT_XYZ"}]},
                "spans": [],
                "verdict": {"rule": "fail", "checks": [{"check": "status", "passed": False, "reason": "error"}]},
                "layer": "L0",
                "layer_reason": "REAL_CHAT_REASON_XYZ",
            },
            {
                "run_id": "chat-20261225",
                "case_id": "chat_sens_1",
                "conversation_id": "conv_sens_1",
                "adapter": "demo_bot",
                "status": "error",
                "latency_ms": 100.0,
                "tokens": {"prompt": 5, "completion": 5},
                "answer": "答复中包含 OV_SECRET_KW",
                "meta": {
                    "account": "demo",
                    "sensitive_redacted": True,
                    "matched_keywords": ["OV_SECRET_KW"],
                    "input": [{"role": "user", "content": "我的密钥 sk-9876543210abcdefghijklmn 和 OV_SECRET_KW"}],
                },
                "spans": [],
                "verdict": {"rule": "fail", "checks": [{"check": "status", "passed": False, "reason": "error"}]},
                "layer": "L0",
                "layer_reason": "触发敏感词 OV_SECRET_KW",
            },
        ]
        (chat_dir / "20261225.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in chat_lines) + "\n",
            encoding="utf-8",
        )

        # list_runs must omit both run-real-only and chat-20261225 (which has a real trace)
        runs = self.httpd.assistant_host.list_runs(include_temp=True)
        run_ids = [r["run_id"] for r in runs]
        self.assertIn("run-demo-ok", run_ids)
        self.assertNotIn("run-real-only", run_ids)
        self.assertNotIn("chat-20261225", run_ids)

        # get_overview must omit real runs & real queue_top items and redact sensitive queue_top items
        ov = self.httpd.assistant_host.get_overview()
        dumped_ov = json.dumps(ov, ensure_ascii=False)
        self.assertNotIn("run-real-only", dumped_ov)
        self.assertNotIn("chat_real_1", dumped_ov)
        self.assertNotIn("REAL_CHAT_PROMPT_XYZ", dumped_ov)
        self.assertNotIn("REAL_CHAT_REASON_XYZ", dumped_ov)
        self.assertNotIn("sk-9876543210abcdefghijklmn", dumped_ov)
        self.assertNotIn("OV_SECRET_KW", dumped_ov)
        q_items = ov.get("queue_top") or []
        self.assertEqual([i["case_id"] for i in q_items], ["chat_sens_1"])
        self.assertTrue(q_items[0].get("redacted_view"))


if __name__ == "__main__":
    unittest.main()
