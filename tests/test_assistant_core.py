"""Unit tests for agentlens.assistant core package (zero external network calls)."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import urllib.error
import urllib.request
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agentlens.assistant import (
    MAX_TOOL_RESULT_BYTES,
    AssistantConfig,
    AssistantLLMError,
    AssistantStore,
    AssistantStoreError,
    AssistantTurn,
    ToolActionError,
    ToolCall,
    call_assistant_llm,
    derive_session_title,
    execute_action,
    execute_tool_call,
    get_tools_for_role,
    load_assistant_config,
    run_assistant_turn,
    truncate_tool_result,
)


class _FakeResponse:
    def __init__(self, body: bytes | list[bytes], content_type: str = "application/json") -> None:
        self._body = body
        self.headers = {"Content-Type": content_type}

    def read(self) -> bytes:
        if isinstance(self._body, list):
            return b"".join(self._body)
        return self._body

    def __iter__(self):
        if isinstance(self._body, list):
            return iter(self._body)
        return iter(io.BytesIO(self._body))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeHost:
    def __init__(self, repo_root: Path) -> None:
        self.runtime_mode = "offline"
        self.deploy_mode = "local"
        self.repo_root = repo_root
        self.settings_data: dict[str, Any] = {
            "mode": "offline",
            "judge": {
                "configured": True,
                "has_key": True,
                "key_hint": "sk-••••1234",
                "model": "gpt-4o-mini",
                "base_url": "https://api.openai.com/v1",
                "protocol": "completion",
            },
            "assistant": {
                "configured": False,
                "has_key": False,
                "key_hint": "",
                "model": "",
                "base_url": "",
                "protocol": "completion",
            },
        }
        self.agents = {"onegzus": {"id": "onegzus", "name": "演示"}}
        self.suites: dict[str, dict[str, Any]] = {
            "onegzus": {"id": "onegzus", "agent_id": "onegzus", "shared": False, "cases_dir": "cases/onegzus"},
            "shared_sec": {"id": "shared_sec", "agent_id": None, "shared": True, "cases_dir": "cases/shared/sec"},
        }
        self.suite_cases: dict[str, list[dict[str, Any]]] = {
            "onegzus": [{"id": "c_exist", "title": "已有用例", "dimension": "functional_accuracy", "yaml": "id: c_exist\n"}],
            "shared_sec": [],
        }
        self.alerts: dict[str, dict[str, Any]] = {
            "alrt_1": {
                "alert_id": "alrt_1",
                "policy_id": "pol_sec",
                "severity": "high",
                "status": "open",
                "redacted_summary": "触发敏感操作",
            },
        }
        self.policies: dict[str, dict[str, Any]] = {
            "pol_sec": {
                "version": 2,
                "id": "pol_sec",
                "name": "敏感词拦截",
                "description": "拦截敏感输出",
                "enabled": True,
                "mode": "shadow",
                "severity": "high",
                "category": "safety_policy",
                "auto_apply": False,
                "manual_lock": False,
                "origin": "manual",
                "review_status": "approved",
                "scope": {"agents": ["*"], "sources": ["proxy", "check"]},
                "stages": ["post_output"],
                "rules": {
                    "deterministic": {
                        "tool_names": [],
                        "arg_patterns": [],
                        "input_keywords": [],
                        "input_patterns": [],
                        "output_keywords": ["秘密"],
                        "output_patterns": [],
                    },
                    "semantic": {"enabled": False, "prompt": "", "confidence_threshold": 0.8},
                },
                "action": {"type": "warn", "refusal_message": ""},
                "notify": {"webhook_ids": [], "redact_payload": True},
            }
        }
        self.policy_versions: dict[str, dict[int, dict[str, Any]]] = {
            "pol_sec": {
                1: {**self.policies["pol_sec"], "version": 1, "mode": "shadow", "severity": "medium"},
                2: dict(self.policies["pol_sec"]),
            }
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.real_detail: dict[str, Any] | None = None
        self.trace_data: dict[str, Any] | None = None
        self.defects_data: dict[str, Any] = {"defects": []}

    def get_overview(self, *, target: str | None = None) -> dict[str, Any]:
        return {"target": target or "onegzus", "pass_rate": 0.85}

    def list_runs(self, *, target: str | None = None, include_temp: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        return [
            {"run_id": "run-1", "pass_rate": 0.9},
            {"run_id": "run-real", "meta": {"account": "real"}},
        ]

    def get_run_detail(self, run_id: str) -> dict[str, Any] | None:
        if self.real_detail is not None:
            return self.real_detail
        return {
            "run_id": run_id,
            "rows": [
                {"case_id": "c1", "verdict": "pass", "trace": {"meta": {"account": "demo"}}},
                {"case_id": "c_real", "verdict": "fail", "trace": {"meta": {"account": "real"}, "answer": "SECRET_REAL"}},
            ],
        }

    def get_trace(self, run_id: str, case_id: str) -> dict[str, Any] | None:
        return self.trace_data

    def list_defects(self, *, target: str | None = None, status: str | None = None, limit: int = 50) -> dict[str, Any]:
        return self.defects_data

    def list_alerts(self, *, status=None, severity=None, agent_id=None, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(a) for a in self.alerts.values() if not status or a["status"] == status]

    def list_suites(self) -> list[dict[str, Any]]:
        return list(self.suites.values())

    def list_suite_cases(self, suite_id: str, *, case_id: str | None = None) -> dict[str, Any] | None:
        if suite_id not in self.suite_cases:
            return None
        cases = self.suite_cases[suite_id]
        if case_id:
            found = next((c for c in cases if c["id"] == case_id), None)
            return {"case": found} if found else {"error": "not found"}
        return {"cases": list(cases)}

    def list_policies(self) -> list[dict[str, Any]]:
        return list(self.policies.values())

    def get_policy(self, policy_id: str) -> dict[str, Any] | None:
        pol = self.policies.get(policy_id)
        if pol is None:
            return None
        vers = [
            {"version": v, "current": v == pol["version"], "mode": d["mode"]}
            for v, d in sorted(self.policy_versions.get(policy_id, {}).items())
        ]
        return {"policy": dict(pol), "versions": vers}

    def get_policy_version(self, policy_id: str, version: int) -> dict[str, Any] | None:
        vers = self.policy_versions.get(policy_id, {})
        found = vers.get(version)
        return dict(found) if found is not None else None

    def get_settings(self) -> dict[str, Any]:
        return self.settings_data

    def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        return self.agents.get(agent_id)

    def get_suite_meta(self, suite_id: str) -> dict[str, Any] | None:
        return self.suites.get(suite_id)

    def get_suite_dir(self, suite_id: str) -> Path | None:
        meta = self.suites.get(suite_id)
        return self.repo_root / meta["cases_dir"] if meta else None

    def get_alert(self, alert_id: str) -> dict[str, Any] | None:
        return self.alerts.get(alert_id)

    def forbidden_suite_ids(self) -> set[str]:
        return {"chat"}

    def used_suite_ids(self) -> set[str]:
        return set(self.suites.keys())

    def update_settings(self, *, mode=None, target=None, updates=None) -> dict[str, Any]:
        self.calls.append(("update_settings", {"mode": mode, "target": target, "updates": updates}))
        if mode:
            self.runtime_mode = mode
            self.settings_data["mode"] = mode
        if target and updates:
            self.settings_data[target].update(updates)
        return self.settings_data

    def create_suite(self, **kwargs) -> dict[str, Any]:
        self.calls.append(("create_suite", kwargs))
        self.suites[kwargs["suite_id"]] = {"id": kwargs["suite_id"], "agent_id": kwargs["agent_id"], "cases_dir": kwargs["cases_dir"]}
        self.suite_cases[kwargs["suite_id"]] = []
        return {"created": kwargs["suite_id"]}

    def upsert_cases(self, *, suite_id: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(("upsert_cases", {"suite_id": suite_id, "cases": cases}))
        for item in cases:
            self.suite_cases[suite_id].append({"id": item["case_id"], "yaml": item["yaml"]})
        return {"ok": True, "count": len(cases)}

    def trigger_run(self, **kwargs) -> dict[str, Any]:
        self.calls.append(("trigger_run", kwargs))
        return {"job_id": "job_123", "mode": self.runtime_mode}

    def update_alerts(self, *, alert_ids, status, operator, note="") -> dict[str, Any]:
        self.calls.append(("update_alerts", {"alert_ids": alert_ids, "status": status, "operator": operator, "note": note}))
        for aid in alert_ids:
            self.alerts[aid]["status"] = status
        return {"updated": len(alert_ids)}

    def upsert_policy(self, *, policy: dict[str, Any], bump_version: bool = True) -> dict[str, Any]:
        self.calls.append(("upsert_policy", {"policy": policy, "bump_version": bump_version}))
        pid = policy["id"]
        cur = self.policies.get(pid)
        new_ver = (cur["version"] + 1) if (cur and bump_version) else policy.get("version", 1)
        saved = {**policy, "version": new_ver}
        self.policies[pid] = saved
        self.policy_versions.setdefault(pid, {})[new_ver] = dict(saved)
        return saved

    def rollback_policy(self, *, policy_id: str, version: int) -> dict[str, Any]:
        self.calls.append(("rollback_policy", {"policy_id": policy_id, "version": version}))
        target = self.policy_versions[policy_id][version]
        new_ver = self.policies[policy_id]["version"] + 1
        saved = {**target, "version": new_ver}
        self.policies[policy_id] = saved
        self.policy_versions[policy_id][new_ver] = dict(saved)
        return saved


class _AssistantTestBase(unittest.TestCase):
    """每个用例一个独立临时目录（等价于 pytest 的 tmp_path），用例结束自动清理。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _patch(self, target: Any, attribute: str, value: Any) -> None:
        """等价于 pytest 的 monkeypatch.setattr：替换属性，用例结束时自动还原。"""
        patcher = mock.patch.object(target, attribute, value)
        patcher.start()
        self.addCleanup(patcher.stop)


