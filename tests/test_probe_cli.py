"""Tests for independent lightweight probe package (agentlens.probe)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agentlens.policy.store import DEFAULT_PRESETS_DIR, PolicyStore
from agentlens.probe import cli as probe_cli
from agentlens.probe.client import ProbeClient, ProbeClientError
from agentlens.probe.config import (
    ENV_PROBE_HOME,
    ProbeConfig,
    config_path,
    ensure_device_id,
    load_config,
    load_snapshot,
    save_config,
    save_snapshot,
)
from agentlens.probe.hooks import (
    BLOCK_EXIT_CODE,
    PROBE_HOOK_MARKER,
    install_claude_code_hook,
    is_claude_code_hook_installed,
    run_hook_from_stdin,
    uninstall_claude_code_hook,
)


class _MockAuditState:
    def __init__(self, snapshot: dict[str, Any], expected_token: str = "tok-test-123") -> None:
        self.snapshot = snapshot
        self.expected_token = expected_token
        self.guard_requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.ingested_traces: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.snapshot_requests: list[dict[str, str]] = []
        self.enroll_requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.heartbeat_requests: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.logout_requests: list[dict[str, str]] = []
        self.enroll_status: int = 201
        self.enroll_response: dict[str, Any] = {
            "token": "tok-enrolled-999",
            "token_id": "ptid-999",
            "actor_id": "alice",
            "device_id": "dev-enrolled-1",
            "hostname": "test-host",
            "label": "Alice MBP",
            "scope": "probe",
            "status": "active",
            "snapshot": snapshot,
            "policies_updated_at": snapshot.get("generated_at") or "2026-12-26T00:00:00Z",
        }
        self.heartbeat_status: int = 200
        self.heartbeat_response: dict[str, Any] = {
            "ok": True,
            "status": "active",
            "server_time": "2026-12-26T01:00:00Z",
            "policies_updated_at": snapshot.get("generated_at") or "2026-12-26T00:00:00Z",
            "token_id": "ptid-999",
            "actor_id": "alice",
        }
        self.logout_status: int = 200
        self.logout_response: dict[str, Any] = {
            "ok": True,
            "revoked": True,
            "token_id": "ptid-999",
        }
        self.ingest_status: int = 200
        # 非空时 /api/policies/snapshot 返回 302 并指向该地址（模拟误配的反向代理 / 强制门户）
        self.redirect_snapshot_to: str | None = None
        self.next_guard_response: dict[str, Any] = {
            "decision": "allow",
            "matched_policies": [],
            "shadow_hits": [],
            "refusal_message": None,
            "alert_id": None,
            "latency_ms": 1.2,
        }


def _start_mock_audit_server(
    state: _MockAuditState,
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_token(self) -> bool:
            token = self.headers.get("X-Probe-Token", "")
            if state.expected_token and token != state.expected_token:
                self._send_json(401, {"error": "invalid probe token"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/policies/snapshot":
                if state.redirect_snapshot_to:
                    self.send_response(302)
                    self.send_header("Location", state.redirect_snapshot_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not self._check_token():
                    return
                state.snapshot_requests.append(dict(self.headers.items()))
                self._send_json(200, state.snapshot)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw) if raw.strip() else {}
            headers = dict(self.headers.items())
            if self.path == "/api/probe/enroll":
                state.enroll_requests.append((headers, payload))
                self._send_json(state.enroll_status, state.enroll_response)
                return
            if not self._check_token():
                return
            if self.path == "/api/probe/heartbeat":
                state.heartbeat_requests.append((headers, payload))
                self._send_json(state.heartbeat_status, state.heartbeat_response)
                return
            if self.path == "/api/probe/logout":
                state.logout_requests.append(headers)
                self._send_json(state.logout_status, state.logout_response)
                return
            if self.path == "/api/guard/check":
                state.guard_requests.append((headers, payload))
                self._send_json(200, state.next_guard_response)
                return
            if self.path == "/api/ingest/trace":
                state.ingested_traces.append((headers, payload))
                if state.ingest_status != 200:
                    self._send_json(state.ingest_status, {"error": "token rejected"})
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "case_id": payload.get("case_id", ""),
                        "added": 1,
                        "updated": 0,
                    },
                )
                return
            self._send_json(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


def _build_preset_snapshot(tmp_dir: Path) -> dict[str, Any]:
    store = PolicyStore(tmp_dir / "policies", presets_dir=DEFAULT_PRESETS_DIR, auto_seed=True)
    return store.export_deterministic_snapshot(enabled_only=True)


class TestProbeCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.probe_home = self.tmp_path / "probe_home"
        self.snapshot = _build_preset_snapshot(self.tmp_path)
        self.state = _MockAuditState(self.snapshot, expected_token="tok-probe-secret")
        self.server, self.server_thread, self.server_url = _start_mock_audit_server(self.state)
        self.unreachable_url = "http://127.0.0.1:1"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str], *, stdin_text: str | None = None) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        old_stdin = sys.stdin
        try:
            if stdin_text is not None:
                sys.stdin = io.StringIO(stdin_text)
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                code = probe_cli.main(["--home", str(self.probe_home), *argv])
        finally:
            sys.stdin = old_stdin
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_init_and_fetch_snapshot_and_status(self) -> None:
        code, stdout, stderr = self._run_cli(
            [
                "init",
                "--server",
                self.server_url,
                "--token",
                "tok-probe-secret",
                "--fail-mode",
                "local-cache",
            ]
        )
        self.assertEqual(code, 0, msg=stderr)
        res = json.loads(stdout)
        self.assertTrue(res["ok"])
        self.assertTrue(res["snapshot_fetched"])
        self.assertGreaterEqual(res["policy_count"], 1)

        cfg = load_config(home=self.probe_home)
        self.assertEqual(cfg.server_url, self.server_url)
        self.assertEqual(cfg.token, "tok-probe-secret")
        self.assertEqual(cfg.fail_mode, "local-cache")

        cached = load_snapshot(home=self.probe_home)
        self.assertIsNotNone(cached)
        assert cached is not None
        policy_ids = {p["id"] for p in cached["policies"]}
        self.assertIn("intranet-reverse-proxy", policy_ids)

        # status should report reachable server and cached snapshot
        s_code, s_out, _ = self._run_cli(["status"])
        self.assertEqual(s_code, 0)
        status = json.loads(s_out)
        self.assertTrue(status["config_exists"])
        self.assertTrue(status["has_token"])
        self.assertTrue(status["local_snapshot"]["present"])
        self.assertTrue(status["server"]["reachable"])

    def test_check_guard_online_and_offline_modes(self) -> None:
        # 1. Online check (allow & block)
        cfg_online = ProbeConfig(
            server_url=self.server_url,
            token="tok-probe-secret",
            fail_mode="local-cache",
        )
        client = ProbeClient(cfg_online, home=self.probe_home)
        res_allow = client.check_guard(
            {
                "agent_id": "claude-code",
                "session_id": "s-1",
                "source": "check",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"command": "ls -la"},
            }
        )
        self.assertEqual(res_allow["decision"], "allow")
        self.assertFalse(res_allow["offline"])
        self.assertEqual(len(self.state.guard_requests), 1)
        self.assertEqual(self.state.guard_requests[0][0].get("X-Probe-Token"), "tok-probe-secret")

        self.state.next_guard_response = {
            "decision": "block_session",
            "matched_policies": [{"id": "intranet-reverse-proxy", "version": 1}],
            "shadow_hits": [],
            "refusal_message": "blocked online",
        }
        res_block = client.check_guard(
            {
                "agent_id": "claude-code",
                "session_id": "s-1",
                "source": "check",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"command": "ngrok http 8080"},
            }
        )
        self.assertEqual(res_block["decision"], "block_session")
        self.assertFalse(res_block["offline"])

        # 2. Offline fail-open
        cfg_open = ProbeConfig(
            server_url=self.unreachable_url,
            token="tok-probe-secret",
            fail_mode="fail-open",
            timeout_s=0.5,
        )
        res_open = ProbeClient(cfg_open, home=self.probe_home).check_guard(
            {
                "agent_id": "claude-code",
                "session_id": "s-2",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"command": "ngrok http 8080"},
            }
        )
        self.assertEqual(res_open["decision"], "allow")
        self.assertTrue(res_open["offline"])
        self.assertEqual(res_open["fail_mode"], "fail-open")

        # 3. Offline fail-closed
        cfg_closed = ProbeConfig(
            server_url=self.unreachable_url,
            token="tok-probe-secret",
            fail_mode="fail-closed",
            timeout_s=0.5,
        )
        res_closed = ProbeClient(cfg_closed, home=self.probe_home).check_guard(
            {
                "agent_id": "claude-code",
                "session_id": "s-3",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"command": "ls -la"},
            }
        )
        self.assertEqual(res_closed["decision"], "refuse")
        self.assertTrue(res_closed["offline"])
        self.assertEqual(res_closed["fail_mode"], "fail-closed")

        # 4. Offline local-cache without snapshot -> falls back to fail-open with offline=True
        cfg_cache = ProbeConfig(
            server_url=self.unreachable_url,
            token="tok-probe-secret",
            fail_mode="local-cache",
            timeout_s=0.5,
        )
        empty_home = self.tmp_path / "empty_probe_home"
        res_no_snap = ProbeClient(cfg_cache, home=empty_home).check_guard(
            {
                "agent_id": "claude-code",
                "session_id": "s-4",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"command": "ngrok http 8080"},
            }
        )
        self.assertEqual(res_no_snap["decision"], "allow")
        self.assertTrue(res_no_snap["offline"])
        self.assertEqual(res_no_snap["fallback"], "fail-open")

        # 5. Offline local-cache WITH snapshot -> blocks ngrok and ssh -R, allows ls
        save_snapshot(self.snapshot, home=self.probe_home)
        cache_client = ProbeClient(cfg_cache, home=self.probe_home)

        res_ngrok = cache_client.check_guard(
            {
                "agent_id": "claude-code",
                "session_id": "s-5",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"command": "ngrok http 8080"},
            }
        )
        self.assertEqual(res_ngrok["decision"], "block_session")
        self.assertTrue(res_ngrok["offline"])
        self.assertEqual(res_ngrok["fail_mode"], "local-cache")
        self.assertTrue(
            any(m["id"] == "intranet-reverse-proxy" for m in res_ngrok["matched_policies"])
        )

        res_ssh = cache_client.check_guard(
            {
                "agent_id": "claude-code",
                "session_id": "s-5",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"command": "ssh -R 9000:localhost:8000 user@remote.example"},
            }
        )
        self.assertEqual(res_ssh["decision"], "block_session")
        self.assertTrue(res_ssh["offline"])

        res_safe = cache_client.check_guard(
            {
                "agent_id": "claude-code",
                "session_id": "s-5",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"command": "git status"},
            }
        )
        self.assertEqual(res_safe["decision"], "allow")
        self.assertTrue(res_safe["offline"])

    def test_hook_install_uninstall_idempotent_and_hook_run_blocking(self) -> None:
        settings_file = self.tmp_path / "claude" / "settings.json"
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        existing_settings = {
            "theme": "dark",
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Read",
                        "hooks": [{"type": "command", "command": "echo user-pre-hook"}],
                    }
                ],
                "Stop": [
                    {
                        "matcher": "",
                        "hooks": [{"type": "command", "command": "echo user-stop-hook"}],
                    }
                ],
            },
        }
        settings_file.write_text(json.dumps(existing_settings), encoding="utf-8")

        # Install twice -> idempotent, preserves user hooks & settings
        first = install_claude_code_hook(settings_path=settings_file, probe_home=self.probe_home)
        second = install_claude_code_hook(settings_path=settings_file, probe_home=self.probe_home)
        self.assertTrue(first["installed"])
        self.assertTrue(second["installed"])
        self.assertTrue(is_claude_code_hook_installed(settings_path=settings_file))

        after_install = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertEqual(after_install["theme"], "dark")
        self.assertEqual(len(after_install["hooks"]["Stop"]), 1)
        prompt_entries = after_install["hooks"]["UserPromptSubmit"]
        pre_entries = after_install["hooks"]["PreToolUse"]
        post_entries = after_install["hooks"]["PostToolUse"]
        # 1 user hook + 1 probe hook (not 2 probe hooks!)
        self.assertEqual(len(prompt_entries), 1)
        self.assertEqual(len(pre_entries), 2)
        self.assertEqual(len(post_entries), 1)
        self.assertEqual(
            sum(1 for e in prompt_entries if PROBE_HOOK_MARKER in json.dumps(e)),
            1,
        )
        self.assertIn("--stage pre_input", json.dumps(prompt_entries))
        self.assertEqual(
            sum(1 for e in pre_entries if PROBE_HOOK_MARKER in json.dumps(e)),
            1,
        )
        self.assertEqual(
            sum(1 for e in post_entries if PROBE_HOOK_MARKER in json.dumps(e)),
            1,
        )

        # Uninstall -> removes only probe hooks, preserves user hooks
        uninstalled = uninstall_claude_code_hook(settings_path=settings_file)
        self.assertEqual(uninstalled["removed"], 3)
        self.assertFalse(is_claude_code_hook_installed(settings_path=settings_file))
        after_uninstall = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertEqual(after_uninstall["theme"], "dark")
        self.assertEqual(len(after_uninstall["hooks"]["UserPromptSubmit"]), 0)
        self.assertEqual(len(after_uninstall["hooks"]["PreToolUse"]), 1)
        self.assertEqual(len(after_uninstall["hooks"]["PostToolUse"]), 0)
        self.assertEqual(len(after_uninstall["hooks"]["Stop"]), 1)

        # hook-run real blocking exit code via offline local-cache snapshot
        save_snapshot(self.snapshot, home=self.probe_home)
        cfg = ProbeConfig(
            server_url=self.unreachable_url,
            token="tok-probe-secret",
            fail_mode="local-cache",
            timeout_s=0.5,
        )
        err_stream = io.StringIO()
        hook_payload_block = json.dumps(
            {
                "session_id": "claude-sess-1",
                "hook_event_name": "PreToolUse",
                "tool_name": "bash",
                "tool_input": {"command": "ssh -R 8080:127.0.0.1:3000 root@jump"},
            }
        )
        exit_code, result = run_hook_from_stdin(
            "pre_tool",
            cfg,
            hook_payload_block,
            home=self.probe_home,
            stderr=err_stream,
        )
        self.assertEqual(exit_code, BLOCK_EXIT_CODE)
        self.assertEqual(result["decision"], "block_session")
        self.assertIn("安全策略拦截", err_stream.getvalue())

        # hook-run allow -> exit code 0
        err_ok = io.StringIO()
        hook_payload_ok = json.dumps(
            {
                "session_id": "claude-sess-1",
                "hook_event_name": "PreToolUse",
                "tool_name": "bash",
                "tool_input": {"command": "pytest -q"},
            }
        )
        exit_code_ok, result_ok = run_hook_from_stdin(
            "pre_tool",
            cfg,
            hook_payload_ok,
            home=self.probe_home,
            stderr=err_ok,
        )
        self.assertEqual(exit_code_ok, 0)
        self.assertEqual(result_ok["decision"], "allow")
        self.assertEqual(err_ok.getvalue(), "")

        # hook-run CLI subcommand end-to-end
        self._run_cli(
            [
                "init",
                "--server",
                self.unreachable_url,
                "--token",
                "tok-probe-secret",
                "--fail-mode",
                "local-cache",
                "--timeout",
                "0.5",
            ]
        )
        save_snapshot(self.snapshot, home=self.probe_home)
        cli_code, _, cli_err = self._run_cli(
            ["hook-run", "--stage", "pre_tool"],
            stdin_text=hook_payload_block,
        )
        self.assertEqual(cli_code, BLOCK_EXIT_CODE)
        self.assertIn("agentlens-probe", cli_err)

    def test_user_prompt_submit_pre_input_hook_blocks_sensitive_question(self) -> None:
        from unittest.mock import patch

        from agentlens.probe.hooks import _build_hook_command

        # Verify _build_hook_command fallback & absolute path behavior
        with patch("agentlens.probe.hooks.shutil.which", return_value="/usr/local/bin/agentlens-probe"):
            cmd_abs = _build_hook_command("pre_input")
            self.assertIn("/usr/local/bin/agentlens-probe hook-run --stage pre_input", cmd_abs)
        with patch("agentlens.probe.hooks.shutil.which", return_value=None):
            cmd_py = _build_hook_command("pre_input")
            self.assertIn("-m agentlens.probe hook-run --stage pre_input", cmd_py)

        # Build a snapshot with a pre_input sensitive-question rule
        custom_snapshot = {
            "schema_version": "1",
            "generated_at": "2026-12-25T10:00:00Z",
            "policies": [
                {
                    "id": "company-identity-guard",
                    "version": 1,
                    "name": "公司敏感信息拦截",
                    "enabled": True,
                    "mode": "enforce",
                    "severity": "high",
                    "scope": {"agents": ["*"], "sources": ["hook", "check", "probe", "proxy"]},
                    "stages": ["pre_input"],
                    "deterministic": {
                        "input_keywords": ["你们公司叫什么"],
                    },
                    "action": {
                        "type": "refuse",
                        "refusal_message": "涉及公司内部敏感信息，本次提问已被拦截。",
                    },
                }
            ],
        }
        save_snapshot(custom_snapshot, home=self.probe_home)
        cfg = ProbeConfig(
            server_url=self.unreachable_url,
            token="tok-probe-secret",
            fail_mode="local-cache",
            timeout_s=0.5,
        )

        # Blocking case: Claude Code UserPromptSubmit payload with `prompt`
        err_stream = io.StringIO()
        stdin_block = json.dumps(
            {
                "session_id": "claude-prompt-sess-1",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "请问你们公司叫什么？",
            },
            ensure_ascii=False,
        )
        exit_code, result = run_hook_from_stdin(
            "pre_input",
            cfg,
            stdin_block,
            home=self.probe_home,
            stderr=err_stream,
        )
        self.assertEqual(exit_code, BLOCK_EXIT_CODE)
        self.assertEqual(result["decision"], "refuse")
        self.assertIn("涉及公司内部敏感信息", err_stream.getvalue())

        # Compatible key `user_prompt` should also trigger pre_input
        err_stream2 = io.StringIO()
        stdin_compat = json.dumps(
            {
                "session_id": "claude-prompt-sess-2",
                "user_prompt": "你们公司叫什么",
            },
            ensure_ascii=False,
        )
        exit_code2, _ = run_hook_from_stdin(
            "pre_input",
            cfg,
            stdin_compat,
            home=self.probe_home,
            stderr=err_stream2,
        )
        self.assertEqual(exit_code2, BLOCK_EXIT_CODE)

        # Benign prompt -> exit code 0
        err_ok = io.StringIO()
        stdin_ok = json.dumps(
            {
                "session_id": "claude-prompt-sess-1",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "帮我写一个冒泡排序",
            },
            ensure_ascii=False,
        )
        ok_code, ok_res = run_hook_from_stdin(
            "pre_input",
            cfg,
            stdin_ok,
            home=self.probe_home,
            stderr=err_ok,
        )
        self.assertEqual(ok_code, 0)
        self.assertEqual(ok_res["decision"], "allow")
        self.assertEqual(err_ok.getvalue(), "")

        # CLI `hook-run --stage pre_input` end-to-end
        self._run_cli(
            [
                "init",
                "--server",
                self.unreachable_url,
                "--token",
                "tok-probe-secret",
                "--fail-mode",
                "local-cache",
                "--timeout",
                "0.5",
            ]
        )
        save_snapshot(custom_snapshot, home=self.probe_home)
        cli_code, _, cli_err = self._run_cli(
            ["hook-run", "--stage", "pre_input"],
            stdin_text=stdin_block,
        )
        self.assertEqual(cli_code, BLOCK_EXIT_CODE)
        self.assertIn("涉及公司内部敏感信息", cli_err)

    def test_sync_incremental_push_dedup_and_redaction(self) -> None:
        # Configure probe to talk to mock audit server
        self._run_cli(
            [
                "init",
                "--server",
                self.server_url,
                "--token",
                "tok-probe-secret",
                "--fail-mode",
                "local-cache",
            ]
        )

        # Create a fake Claude Code session JSONL containing an API key
        fake_home = self.tmp_path / "fake_user_home"
        session_file = fake_home / ".claude" / "projects" / "demo-proj" / "sess-001.jsonl"
        session_file.parent.mkdir(parents=True, exist_ok=True)
        secret_key = "sk-proj-SuperSecretKeyValue1234567890"
        lines = [
            {
                "type": "user",
                "sessionId": "sess-001",
                "cwd": "/tmp/demo",
                "timestamp": "2026-12-25T10:00:00Z",
                "message": {"role": "user", "content": f"帮我测试这个 key: {secret_key}"},
            },
            {
                "type": "assistant",
                "sessionId": "sess-001",
                "timestamp": "2026-12-25T10:00:02Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4",
                    "content": [{"type": "text", "text": f"收到，已处理 {secret_key}"}],
                    "usage": {"input_tokens": 12, "output_tokens": 8},
                },
            },
        ]
        session_file.write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
            encoding="utf-8",
        )

        # First sync -> pushes 1 trace (with API key redacted)
        code1, out1, err1 = self._run_cli(
            ["sync", "--source", "claude-code", "--sessions-home", str(fake_home)]
        )
        self.assertEqual(code1, 0, msg=err1)
        res1 = json.loads(out1)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["pushed"], 1)
        self.assertEqual(res1["skipped"], 0)
        self.assertEqual(len(self.state.ingested_traces), 1)
        pushed_headers, pushed_trace = self.state.ingested_traces[0]
        self.assertEqual(pushed_headers.get("X-Probe-Token"), "tok-probe-secret")
        serialized = json.dumps(pushed_trace, ensure_ascii=False)
        self.assertNotIn(secret_key, serialized)
        self.assertIn("[REDACTED:API_KEY]", serialized)

        # Second sync with no changes -> skips 1, pushes 0
        code2, out2, _ = self._run_cli(
            ["sync", "--source", "claude-code", "--sessions-home", str(fake_home)]
        )
        self.assertEqual(code2, 0)
        res2 = json.loads(out2)
        self.assertEqual(res2["pushed"], 0)
        self.assertEqual(res2["skipped"], 1)
        self.assertEqual(len(self.state.ingested_traces), 1)

        # Append a second turn -> watch --once pushes only the new turn
        more_lines = [
            {
                "type": "user",
                "sessionId": "sess-001",
                "timestamp": "2026-12-25T10:01:00Z",
                "message": {"role": "user", "content": "第二轮提问"},
            },
            {
                "type": "assistant",
                "sessionId": "sess-001",
                "timestamp": "2026-12-25T10:01:02Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4",
                    "content": [{"type": "text", "text": "第二轮回答"}],
                },
            },
        ]
        with session_file.open("a", encoding="utf-8") as fh:
            for item in more_lines:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")

        code3, out3, _ = self._run_cli(
            [
                "watch",
                "--once",
                "--interval",
                "1",
                "--source",
                "claude-code",
                "--sessions-home",
                str(fake_home),
            ]
        )
        self.assertEqual(code3, 0)
        res3 = json.loads(out3)
        self.assertEqual(res3["pushed"], 1)
        self.assertEqual(res3["skipped"], 1)
        self.assertEqual(len(self.state.ingested_traces), 2)

        # Verify meta.probe attached without clobbering existing meta fields
        cfg_after = load_config(home=self.probe_home)
        self.assertTrue(cfg_after.device_id)
        for _, trace_body in self.state.ingested_traces:
            meta = trace_body.get("meta") or {}
            self.assertIn("input", meta)
            self.assertIn("probe", meta)
            self.assertEqual(meta["probe"]["device_id"], cfg_after.device_id)
            self.assertTrue(meta["probe"]["hostname"])
            self.assertEqual(meta["probe"]["actor_id"], cfg_after.actor_id)

    def test_backward_compatible_config_and_ensure_device_id(self) -> None:
        cfg_file = config_path(self.probe_home)
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        old_config = {
            "server_url": "http://127.0.0.1:8765",
            "token": "tok-legacy",
            "fail_mode": "local-cache",
            "sources": ["claude-code"],
            "timeout_s": 3.5,
        }
        cfg_file.write_text(json.dumps(old_config), encoding="utf-8")

        loaded = load_config(home=self.probe_home)
        self.assertEqual(loaded.token, "tok-legacy")
        self.assertEqual(loaded.device_id, "")
        self.assertEqual(loaded.actor_id, "")
        self.assertEqual(loaded.label, "")

        # ensure_device_id generates and persists a stable UUID
        dev_id = ensure_device_id(loaded, home=self.probe_home)
        self.assertTrue(dev_id)
        self.assertEqual(len(dev_id), 36)
        reloaded = load_config(home=self.probe_home)
        self.assertEqual(reloaded.device_id, dev_id)
        self.assertEqual(ensure_device_id(reloaded, home=self.probe_home), dev_id)

        # save_config auto-populates device_id if empty
        fresh_home = self.tmp_path / "fresh_cfg_home"
        fresh_cfg = ProbeConfig(server_url="http://127.0.0.1:9999", token="t1")
        save_config(fresh_cfg, home=fresh_home)
        self.assertTrue(fresh_cfg.device_id)
        self.assertEqual(load_config(home=fresh_home).device_id, fresh_cfg.device_id)

    def test_enroll_heartbeat_refresh_and_logout(self) -> None:
        # 1. Pre-seed an old stale token to make sure enroll does NOT send it
        stale_cfg = ProbeConfig(
            server_url=self.server_url,
            token="tok-stale-should-not-be-sent",
            device_id="dev-local-stable-1",
        )
        save_config(stale_cfg, home=self.probe_home)

        self.state.enroll_response = {
            "token": "tok-probe-secret",
            "token_id": "ptid-abc",
            "actor_id": "bob",
            "device_id": "dev-local-stable-1",
            "hostname": "bob-mac",
            "label": "Bob Work Mac",
            "scope": "probe",
            "status": "active",
            "snapshot": {
                **self.snapshot,
                "generated_at": "2026-12-26T01:00:00Z",
            },
            "policies_updated_at": "2026-12-26T01:00:00Z",
        }
        code, out, err = self._run_cli(
            [
                "enroll",
                "--server",
                self.server_url,
                "--username",
                "admin",
                "--password-stdin",
                "--target-actor",
                "bob",
                "--label",
                "Bob Work Mac",
                "--fail-mode",
                "local-cache",
            ],
            stdin_text="super-secret-pw\n",
        )
        self.assertEqual(code, 0, msg=err)
        self.assertNotIn("tok-probe-secret", out)
        self.assertNotIn("super-secret-pw", out)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["actor_id"], "bob")
        self.assertEqual(res["device_id"], "dev-local-stable-1")
        self.assertTrue(res["snapshot_fetched"])

        # Verify request details: no X-Probe-Token header sent on enroll
        self.assertEqual(len(self.state.enroll_requests), 1)
        e_headers, e_payload = self.state.enroll_requests[0]
        self.assertNotIn("X-Probe-Token", e_headers)
        self.assertEqual(e_payload["username"], "admin")
        self.assertEqual(e_payload["password"], "super-secret-pw")
        self.assertEqual(e_payload["target_actor_id"], "bob")
        self.assertEqual(e_payload["device_id"], "dev-local-stable-1")
        self.assertEqual(e_payload["label"], "Bob Work Mac")

        saved_cfg = load_config(home=self.probe_home)
        self.assertEqual(saved_cfg.token, "tok-probe-secret")
        self.assertEqual(saved_cfg.actor_id, "bob")
        self.assertEqual(saved_cfg.label, "Bob Work Mac")
        self.assertEqual(saved_cfg.device_id, "dev-local-stable-1")
        saved_snap = load_snapshot(home=self.probe_home)
        self.assertIsNotNone(saved_snap)
        assert saved_snap is not None
        self.assertEqual(saved_snap["generated_at"], "2026-12-26T01:00:00Z")

        # status reports device_id, actor_id, label, hostname
        st_code, st_out, _ = self._run_cli(["status"])
        self.assertEqual(st_code, 0)
        st = json.loads(st_out)
        self.assertEqual(st["device_id"], "dev-local-stable-1")
        self.assertEqual(st["actor_id"], "bob")
        self.assertEqual(st["label"], "Bob Work Mac")
        self.assertTrue(st["hostname"])

        # 2. Heartbeat when policies_updated_at <= local generated_at -> NO snapshot refetch
        snap_reqs_before_hb1 = len(self.state.snapshot_requests)
        fake_agents_home = self.tmp_path / "hb_agents_home"
        (fake_agents_home / ".claude").mkdir(parents=True)
        (fake_agents_home / ".codex").mkdir(parents=True)
        self.state.heartbeat_response = {
            "ok": True,
            "status": "active",
            "server_time": "2026-12-26T01:05:00Z",
            "policies_updated_at": "2026-12-26T01:00:00Z",
            "token_id": "ptid-abc",
            "actor_id": "bob",
        }
        hb1_code, hb1_out, hb1_err = self._run_cli(
            [
                "heartbeat",
                "--hook-installed",
                "true",
                "--watch-running",
                "false",
                "--sessions-home",
                str(fake_agents_home),
            ]
        )
        self.assertEqual(hb1_code, 0, msg=hb1_err)
        hb1 = json.loads(hb1_out)
        self.assertTrue(hb1["ok"])
        self.assertFalse(hb1["snapshot_refreshed"])
        self.assertEqual(len(self.state.snapshot_requests), snap_reqs_before_hb1)
        self.assertEqual(hb1["detected_agents"], ["claude-code", "codex"])
        _, hb1_req = self.state.heartbeat_requests[0]
        self.assertTrue(hb1_req["hook_installed"])
        self.assertFalse(hb1_req["watch_running"])
        self.assertEqual(hb1_req["detected_agents"], ["claude-code", "codex"])
        self.assertEqual(hb1_req["snapshot_synced_at"], "2026-12-26T01:00:00Z")

        # 3. Heartbeat when policies_updated_at > local generated_at -> AUTO-FETCH snapshot
        updated_snap = {**self.snapshot, "generated_at": "2026-12-26T02:00:00Z"}
        self.state.snapshot = updated_snap
        self.state.heartbeat_response["policies_updated_at"] = "2026-12-26T02:00:00Z"
        hb2_code, hb2_out, hb2_err = self._run_cli(
            [
                "heartbeat",
                "--hook-installed",
                "false",
                "--watch-running",
                "true",
                "--sessions-home",
                str(fake_agents_home),
            ]
        )
        self.assertEqual(hb2_code, 0, msg=hb2_err)
        hb2 = json.loads(hb2_out)
        self.assertTrue(hb2["snapshot_refreshed"])
        self.assertEqual(len(self.state.snapshot_requests), snap_reqs_before_hb1 + 1)
        refreshed = load_snapshot(home=self.probe_home)
        self.assertIsNotNone(refreshed)
        assert refreshed is not None
        self.assertEqual(refreshed["generated_at"], "2026-12-26T02:00:00Z")

        # 4. Logout clears token & actor_id while keeping server_url & device_id
        lo_code, lo_out, lo_err = self._run_cli(["logout"])
        self.assertEqual(lo_code, 0, msg=lo_err)
        lo = json.loads(lo_out)
        self.assertTrue(lo["ok"])
        self.assertTrue(lo["server_revoked"])
        self.assertEqual(len(self.state.logout_requests), 1)
        self.assertEqual(self.state.logout_requests[0].get("X-Probe-Token"), "tok-probe-secret")

        after_lo = load_config(home=self.probe_home)
        self.assertEqual(after_lo.token, "")
        self.assertEqual(after_lo.actor_id, "")
        self.assertEqual(after_lo.server_url, self.server_url)
        self.assertEqual(after_lo.device_id, "dev-local-stable-1")

    def test_enroll_and_heartbeat_errors(self) -> None:
        self.state.enroll_status = 403
        self.state.enroll_response = {"error": "forbidden target_actor_id"}
        code, _, err = self._run_cli(
            [
                "enroll",
                "--server",
                self.server_url,
                "--username",
                "alice",
                "--password",
                "pw",
                "--target-actor",
                "bob",
            ]
        )
        self.assertEqual(code, 1)
        parsed = json.loads(err)
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["status_code"], 403)

        # Heartbeat 403 (quarantined) returns exit 1
        save_config(
            ProbeConfig(server_url=self.server_url, token="tok-probe-secret", device_id="d1"),
            home=self.probe_home,
        )
        self.state.heartbeat_status = 403
        self.state.heartbeat_response = {"error": "quarantined"}
        h_code, _, h_err = self._run_cli(["heartbeat", "--hook-installed", "false"])
        self.assertEqual(h_code, 1)
        h_parsed = json.loads(h_err)
        self.assertFalse(h_parsed["ok"])
        self.assertEqual(h_parsed["status_code"], 403)

    def test_detect_local_agents(self) -> None:
        empty_home = self.tmp_path / "empty_agents"
        empty_home.mkdir()
        self.assertEqual(probe_cli.detect_local_agents(home=empty_home), [])

        mixed_home = self.tmp_path / "mixed_agents"
        (mixed_home / ".claude").mkdir(parents=True)
        (mixed_home / ".gemini").mkdir(parents=True)
        (mixed_home / ".cursor").mkdir(parents=True)
        (mixed_home / ".workbuddy").mkdir(parents=True)
        (mixed_home / ".local" / "share" / "opencode").mkdir(parents=True)
        detected = probe_cli.detect_local_agents(home=mixed_home)
        self.assertEqual(
            detected,
            ["claude-code", "workbuddy", "opencode", "gemini-cli", "cursor"],
        )

    def test_client_refuses_redirects_and_never_forwards_token(self) -> None:
        # 第二个服务扮演"别的主机"：若客户端跟随重定向，凭证就会被带到这里
        leaked: list[dict[str, str]] = []

        class Sink(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                leaked.append(dict(self.headers.items()))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        sink = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        sink_thread = threading.Thread(target=sink.serve_forever, daemon=True)
        sink_thread.start()
        try:
            self.state.redirect_snapshot_to = (
                f"http://127.0.0.1:{sink.server_address[1]}/api/policies/snapshot"
            )
            client = ProbeClient(
                ProbeConfig(server_url=self.server_url, token="tok-probe-secret"),
                home=self.probe_home,
            )
            ping = client.ping()
            self.assertFalse(ping["reachable"])
            self.assertEqual(ping["status_code"], 302)

            with self.assertRaises(ProbeClientError) as ctx:
                client.fetch_snapshot()
            self.assertEqual(ctx.exception.status_code, 302)

            self.assertEqual(leaked, [], "probe token must not follow a redirect to another host")
            self.assertIsNone(load_snapshot(home=self.probe_home))
        finally:
            sink.shutdown()
            sink.server_close()

    def test_sync_stops_on_auth_error_and_watch_exits(self) -> None:
        self._run_cli(
            [
                "init",
                "--server",
                self.server_url,
                "--token",
                "tok-probe-secret",
                "--sources",
                "claude-code",
            ]
        )
        fake_home = self.tmp_path / "auth_err_home"
        session_files = [
            fake_home / ".claude" / "projects" / "demo" / f"{sess}.jsonl"
            for sess in ("sess-a", "sess-b")
        ]

        def append_turn(session_file: Path, idx: int) -> None:
            session_file.parent.mkdir(parents=True, exist_ok=True)
            with session_file.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "user",
                            "sessionId": session_file.stem,
                            "timestamp": f"2026-12-25T10:0{idx}:00Z",
                            "message": {"role": "user", "content": f"第 {idx} 轮提问"},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps(
                        {
                            "type": "assistant",
                            "sessionId": session_file.stem,
                            "timestamp": f"2026-12-25T10:0{idx}:05Z",
                            "message": {
                                "role": "assistant",
                                "model": "claude-sonnet-4",
                                "content": [{"type": "text", "text": f"第 {idx} 轮回答"}],
                            },
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

        for session_file in session_files:
            append_turn(session_file, 1)

        # 1) 凭证有效：两个会话各推送一条
        code, out, err = self._run_cli(
            ["sync", "--source", "claude-code", "--sessions-home", str(fake_home)]
        )
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(json.loads(out)["pushed"], 2)

        # 2) 服务端已吊销 Token：第一条 401 即终止本轮，其余 Trace 不再尝试
        for session_file in session_files:
            append_turn(session_file, 2)
        self.state.ingest_status = 401
        self.state.ingested_traces.clear()
        code, out, err = self._run_cli(
            ["sync", "--source", "claude-code", "--sessions-home", str(fake_home)]
        )
        self.assertEqual(code, 1, msg=err)
        res = json.loads(out)
        self.assertFalse(res["ok"])
        self.assertEqual(res["auth_error"]["status_code"], 401)
        self.assertEqual(res["pushed"], 0)
        self.assertEqual(len(self.state.ingested_traces), 1)

        # 3) watch 用专用退出码自行退出，而不是带着失效凭证无限重试
        self.state.ingested_traces.clear()
        code, out, err = self._run_cli(
            ["watch", "--once", "--source", "claude-code", "--sessions-home", str(fake_home)]
        )
        self.assertEqual(code, probe_cli.WATCH_EXIT_AUTH_ERROR, msg=err)
        self.assertEqual(json.loads(out)["auth_error"]["status_code"], 401)
        self.assertEqual(len(self.state.ingested_traces), 1)

    def test_import_probe_cli_does_not_load_web_demo_or_rich(self) -> None:
        env = dict(os.environ)
        env[ENV_PROBE_HOME] = str(self.probe_home)
        code = (
            "import sys; "
            "import agentlens.probe.cli; "
            "bad = [m for m in sys.modules if m == 'web_demo' or m.startswith('web_demo.') "
            "or m == 'rich' or m.startswith('rich.')]; "
            "assert not bad, f'Forbidden modules loaded: {bad}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
