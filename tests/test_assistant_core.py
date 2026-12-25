"""Unit tests for agentlens.assistant core package (zero external network calls)."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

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


# -- 1. Config tests ------------------------------------------------

def test_config_priority_fallback_and_no_key_leak(tmp_path: Path) -> None:
    a_env = tmp_path / ".env.assistant"
    j_env = tmp_path / ".env.judge"

    # Unconfigured
    cfg = load_assistant_config(a_env, j_env, environ={})
    assert cfg.source == "unconfigured"
    assert not cfg.configured
    assert "api_key" not in cfg.public_info()

    # Fallback to judge when assistant missing model (incomplete)
    a_env.write_text("AGENTLENS_ASSISTANT_API_KEY=sk-assistant-only\n", encoding="utf-8")
    j_env.write_text(
        "AGENTLENS_JUDGE_API_KEY=sk-judge-secret\n"
        "AGENTLENS_JUDGE_MODEL=claude-3-5-sonnet\n"
        "AGENTLENS_JUDGE_PROTOCOL=claude\n",
        encoding="utf-8",
    )
    cfg = load_assistant_config(a_env, j_env, environ={})
    assert cfg.source == "judge_fallback"
    assert cfg.configured
    assert cfg.protocol == "anthropic"
    assert cfg.base_url == "https://api.anthropic.com/v1"
    assert "sk-judge-secret" not in repr(cfg)
    assert "sk-judge-secret" not in json.dumps(cfg.public_info())

    # Assistant complete overrides judge
    a_env.write_text(
        "AGENTLENS_ASSISTANT_API_KEY=sk-assistant-real\n"
        "AGENTLENS_ASSISTANT_MODEL=gpt-4o\n"
        "AGENTLENS_ASSISTANT_BASE_URL=https://example.com/v1/\n"
        "AGENTLENS_ASSISTANT_PROTOCOL=responses\n",
        encoding="utf-8",
    )
    cfg = load_assistant_config(a_env, j_env, environ={})
    assert cfg.source == "assistant"
    assert cfg.model == "gpt-4o"
    assert cfg.base_url == "https://example.com/v1"
    assert cfg.protocol == "response"
    assert "sk-assistant-real" not in repr(cfg)


# -- 2. LLM client multi-protocol + streaming + fallback ------------

def test_llm_client_completion_stream_and_tool_calls(monkeypatch: pytest.MonkeyPatch) -> None:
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

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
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
    assert captured[0]["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured[0]["body"]["tools"][0]["type"] == "function"
    assert "".join(deltas) == "Checking now."
    assert turn.text == "Checking now."
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0].to_dict() == {"id": "call_1", "name": "list_runs", "arguments": {"limit": 5}}


def test_llm_client_response_protocol_stream(monkeypatch: pytest.MonkeyPatch) -> None:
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

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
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
    assert captured[0]["url"] == "https://api.openai.com/v1/responses"
    assert captured[0]["body"]["instructions"] == "sys"
    assert any(item.get("type") == "function_call_output" for item in captured[0]["body"]["input"])
    assert deltas == ["Hello"]
    assert turn.tool_calls[0].to_dict() == {"id": "call_r1", "name": "get_overview", "arguments": {"target": "onegzus"}}
    assert turn.usage == {"input_tokens": 10}


def test_llm_client_anthropic_protocol_and_stream_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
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

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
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
    assert len(attempts) == 2
    assert attempts[0]["url"] == "https://api.anthropic.com/v1/messages"
    assert attempts[0]["stream"] is True
    assert attempts[1]["stream"] is False
    # Adjacent tool results grouped into a single user message
    last_msg = attempts[1]["body"]["messages"][-1]
    assert last_msg["role"] == "user"
    assert [b["type"] for b in last_msg["content"]] == ["tool_result", "tool_result"]
    assert turn.text == "Let me inspect."
    assert deltas == ["Let me inspect."]
    assert turn.tool_calls[0].to_dict() == {"id": "toolu_1", "name": "get_policy", "arguments": {"policy_id": "pol_sec"}}


def test_llm_client_ssrf_blocked_in_cloud_mode() -> None:
    cfg = AssistantConfig(api_key="sk-test", model="gpt-4o", base_url="http://169.254.169.254/v1", protocol="completion", source="assistant")
    with pytest.raises(AssistantLLMError, match="安全校验"):
        call_assistant_llm(cfg, system="sys", messages=[{"role": "user", "content": "hi"}], deploy_mode="cloud")


def test_llm_client_no_fallback_after_partial_delta(monkeypatch: pytest.MonkeyPatch) -> None:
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

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    cfg = AssistantConfig(api_key="sk-test", model="gpt-4o", base_url="https://api.openai.com/v1", protocol="completion", source="assistant")
    deltas: list[str] = []
    with pytest.raises(AssistantLLMError):
        call_assistant_llm(cfg, system="sys", messages=[{"role": "user", "content": "hi"}], on_delta=deltas.append)
    assert calls == 1
    assert deltas == ["partial"]


# -- 3. Store tests (user isolation, atomic claim, expiry) ----------

def test_store_user_isolation_and_atomic_claim(tmp_path: Path) -> None:
    store = AssistantStore(tmp_path / "assistant.db")
    s1 = store.create_session(1, "用户A对话")
    s2 = store.create_session(2, "用户B对话")

    assert store.get_session(s1["id"], 2) is None
    assert len(store.list_sessions(1)) == 1
    assert len(store.list_sessions(2)) == 1
    with pytest.raises(AssistantStoreError) as exc_info:
        store.append_message(s1["id"], 2, "user", "steal")
    assert exc_info.value.status_code == 404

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
    with pytest.raises(AssistantStoreError) as exc_info:
        store.claim_action_for_execution(act["id"], 2, actor_role="admin")
    assert exc_info.value.status_code == 404
    # Insufficient role
    with pytest.raises(AssistantStoreError) as exc_info:
        store.claim_action_for_execution(act["id"], 1, actor_role="viewer")
    assert exc_info.value.status_code == 403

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
    assert sorted(results) == ["err:409", "ok"]

    done = store.finish_action(act["id"], 1, status="executed", result={"updated": 1}, resolved_by="alice")
    assert done["status"] == "executed"
    assert done["resolved_by"] == "alice"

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
    with pytest.raises(AssistantStoreError) as exc_info:
        store.claim_action_for_execution(expired_act["id"], 2, actor_role="admin")
    assert exc_info.value.status_code == 409
    assert store.get_action(expired_act["id"], 2)["status"] == "expired"


# -- 4. Tools RBAC, privacy, redaction, truncation, proposals -------

def test_rbac_tool_filtering_and_settings_admin_only(tmp_path: Path) -> None:
    viewer_names = {t.name for t in get_tools_for_role("viewer")}
    reviewer_names = {t.name for t in get_tools_for_role("reviewer")}
    admin_names = {t.name for t in get_tools_for_role("admin")}

    assert "get_overview" in viewer_names
    assert "get_policy" in viewer_names
    assert "get_settings" not in viewer_names
    assert "get_settings" not in reviewer_names
    assert "get_settings" in admin_names
    assert "propose_update_alerts" not in viewer_names
    assert "propose_update_alerts" in reviewer_names
    assert "propose_upsert_policy" not in reviewer_names
    assert "propose_upsert_policy" in admin_names
    assert "propose_rollback_policy" in admin_names

    host = _FakeHost(tmp_path)
    store = AssistantStore(tmp_path / "assistant.db")
    sess = store.create_session(1)
    ok, res, _ = execute_tool_call("get_settings", {}, host=host, store=store, session_id=sess["id"], user={"id": 1, "role": "viewer"})
    assert not ok
    assert "权限不足" in res["error"]


def test_real_account_hard_filter_and_truncation(tmp_path: Path) -> None:
    host = _FakeHost(tmp_path)
    store = AssistantStore(tmp_path / "assistant.db")
    sess = store.create_session(1)
    admin = {"id": 1, "role": "admin", "username": "admin"}

    # list_runs filters real account
    ok, res, _ = execute_tool_call("list_runs", {}, host=host, store=store, session_id=sess["id"], user=admin)
    assert ok
    assert [r["run_id"] for r in res["runs"]] == ["run-1"]
    assert res["filtered_real_account_count"] == 1

    # get_run_detail filters real rows
    ok, res, _ = execute_tool_call("get_run_detail", {"run_id": "run-1"}, host=host, store=store, session_id=sess["id"], user=admin)
    assert ok
    assert [r["case_id"] for r in res["rows"]] == ["c1"]
    assert "SECRET_REAL" not in json.dumps(res)

    # get_trace hard blocks real account trace even for admin
    host.trace_data = {"trace": {"meta": {"account": "real"}, "answer": "PRIVATE_DATA"}}
    ok, res, _ = execute_tool_call("get_trace", {"run_id": "run-1", "case_id": "c_real"}, host=host, store=store, session_id=sess["id"], user=admin)
    assert ok
    assert res.get("blocked") is True
    assert "PRIVATE_DATA" not in json.dumps(res)

    # get_trace preserves redacted_view flag
    host.trace_data = {"redacted_view": True, "trace": {"meta": {"sensitive_redacted": True}, "answer": "[已脱敏]"}}
    ok, res, _ = execute_tool_call("get_trace", {"run_id": "run-1", "case_id": "c2"}, host=host, store=store, session_id=sess["id"], user=admin)
    assert ok
    assert res["redacted_view"] is True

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
        assert ok
        assert res["latest"] is None
        assert [r["run_id"] for r in res["recent"]] == ["run-demo"]
        assert [q["case_id"] for q in res["queue_top"]] == ["c_ok"]
        assert res["filtered_real_account_count"] == 3
        assert "SECRET_OV" not in json.dumps(res)
    finally:
        host.get_overview = orig_overview

    # 12KB truncation
    big = {"items": [{"id": i, "text": "x" * 200} for i in range(200)]}
    truncated = truncate_tool_result(big)
    assert truncated["truncated"] is True
    assert truncated["total"] == 200
    assert len(json.dumps(truncated, ensure_ascii=False).encode("utf-8")) <= MAX_TOOL_RESULT_BYTES


def test_propose_update_settings_rules(tmp_path: Path) -> None:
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
    assert not ok
    assert "api_key" in res["error"]

    # Rejects target="agent"
    ok, res, _ = execute_tool_call(
        "propose_update_settings",
        {"target": "agent", "model": "gpt-4o"},
        host=host,
        store=store,
        session_id=sess["id"],
        user=admin,
    )
    assert not ok
    assert "judge" in res["error"] and "assistant" in res["error"]

    # Valid assistant update
    ok, res, action = execute_tool_call(
        "propose_update_settings",
        {"target": "assistant", "model": "gpt-4o", "protocol": "responses"},
        host=host,
        store=store,
        session_id=sess["id"],
        user=admin,
    )
    assert ok
    assert action is not None
    assert action["preview"]["kind"] == "diff"
    assert action["required_role"] == "admin"
    assert not host.calls  # not written before confirm

    execute_action(host, action, admin)
    assert host.settings_data["assistant"]["model"] == "gpt-4o"
    assert host.settings_data["assistant"]["protocol"] == "response"


def test_policy_tools_propose_conflict_and_rollback(tmp_path: Path) -> None:
    host = _FakeHost(tmp_path)
    store = AssistantStore(tmp_path / "assistant.db")
    sess = store.create_session(1)
    admin = {"id": 1, "role": "admin", "username": "admin"}

    # get_policy works for viewer
    ok, res, _ = execute_tool_call("get_policy", {"policy_id": "pol_sec"}, host=host, store=store, session_id=sess["id"], user={"id": 2, "role": "viewer"})
    assert ok
    assert res["policy"]["version"] == 2
    assert len(res["versions"]) == 2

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
    assert not ok
    assert action is None
    assert "校验失败" in res["error"]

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
    assert ok
    assert action["action_type"] == "upsert_policy"
    assert action["preview"]["mode"] == "update"
    assert action["preview"]["current_version"] == 2
    assert action["preview"]["next_version"] == 3
    execute_action(host, action, admin)
    assert host.policies["pol_sec"]["version"] == 3
    assert host.policies["pol_sec"]["mode"] == "enforce"

    # Rollback to v1
    ok, res, rb_action = execute_tool_call(
        "propose_rollback_policy",
        {"policy_id": "pol_sec", "version": 1},
        host=host,
        store=store,
        session_id=sess["id"],
        user=admin,
    )
    assert ok
    assert rb_action["action_type"] == "rollback_policy"
    assert rb_action["preview"]["target_version"] == 1
    assert rb_action["preview"]["next_version"] == 4
    execute_action(host, rb_action, admin)
    assert host.policies["pol_sec"]["version"] == 4
    assert host.policies["pol_sec"]["severity"] == "medium"


def test_trigger_run_and_upsert_cases_conflict(tmp_path: Path) -> None:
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
    assert not ok
    assert "agent_id" in res["error"]

    # Valid trigger uses global runtime_mode
    ok, _, run_act = execute_tool_call(
        "propose_trigger_run",
        {"suite_id": "shared_sec", "agent_id": "onegzus", "llm_judge": True},
        host=host,
        store=store,
        session_id=sess["id"],
        user=admin,
    )
    assert ok
    assert run_act["preview"]["runtime_mode"] == "offline"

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
    assert ok
    assert case_act["preview"]["cases"][0]["mode"] == "create"
    # Simulate concurrent creation before confirm
    host.suite_cases["onegzus"].append({"id": "c_new_1", "yaml": valid_yaml})
    with pytest.raises(ToolActionError) as exc_info:
        execute_action(host, case_act, admin)
    assert exc_info.value.status_code == 409


# -- 5. Engine loop: Case validation self-correction + auto-title ---

def test_engine_self_correction_and_auto_title(tmp_path: Path) -> None:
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
    assert "tool_call" in event_types
    assert "tool_result" in event_types
    assert "action_proposal" in event_types
    assert "delta" in event_types
    assert event_types[-1] == "done"

    done_data = events[-1]["data"]
    assert len(done_data["action_ids"]) == 1
    assert done_data["title"] == derive_session_title("请帮我新增一条查课表测试用例到 onegzus")

    # Verify first tool_result failed and second succeeded
    tr_events = [e["data"] for e in events if e["event"] == "tool_result"]
    assert tr_events[0]["ok"] is False
    assert tr_events[1]["ok"] is True

    detail = store.get_session_detail(sess["id"], 1)
    assert len(detail["messages"]) == 2
    assert len(detail["actions"]) == 1