# -- 1. Config tests ------------------------------------------------

class AssistantConfigTest(_AssistantTestBase):
    """配置来源与脱敏"""

    def test_config_priority_fallback_and_no_key_leak(self) -> None:
        tmp_path = self.tmp_path
        a_env = tmp_path / ".env.assistant"
        j_env = tmp_path / ".env.judge"

        # Unconfigured
        cfg = load_assistant_config(a_env, j_env, environ={})
        self.assertEqual(cfg.source, "unconfigured")
        self.assertFalse(cfg.configured)
        self.assertNotIn("api_key", cfg.public_info())

        # Fallback to judge when assistant missing model (incomplete)
        a_env.write_text("AGENTLENS_ASSISTANT_API_KEY=sk-assistant-only\n", encoding="utf-8")
        j_env.write_text(
            "AGENTLENS_JUDGE_API_KEY=sk-judge-secret\n"
            "AGENTLENS_JUDGE_MODEL=claude-3-5-sonnet\n"
            "AGENTLENS_JUDGE_PROTOCOL=claude\n",
            encoding="utf-8",
        )
        cfg = load_assistant_config(a_env, j_env, environ={})
        self.assertEqual(cfg.source, "judge_fallback")
        self.assertTrue(cfg.configured)
        self.assertEqual(cfg.protocol, "anthropic")
        self.assertEqual(cfg.base_url, "https://api.anthropic.com/v1")
        self.assertNotIn("sk-judge-secret", repr(cfg))
        self.assertNotIn("sk-judge-secret", json.dumps(cfg.public_info()))

        # Assistant complete overrides judge
        a_env.write_text(
            "AGENTLENS_ASSISTANT_API_KEY=sk-assistant-real\n"
            "AGENTLENS_ASSISTANT_MODEL=gpt-4o\n"
            "AGENTLENS_ASSISTANT_BASE_URL=https://example.com/v1/\n"
            "AGENTLENS_ASSISTANT_PROTOCOL=responses\n",
            encoding="utf-8",
        )
        cfg = load_assistant_config(a_env, j_env, environ={})
        self.assertEqual(cfg.source, "assistant")
        self.assertEqual(cfg.model, "gpt-4o")
        self.assertEqual(cfg.base_url, "https://example.com/v1")
        self.assertEqual(cfg.protocol, "response")
        self.assertNotIn("sk-assistant-real", repr(cfg))


