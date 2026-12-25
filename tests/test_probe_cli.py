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
from agentlens.probe.client import ProbeClient
from agentlens.probe.config import (
    ENV_PROBE_HOME,
    ProbeConfig,
    load_config,
    load_snapshot,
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
                if not self._check_token():
                    return
                state.snapshot_requests.append(dict(self.headers.items()))
                self._send_json(200, state.snapshot)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_token():
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw) if raw.strip() else {}
            headers = dict(self.headers.items())
            if self.path == "/api/guard/check":
                state.guard_requests.append((headers, payload))
                self._send_json(200, state.next_guard_response)
                return
            if self.path == "/api/ingest/trace":
                state.ingested_traces.append((headers, payload))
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