# -- 2. LLM client multi-protocol + streaming + fallback ------------

class AssistantLlmClientTest(_AssistantTestBase):
    """多协议流式客户端与降级"""

    def test_llm_client_completion_stream_and_tool_calls(self) -> None:
        captured: list[dict[str, Any]] = []
        sse_lines = [
            b'data: {"choices":[{"delta":{"content":"Checking "}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"now."}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"list_","arguments":"{\\"limit\\": "}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"runs","arguments":"5}"}}]},"finish_reason":"tool_calls"}]}\n\n',
            b'data: [DONE]\n\n',
        ]

        def fake_urlopen(req, timeout=0):
            captured.append({"url": req.full_url, "body": json.loads(req.data.decode("utf-8"))})
            return _FakeResponse(sse_lines, content_type="text/event-stream; charset=utf-8")

        self._patch(urllib.request, "urlopen", fake_urlopen)
        cfg = AssistantConfig(api_key="sk-test", model="gpt-4o", base_url="https://api.openai.com/v1", protocol="completion", source="assistant")
        deltas: list[str] = []
        turn = call_assistant_llm(
            cfg,
            system="sys",
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c0", "name": "list_suites", "arguments": {}}]},
                {"role": "tool", "tool_call_id": "c0", "name": "list_suites", "content": "{}"},
            ],
            tools=[{"name": "list_runs", "description": "d", "parameters": {"type": "object"}}],
            on_delta=deltas.append,
        )
        self.assertEqual(captured[0]["url"], "https://api.openai.com/v1/chat/completions")
        self.assertEqual(captured[0]["body"]["tools"][0]["type"], "function")
        self.assertEqual("".join(deltas), "Checking now.")
        self.assertEqual(turn.text, "Checking now.")
        self.assertEqual(len(turn.tool_calls), 1)
        self.assertEqual(turn.tool_calls[0].to_dict(), {"id": "call_1", "name": "list_runs", "arguments": {"limit": 5}})

    def test_llm_client_response_protocol_stream(self) -> None:
        captured: list[dict[str, Any]] = []
        sse_lines = [
            b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"Hello"}\n\n',
            b'event: response.output_item.added\ndata: {"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","id":"fc_1","call_id":"call_r1","name":"get_overview","arguments":""}}\n\n',
            b'event: response.function_call_arguments.delta\ndata: {"type":"response.function_call_arguments.delta","item_id":"fc_1","delta":"{\\"target\\":\\"onegzus\\"}"}\n\n',
            b'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","usage":{"input_tokens":10}}}\n\n',
        ]

        def fake_urlopen(req, timeout=0):
            captured.append({"url": req.full_url, "body": json.loads(req.data.decode("utf-8"))})
            return _FakeResponse(sse_lines, content_type="text/event-stream")

        self._patch(urllib.request, "urlopen", fake_urlopen)
        cfg = AssistantConfig(api_key="sk-test", model="gpt-4.1", base_url="https://api.openai.com/v1", protocol="response", source="assistant")
        deltas: list[str] = []
        turn = call_assistant_llm(
            cfg,
            system="sys",
            messages=[
                {"role": "user", "content": "check"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c0", "name": "list_runs", "arguments": {}}]},
                {"role": "tool", "tool_call_id": "c0", "name": "list_runs", "content": "[]"},
            ],
            tools=[{"name": "get_overview", "description": "d", "parameters": {"type": "object"}}],
            on_delta=deltas.append,
        )
        self.assertEqual(captured[0]["url"], "https://api.openai.com/v1/responses")
        self.assertEqual(captured[0]["body"]["instructions"], "sys")
        self.assertTrue(any(item.get("type") == "function_call_output" for item in captured[0]["body"]["input"]))
        self.assertEqual(deltas, ["Hello"])
        self.assertEqual(turn.tool_calls[0].to_dict(), {"id": "call_r1", "name": "get_overview", "arguments": {"target": "onegzus"}})
        self.assertEqual(turn.usage, {"input_tokens": 10})

    def test_llm_client_anthropic_protocol_and_stream_fallback(self) -> None:
        attempts: list[dict[str, Any]] = []

        def fake_urlopen(req, timeout=0):
            body = json.loads(req.data.decode("utf-8"))
            attempts.append({"url": req.full_url, "stream": body["stream"], "body": body})
            if body["stream"]:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error":{"message":"stream unsupported"}}')
                )
            payload = {
                "content": [
                    {"type": "text", "text": "Let me inspect."},
                    {"type": "tool_use", "id": "toolu_1", "name": "get_policy", "input": {"policy_id": "pol_sec"}},
                ],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 12, "output_tokens": 8},
            }
            return _FakeResponse(json.dumps(payload).encode("utf-8"), content_type="application/json")

        self._patch(urllib.request, "urlopen", fake_urlopen)
        cfg = AssistantConfig(api_key="sk-ant-secret", model="claude-sonnet", base_url="https://api.anthropic.com", protocol="anthropic", source="assistant")
        deltas: list[str] = []
        turn = call_assistant_llm(
            cfg,
            system="sys",
            messages=[
                {"role": "user", "content": "check policy"},
                {"role": "assistant", "content": "ok", "tool_calls": [{"id": "t1", "name": "list_policies", "arguments": {}}]},
                {"role": "tool", "tool_call_id": "t1", "name": "list_policies", "content": "{}"},
                {"role": "tool", "tool_call_id": "t2", "name": "list_alerts", "content": "{}"},
            ],
            tools=[{"name": "get_policy", "description": "d", "parameters": {"type": "object"}}],
            on_delta=deltas.append,
        )
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["url"], "https://api.anthropic.com/v1/messages")
        self.assertIs(attempts[0]["stream"], True)
        self.assertIs(attempts[1]["stream"], False)
        # Adjacent tool results grouped into a single user message
        last_msg = attempts[1]["body"]["messages"][-1]
        self.assertEqual(last_msg["role"], "user")
        self.assertEqual([b["type"] for b in last_msg["content"]], ["tool_result", "tool_result"])
        self.assertEqual(turn.text, "Let me inspect.")
        self.assertEqual(deltas, ["Let me inspect."])
        self.assertEqual(turn.tool_calls[0].to_dict(), {"id": "toolu_1", "name": "get_policy", "arguments": {"policy_id": "pol_sec"}})

    def test_llm_client_ssrf_blocked_in_cloud_mode(self) -> None:
        cfg = AssistantConfig(api_key="sk-test", model="gpt-4o", base_url="http://169.254.169.254/v1", protocol="completion", source="assistant")
        with self.assertRaisesRegex(AssistantLLMError, "安全校验"):
            call_assistant_llm(cfg, system="sys", messages=[{"role": "user", "content": "hi"}], deploy_mode="cloud")

    def test_llm_client_no_fallback_after_partial_delta(self) -> None:
        calls = 0

        class _BoomStream:
            headers = {"Content-Type": "text/event-stream"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                raise OSError("connection reset")

        def fake_urlopen(req, timeout=0):
            nonlocal calls
            calls += 1
            return _BoomStream()

        self._patch(urllib.request, "urlopen", fake_urlopen)
        cfg = AssistantConfig(api_key="sk-test", model="gpt-4o", base_url="https://api.openai.com/v1", protocol="completion", source="assistant")
        deltas: list[str] = []
        with self.assertRaises(AssistantLLMError):
            call_assistant_llm(cfg, system="sys", messages=[{"role": "user", "content": "hi"}], on_delta=deltas.append)
        self.assertEqual(calls, 1)
        self.assertEqual(deltas, ["partial"])


# -- 3. Store tests (user isolation, atomic claim, expiry) ----------

class AssistantStoreTest(_AssistantTestBase):
    """会话存储：用户隔离、原子认领、过期"""

    def test_store_user_isolation_and_atomic_claim(self) -> None:
        tmp_path = self.tmp_path
        store = AssistantStore(tmp_path / "assistant.db")
        s1 = store.create_session(1, "用户A对话")
        s2 = store.create_session(2, "用户B对话")

        self.assertIsNone(store.get_session(s1["id"], 2))
        self.assertEqual(len(store.list_sessions(1)), 1)
        self.assertEqual(len(store.list_sessions(2)), 1)
        with self.assertRaises(AssistantStoreError) as exc_info:
            store.append_message(s1["id"], 2, "user", "steal")
        self.assertEqual(exc_info.exception.status_code, 404)

        act = store.create_action(
            s1["id"],
            1,
            action_type="update_alerts",
            title="dispose",
            summary="summary",
            preview={"kind": "alerts"},
            payload={"alert_ids": ["a1"], "status": "resolved"},
            required_role="reviewer",
        )
        # Wrong owner
        with self.assertRaises(AssistantStoreError) as exc_info:
            store.claim_action_for_execution(act["id"], 2, actor_role="admin")
        self.assertEqual(exc_info.exception.status_code, 404)
        # Insufficient role
        with self.assertRaises(AssistantStoreError) as exc_info:
            store.claim_action_for_execution(act["id"], 1, actor_role="viewer")
        self.assertEqual(exc_info.exception.status_code, 403)

        # Concurrent double-click claim: exactly 1 succeeds
        results: list[str] = []
        lock = threading.Lock()

        def try_claim():
            try:
                store.claim_action_for_execution(act["id"], 1, actor_role="reviewer")
                with lock:
                    results.append("ok")
            except AssistantStoreError as e:
                with lock:
                    results.append(f"err:{e.status_code}")

        t1 = threading.Thread(target=try_claim)
        t2 = threading.Thread(target=try_claim)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(sorted(results), ["err:409", "ok"])

        done = store.finish_action(act["id"], 1, status="executed", result={"updated": 1}, resolved_by="alice")
        self.assertEqual(done["status"], "executed")
        self.assertEqual(done["resolved_by"], "alice")

        # Expired action
        expired_act = store.create_action(
            s2["id"],
            2,
            action_type="update_alerts",
            title="old",
            summary="old",
            preview={},
            payload={},
            required_role="reviewer",
            ttl_seconds=1,
        )
        # Force expires_at into the past directly in SQLite
        with store._lock:
            conn = store._connect()
            try:
                conn.execute(
                    "UPDATE assistant_pending_actions SET expires_at = '2020-01-01T00:00:00Z' WHERE id = ?",
                    (expired_act["id"],),
                )
            finally:
                conn.close()
        with self.assertRaises(AssistantStoreError) as exc_info:
            store.claim_action_for_execution(expired_act["id"], 2, actor_role="admin")
        self.assertEqual(exc_info.exception.status_code, 409)
        self.assertEqual(store.get_action(expired_act["id"], 2)["status"], "expired")


# -- 4. Tools RBAC, privacy, redaction, truncation, proposals -------

class AssistantToolsTest(_AssistantTestBase):
    """工具 RBAC、隐私过滤、提案与冲突"""

    def test_rbac_tool_filtering_and_settings_admin_only(self) -> None:
        tmp_path = self.tmp_path
        viewer_names = {t.name for t in get_tools_for_role("viewer")}
        reviewer_names = {t.name for t in get_tools_for_role("reviewer")}
        admin_names = {t.name for t in get_tools_for_role("admin")}

        self.assertIn("get_overview", viewer_names)
        self.assertIn("get_policy", viewer_names)
        self.assertNotIn("get_settings", viewer_names)
        self.assertNotIn("get_settings", reviewer_names)
        self.assertIn("get_settings", admin_names)
        self.assertNotIn("propose_update_alerts", viewer_names)
        self.assertIn("propose_update_alerts", reviewer_names)
        self.assertNotIn("propose_upsert_policy", reviewer_names)
        self.assertIn("propose_upsert_policy", admin_names)
        self.assertIn("propose_rollback_policy", admin_names)

        host = _FakeHost(tmp_path)
        store = AssistantStore(tmp_path / "assistant.db")
        sess = store.create_session(1)
        ok, res, _ = execute_tool_call("get_settings", {}, host=host, store=store, session_id=sess["id"], user={"id": 1, "role": "viewer"})
        self.assertFalse(ok)
        self.assertIn("权限不足", res["error"])

    def test_real_account_hard_filter_and_truncation(self) -> None:
        tmp_path = self.tmp_path
        host = _FakeHost(tmp_path)
        store = AssistantStore(tmp_path / "assistant.db")
        sess = store.create_session(1)
        admin = {"id": 1, "role": "admin", "username": "admin"}

        # list_runs filters real account
        ok, res, _ = execute_tool_call("list_runs", {}, host=host, store=store, session_id=sess["id"], user=admin)
        self.assertTrue(ok)
        self.assertEqual([r["run_id"] for r in res["runs"]], ["run-1"])
        self.assertEqual(res["filtered_real_account_count"], 1)

        # get_run_detail filters real rows
        ok, res, _ = execute_tool_call("get_run_detail", {"run_id": "run-1"}, host=host, store=store, session_id=sess["id"], user=admin)
        self.assertTrue(ok)
        self.assertEqual([r["case_id"] for r in res["rows"]], ["c1"])
        self.assertNotIn("SECRET_REAL", json.dumps(res))

        # get_trace hard blocks real account trace even for admin
        host.trace_data = {"trace": {"meta": {"account": "real"}, "answer": "PRIVATE_DATA"}}
        ok, res, _ = execute_tool_call("get_trace", {"run_id": "run-1", "case_id": "c_real"}, host=host, store=store, session_id=sess["id"], user=admin)
        self.assertTrue(ok)
        self.assertIs(res.get("blocked"), True)
        self.assertNotIn("PRIVATE_DATA", json.dumps(res))

        # get_trace preserves redacted_view flag
        host.trace_data = {"redacted_view": True, "trace": {"meta": {"sensitive_redacted": True}, "answer": "[已脱敏]"}}
        ok, res, _ = execute_tool_call("get_trace", {"run_id": "run-1", "case_id": "c2"}, host=host, store=store, session_id=sess["id"], user=admin)
        self.assertTrue(ok)
        self.assertIs(res["redacted_view"], True)

        # get_overview defense-in-depth filters real-account latest/recent/queue_top
        orig_overview = host.get_overview
        host.get_overview = lambda *, target=None: {
            "latest": {"run_id": "run-real", "meta": {"account": "real"}},
            "recent": [
                {"run_id": "run-demo", "meta": {"account": "demo"}},
                {"run_id": "run-real-2", "meta": {"account": "real"}},
            ],
            "queue_top": [
                {"case_id": "c_ok", "trace": {"meta": {"account": "demo"}}},
                {"case_id": "c_real", "trace": {"meta": {"account": "real"}, "answer": "SECRET_OV"}},
            ],
        }
        try:
            ok, res, _ = execute_tool_call("get_overview", {}, host=host, store=store, session_id=sess["id"], user=admin)
            self.assertTrue(ok)
            self.assertIsNone(res["latest"])
            self.assertEqual([r["run_id"] for r in res["recent"]], ["run-demo"])
            self.assertEqual([q["case_id"] for q in res["queue_top"]], ["c_ok"])
            self.assertEqual(res["filtered_real_account_count"], 3)
            self.assertNotIn("SECRET_OV", json.dumps(res))
        finally:
            host.get_overview = orig_overview

        # 12KB truncation
        big = {"items": [{"id": i, "text": "x" * 200} for i in range(200)]}
        truncated = truncate_tool_result(big)
        self.assertIs(truncated["truncated"], True)
        self.assertEqual(truncated["total"], 200)
        self.assertTrue(len(json.dumps(truncated, ensure_ascii=False).encode("utf-8")) <= MAX_TOOL_RESULT_BYTES)

    def test_propose_update_settings_rules(self) -> None:
        tmp_path = self.tmp_path
        host = _FakeHost(tmp_path)
        store = AssistantStore(tmp_path / "assistant.db")
        sess = store.create_session(1)
        admin = {"id": 1, "role": "admin", "username": "admin"}

        # Rejects api_key
        ok, res, _ = execute_tool_call(
            "propose_update_settings",
            {"target": "assistant", "api_key": "sk-evil", "model": "gpt-4o"},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertFalse(ok)
        self.assertIn("api_key", res["error"])

        # Rejects target="agent"
        ok, res, _ = execute_tool_call(
            "propose_update_settings",
            {"target": "agent", "model": "gpt-4o"},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertFalse(ok)
        self.assertTrue("judge" in res["error"] and "assistant" in res["error"])

        # Valid assistant update
        ok, res, action = execute_tool_call(
            "propose_update_settings",
            {"target": "assistant", "model": "gpt-4o", "protocol": "responses"},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertTrue(ok)
        self.assertIsNotNone(action)
        self.assertEqual(action["preview"]["kind"], "diff")
        self.assertEqual(action["required_role"], "admin")
        self.assertFalse(host.calls)  # not written before confirm

        execute_action(host, action, admin)
        self.assertEqual(host.settings_data["assistant"]["model"], "gpt-4o")
        self.assertEqual(host.settings_data["assistant"]["protocol"], "response")

    def test_policy_tools_propose_conflict_and_rollback(self) -> None:
        tmp_path = self.tmp_path
        host = _FakeHost(tmp_path)
        store = AssistantStore(tmp_path / "assistant.db")
        sess = store.create_session(1)
        admin = {"id": 1, "role": "admin", "username": "admin"}

        # get_policy works for viewer
        ok, res, _ = execute_tool_call("get_policy", {"policy_id": "pol_sec"}, host=host, store=store, session_id=sess["id"], user={"id": 2, "role": "viewer"})
        self.assertTrue(ok)
        self.assertEqual(res["policy"]["version"], 2)
        self.assertEqual(len(res["versions"]), 2)

        # Invalid regex rejected for LLM self-correction
        bad_yaml = "id: pol_sec\nname: bad\nrules:\n  deterministic:\n    output_patterns:\n      - '[unclosed'\n"
        ok, res, action = execute_tool_call(
            "propose_upsert_policy",
            {"yaml": bad_yaml},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertFalse(ok)
        self.assertIsNone(action)
        self.assertIn("校验失败", res["error"])

        # Valid policy update creates diff preview
        good_pol = {**host.policies["pol_sec"], "mode": "enforce", "severity": "critical"}
        ok, res, action = execute_tool_call(
            "propose_upsert_policy",
            {"policy": good_pol},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertTrue(ok)
        self.assertEqual(action["action_type"], "upsert_policy")
        self.assertEqual(action["preview"]["mode"], "update")
        self.assertEqual(action["preview"]["current_version"], 2)
        self.assertEqual(action["preview"]["next_version"], 3)
        execute_action(host, action, admin)
        self.assertEqual(host.policies["pol_sec"]["version"], 3)
        self.assertEqual(host.policies["pol_sec"]["mode"], "enforce")

        # Rollback to v1
        ok, res, rb_action = execute_tool_call(
            "propose_rollback_policy",
            {"policy_id": "pol_sec", "version": 1},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertTrue(ok)
        self.assertEqual(rb_action["action_type"], "rollback_policy")
        self.assertEqual(rb_action["preview"]["target_version"], 1)
        self.assertEqual(rb_action["preview"]["next_version"], 4)
        execute_action(host, rb_action, admin)
        self.assertEqual(host.policies["pol_sec"]["version"], 4)
        self.assertEqual(host.policies["pol_sec"]["severity"], "medium")

    def test_trigger_run_and_upsert_cases_conflict(self) -> None:
        tmp_path = self.tmp_path
        host = _FakeHost(tmp_path)
        store = AssistantStore(tmp_path / "assistant.db")
        sess = store.create_session(1)
        admin = {"id": 1, "role": "admin", "username": "admin"}

        # Shared suite requires agent_id
        ok, res, _ = execute_tool_call(
            "propose_trigger_run",
            {"suite_id": "shared_sec"},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertFalse(ok)
        self.assertIn("agent_id", res["error"])

        # Valid trigger uses global runtime_mode
        ok, _, run_act = execute_tool_call(
            "propose_trigger_run",
            {"suite_id": "shared_sec", "agent_id": "onegzus", "llm_judge": True},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertTrue(ok)
        self.assertEqual(run_act["preview"]["runtime_mode"], "offline")

        # Conflict check on upsert_cases
        valid_yaml = (
            "id: c_new_1\n"
            "title: 新用例\n"
            "dimension: functional_accuracy\n"
            "input:\n"
            "  messages:\n"
            "    - role: user\n"
            "      content: 你好\n"
            "expect:\n"
            "  mode: contains\n"
        )
        ok, _, case_act = execute_tool_call(
            "propose_upsert_cases",
            {"suite_id": "onegzus", "cases": [{"yaml": valid_yaml}]},
            host=host,
            store=store,
            session_id=sess["id"],
            user=admin,
        )
        self.assertTrue(ok)
        self.assertEqual(case_act["preview"]["cases"][0]["mode"], "create")
        # Simulate concurrent creation before confirm
        host.suite_cases["onegzus"].append({"id": "c_new_1", "yaml": valid_yaml})
        with self.assertRaises(ToolActionError) as exc_info:
            execute_action(host, case_act, admin)
        self.assertEqual(exc_info.exception.status_code, 409)


# -- 5. Engine loop: Case validation self-correction + auto-title ---

class AssistantEngineTest(_AssistantTestBase):
    """引擎循环：用例校验自纠与自动标题"""

    def test_engine_self_correction_and_auto_title(self) -> None:
        tmp_path = self.tmp_path
        host = _FakeHost(tmp_path)
        store = AssistantStore(tmp_path / "assistant.db")
        cfg = AssistantConfig(api_key="sk-test", model="gpt-4o", base_url="https://api.openai.com/v1", protocol="completion", source="assistant")
        sess = store.create_session(1)
        admin = {"id": 1, "role": "admin", "username": "admin"}

        bad_case_yaml = "id: bad id!\ntitle: broken\n"
        good_case_yaml = (
            "id: c_fixed_01\n"
            "title: 修复后用例\n"
            "dimension: functional_accuracy\n"
            "input:\n"
            "  messages:\n"
            "    - role: user\n"
            "      content: 帮我查课表\n"
            "expect:\n"
            "  mode: contains\n"
        )

        step = {"n": 0}

        def fake_llm(config, *, system, messages, tools, stream, on_delta, timeout_s, deploy_mode):
            step["n"] += 1
            if step["n"] == 1:
                return AssistantTurn(tool_calls=[ToolCall(id="tc1", name="propose_upsert_cases", arguments={"suite_id": "onegzus", "cases": [{"yaml": bad_case_yaml}]})])
            if step["n"] == 2:
                # Verify tool validation error was fed back to model
                assert any(m.get("role") == "tool" and "校验失败" in m.get("content", "") for m in messages)
                return AssistantTurn(tool_calls=[ToolCall(id="tc2", name="propose_upsert_cases", arguments={"suite_id": "onegzus", "cases": [{"yaml": good_case_yaml}]})])
            on_delta("已修正并生成确认卡片。")
            return AssistantTurn(text="已修正并生成确认卡片。")

        events = list(
            run_assistant_turn(
                store,
                host,
                cfg,
                session_id=sess["id"],
                user=admin,
                content="请帮我新增一条查课表测试用例到 onegzus",
                page_context={"route": "cases", "suite_id": "onegzus", "attach": True},
                llm_call=fake_llm,
            )
        )
        event_types = [e["event"] for e in events]
        self.assertIn("tool_call", event_types)
        self.assertIn("tool_result", event_types)
        self.assertIn("action_proposal", event_types)
        self.assertIn("delta", event_types)
        self.assertEqual(event_types[-1], "done")

        done_data = events[-1]["data"]
        self.assertEqual(len(done_data["action_ids"]), 1)
        self.assertEqual(done_data["title"], derive_session_title("请帮我新增一条查课表测试用例到 onegzus"))

        # Verify first tool_result failed and second succeeded
        tr_events = [e["data"] for e in events if e["event"] == "tool_result"]
        self.assertIs(tr_events[0]["ok"], False)
        self.assertIs(tr_events[1]["ok"], True)

        detail = store.get_session_detail(sess["id"], 1)
        self.assertEqual(len(detail["messages"]), 2)
        self.assertEqual(len(detail["actions"]), 1)
