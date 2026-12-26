"""Tests for probe identity, heartbeat payload/client, server config push and daemon loop."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agentlens.probe import cli as probe_cli
from agentlens.probe.client import ProbeClient, ProbeClientError
from agentlens.probe.config import (
    ProbeConfig,
    load_config,
    save_config,
    save_snapshot,
)
from agentlens.probe.custom import CustomAgentConfig
from agentlens.probe.heartbeat import (
    apply_heartbeat_response,
    build_heartbeat_payload,
    send_heartbeat_once,
)
from agentlens.probe.identity import (
    host_fingerprint,
    identity_path,
    load_or_create_identity,
    probe_version,
    read_identity,
)


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def _claude_records(session_id: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "user",
            "sessionId": session_id,
            "cwd": "/tmp/demo",
            "timestamp": "2026-12-25T10:00:00Z",
            "message": {"role": "user", "content": "测试提问"},
        },
        {
            "type": "assistant",
            "sessionId": session_id,
            "timestamp": "2026-12-25T10:00:02Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4",
                "content": [{"type": "text", "text": "测试回答"}],
            },
        },
    ]


class _HeartbeatState:
    def __init__(self, expected_token: str = "tok-hb") -> None:
        self.expected_token = expected_token
        self.response: dict[str, Any] = {
            "ok": True,
            "server_time": "2026-12-26T12:00:01Z",
            "next_heartbeat_s": 60,
            "policy_snapshot_version": "sha256:abc",
            "config_epoch": 0,
            "config": None,
            "pending_jobs": 0,
        }
        self.heartbeats: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.traces: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.paths_seen: list[str] = []


def _start_fake_server(state: _HeartbeatState) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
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

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                parsed = {}
            return parsed if isinstance(parsed, dict) else {}

        def _check_token(self) -> bool:
            token = self.headers.get("X-Probe-Token", "")
            if state.expected_token and token != state.expected_token:
                self._send_json(401, {"ok": False, "error": "invalid probe token"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            state.paths_seen.append(f"GET {self.path}")
            if self.path == "/api/policies/snapshot":
                if not self._check_token():
                    return
                self._send_json(200, {"schema_version": "1", "generated_at": "2026-12-26T00:00:00Z", "policies": []})
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            state.paths_seen.append(f"POST {self.path}")
            if not self._check_token():
                return
            payload = self._read_json()
            headers = dict(self.headers.items())
            if self.path == "/api/probe/heartbeat":
                state.heartbeats.append((headers, payload))
                self._send_json(200, state.response)
                return
            if self.path == "/api/ingest/trace":
                state.traces.append((headers, payload))
                self._send_json(200, {"ok": True, "case_id": payload.get("case_id", ""), "added": 1})
                return
            self._send_json(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


class HeartbeatUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.probe_home = self.tmp / "probe_home"
        self.scan_home = self.tmp / "user_home"
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.scan_home.mkdir(parents=True, exist_ok=True)
        _write_jsonl(
            self.scan_home / ".claude" / "projects" / "p" / "b1.jsonl",
            _claude_records("b1"),
        )
        self.portable_root = self.tmp / "portable"
        _write_jsonl(
            self.portable_root / "p" / "c1.jsonl",
            _claude_records("c1"),
        )
        self.custom_agent = CustomAgentConfig(
            id="claude-portable",
            name="便携版",
            preset="claude-code",
            paths=[str(self.portable_root)],
        )
        self.state = _HeartbeatState()
        self.server, self.thread, self.server_url = _start_fake_server(self.state)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            code = probe_cli.main(["--home", str(self.probe_home), *argv])
        return code, out_buf.getvalue(), err_buf.getvalue()

    def _save_cfg(self, **overrides: Any) -> ProbeConfig:
        data: dict[str, Any] = {
            "server_url": self.server_url,
            "token": "tok-hb",
            "fail_mode": "local-cache",
            "sources": [],
            "timeout_s": 2.0,
        }
        data.update(overrides)
        cfg = ProbeConfig(**data)
        save_config(cfg, home=self.probe_home)
        return cfg

    # ---------------------------------------------------------------- identity

    def test_identity_persisted_and_reused(self) -> None:
        self.assertIsNone(read_identity(home=self.probe_home))
        self.assertFalse(identity_path(self.probe_home).exists())

        first = load_or_create_identity(home=self.probe_home)
        self.assertTrue(first["probe_id"])
        self.assertTrue(first["created_at"].endswith("Z"))
        self.assertTrue(identity_path(self.probe_home).is_file())

        second = load_or_create_identity(home=self.probe_home)
        self.assertEqual(first["probe_id"], second["probe_id"])
        on_disk = json.loads(identity_path(self.probe_home).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["probe_id"], first["probe_id"])
        self.assertEqual(read_identity(home=self.probe_home)["probe_id"], first["probe_id"])
        if os.name != "nt":
            mode = stat.S_IMODE(identity_path(self.probe_home).stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_probe_version_and_host_fingerprint(self) -> None:
        version = probe_version()
        self.assertIsInstance(version, str)
        self.assertTrue(version)
        fp = host_fingerprint()
        self.assertEqual(set(fp.keys()), {"hostname", "os", "arch", "os_version"})
        self.assertIn(fp["os"], {"macos", "linux", "windows"})
        self.assertIsInstance(fp["arch"], str)
        self.assertIsInstance(fp["hostname"], str)

    # ---------------------------------------------------------------- payload

    def test_build_heartbeat_payload_fields(self) -> None:
        cfg = ProbeConfig(
            server_url="http://127.0.0.1:9",
            token="tok",
            fail_mode="fail-open",
            sources=[],
            custom_agents=[self.custom_agent],
            execution={"enabled": True, "adapters": ["claude-code-cli"], "max_concurrent": 2},
            config_epoch=3,
        )
        payload = build_heartbeat_payload(
            cfg,
            probe_id="pid-123",
            home=self.probe_home,
            root=self.workspace,
            sessions_home=self.scan_home,
        )
        self.assertEqual(
            set(payload.keys()),
            {
                "probe_id",
                "probe_version",
                "host",
                "capabilities",
                "adapters",
                "config_epoch",
                "policy_snapshot_version",
                "checked_at",
                "agents",
            },
        )
        self.assertEqual(payload["probe_id"], "pid-123")
        self.assertTrue(payload["probe_version"])
        self.assertEqual(set(payload["host"].keys()), {"hostname", "os", "arch", "os_version"})
        self.assertEqual(payload["capabilities"], ["guard", "sync", "eval", "redteam"])
        self.assertEqual(payload["adapters"], ["claude-code-cli"])
        self.assertEqual(payload["config_epoch"], 3)
        self.assertEqual(payload["policy_snapshot_version"], "")
        self.assertTrue(payload["checked_at"].endswith("Z"))

        agents = {a["agent_id"]: a for a in payload["agents"]}
        self.assertEqual(len(agents), 8)
        self.assertEqual(
            set(agents.keys()),
            {
                "claude-code",
                "codex",
                "workbuddy",
                "opencode",
                "dsh",
                "gemini-cli",
                "cursor",
                "claude-portable",
            },
        )
        custom = agents["claude-portable"]
        self.assertEqual(custom["kind"], "custom")
        self.assertEqual(custom["preset"], "claude-code")
        self.assertEqual(custom["name"], "便携版")
        self.assertTrue(custom["detected"])
        self.assertEqual(custom["sessions_found"], 1)
        self.assertEqual(custom["paths"], [str(self.portable_root)])
        self.assertTrue(custom["supports_hook"])
        self.assertFalse(custom["hook_enabled"])
        self.assertFalse(custom["executable"])
        self.assertEqual(custom["errors"], [])

        builtin = agents["claude-code"]
        self.assertEqual(builtin["kind"], "builtin")
        self.assertEqual(builtin["preset"], "claude-code")
        self.assertTrue(builtin["detected"])
        self.assertEqual(builtin["sessions_found"], 1)
        self.assertTrue(builtin["supports_hook"])
        self.assertFalse(builtin["executable"])
        self.assertEqual(builtin["errors"], [])
        self.assertTrue(builtin["paths"])

        for sid in ("codex", "workbuddy", "opencode", "dsh", "gemini-cli", "cursor"):
            self.assertEqual(agents[sid]["kind"], "builtin")
            self.assertFalse(agents[sid]["detected"])

        # execution 关闭时不得声明 eval/redteam
        cfg_off = ProbeConfig(
            sources=[],
            custom_agents=[self.custom_agent],
            execution={"enabled": False, "adapters": ["claude-code-cli"], "max_concurrent": 1},
        )
        payload_off = build_heartbeat_payload(
            cfg_off,
            probe_id="pid-123",
            home=self.probe_home,
            sessions_home=self.scan_home,
        )
        self.assertEqual(payload_off["capabilities"], ["guard", "sync"])
        self.assertEqual(payload_off["adapters"], [])

        # 本地有策略快照时回传快照版本标识
        save_snapshot(
            {"schema_version": "1", "generated_at": "2026-12-26T00:00:00Z", "policies": []},
            home=self.probe_home,
        )
        payload_snap = build_heartbeat_payload(
            cfg_off,
            probe_id="pid-123",
            home=self.probe_home,
            sessions_home=self.scan_home,
        )
        self.assertEqual(payload_snap["policy_snapshot_version"], "2026-12-26T00:00:00Z")

    # ---------------------------------------------------------------- client

    def test_probe_client_heartbeat_uses_token_and_endpoint(self) -> None:
        cfg = ProbeConfig(server_url=self.server_url, token="tok-hb", timeout_s=2.0)
        client = ProbeClient(cfg, home=self.probe_home)
        res = client.heartbeat({"probe_id": "direct", "agents": []})
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.state.heartbeats), 1)
        headers, payload = self.state.heartbeats[0]
        self.assertEqual(headers.get("X-Probe-Token"), "tok-hb")
        self.assertEqual(payload, {"probe_id": "direct", "agents": []})
        self.assertIn("POST /api/probe/heartbeat", self.state.paths_seen)

        bad = ProbeClient(
            ProbeConfig(server_url=self.server_url, token="wrong-token", timeout_s=2.0),
            home=self.probe_home,
        )
        with self.assertRaises(ProbeClientError) as ctx:
            bad.heartbeat({"probe_id": "direct"})
        self.assertEqual(ctx.exception.status_code, 401)

    # ---------------------------------------------------------------- config push

    def test_managed_response_updates_config_and_preserves_local_fields(self) -> None:
        cfg = self._save_cfg(config_epoch=1)
        self.state.response = {
            "ok": True,
            "config_epoch": 7,
            "config": {
                "managed": True,
                "sources": ["claude-code", "claude-portable", "my-generic"],
                "custom_agents": [
                    {
                        "id": "claude-portable",
                        "name": "便携版（服务端下发）",
                        "preset": "claude-code",
                        "paths": [str(self.portable_root)],
                        "enabled": True,
                    },
                    {
                        "id": "my-generic",
                        "name": "通用",
                        "preset": "generic-jsonl",
                        "paths": [str(self.tmp / "generic")],
                    },
                ],
                "execution": {"enabled": True, "adapters": ["claude-code-cli"], "max_concurrent": 2},
                "heartbeat_interval_s": 30,
            },
            "pending_jobs": 1,
        }
        res = send_heartbeat_once(cfg, home=self.probe_home, sessions_home=self.scan_home)
        self.assertTrue(res["ok"])
        self.assertTrue(res["config_updated"])
        self.assertEqual(res["config_epoch"], 7)

        loaded = load_config(home=self.probe_home)
        self.assertTrue(loaded.managed)
        self.assertEqual(loaded.config_epoch, 7)
        self.assertEqual(loaded.sources, ["claude-code", "claude-portable", "my-generic"])
        self.assertEqual([a.id for a in loaded.custom_agents], ["claude-portable", "my-generic"])
        self.assertEqual(loaded.custom_agents[0].name, "便携版（服务端下发）")
        self.assertEqual(
            loaded.execution, {"enabled": True, "adapters": ["claude-code-cli"], "max_concurrent": 2}
        )
        self.assertEqual(loaded.heartbeat_interval_s, 30.0)
        # 本地连接/降级字段保留
        self.assertEqual(loaded.server_url, self.server_url)
        self.assertEqual(loaded.token, "tok-hb")
        self.assertEqual(loaded.fail_mode, "local-cache")
        self.assertEqual(loaded.timeout_s, 2.0)

    def test_managed_response_with_invalid_config_is_ignored(self) -> None:
        cfg = ProbeConfig(
            server_url=self.server_url,
            token="tok-hb",
            fail_mode="local-cache",
            sources=["claude-code"],
        )
        response = {
            "ok": True,
            "config_epoch": 9,
            "config": {"managed": True, "sources": ["ghost-source"]},
        }
        returned = apply_heartbeat_response(cfg, response, home=self.probe_home)
        self.assertIs(returned, cfg)
        self.assertEqual(cfg.config_epoch, 0)
        self.assertEqual(cfg.sources, ["claude-code"])
        self.assertFalse((self.probe_home / "config.json").exists())

    def test_unmanaged_response_only_syncs_epoch(self) -> None:
        cfg = self._save_cfg(sources=["claude-code"], config_epoch=2)
        self.state.response = {
            "ok": True,
            "config_epoch": 5,
            "config": {"managed": False, "sources": ["codex"]},
        }
        res = send_heartbeat_once(cfg, home=self.probe_home, sessions_home=self.scan_home)
        self.assertTrue(res["ok"])
        self.assertTrue(res["config_updated"])
        loaded = load_config(home=self.probe_home)
        self.assertEqual(loaded.config_epoch, 5)
        self.assertEqual(loaded.sources, ["claude-code"])
        self.assertFalse(loaded.managed)
        self.assertFalse(loaded.execution["enabled"])

    def test_heartbeat_response_without_config_keeps_config_untouched(self) -> None:
        cfg = self._save_cfg(config_epoch=4)
        self.state.response = {"ok": True, "config_epoch": 4, "config": None}
        res = send_heartbeat_once(cfg, home=self.probe_home, sessions_home=self.scan_home)
        self.assertTrue(res["ok"])
        self.assertFalse(res["config_updated"])
        loaded = load_config(home=self.probe_home)
        self.assertEqual(loaded.to_dict(), cfg.to_dict())

    # ---------------------------------------------------------------- daemon CLI

    def test_daemon_once_heartbeat_success_with_empty_sources(self) -> None:
        self._save_cfg(sources=[], custom_agents=[self.custom_agent])
        code, out, err = self._run_cli(
            ["daemon", "--once", "--sessions-home", str(self.scan_home)]
        )
        self.assertEqual(code, 0, msg=f"stdout={out}\nstderr={err}")
        summary = json.loads(out)
        self.assertTrue(summary["ok"])
        self.assertTrue(summary["heartbeat"]["ok"])
        self.assertIsNone(summary["sync"])
        self.assertEqual(len(self.state.heartbeats), 1)
        headers, payload = self.state.heartbeats[0]
        self.assertEqual(headers.get("X-Probe-Token"), "tok-hb")
        identity = read_identity(home=self.probe_home)
        self.assertIsNotNone(identity)
        assert identity is not None
        self.assertEqual(payload["probe_id"], identity["probe_id"])
        self.assertEqual(summary["heartbeat"]["probe_id"], identity["probe_id"])
        agent_ids = {a["agent_id"] for a in payload["agents"]}
        self.assertIn("claude-portable", agent_ids)
        self.assertIn("claude-code", agent_ids)
        self.assertEqual(self.state.traces, [])

    def test_daemon_once_applies_managed_config_from_server(self) -> None:
        self._save_cfg(sources=[])
        self.state.response = {
            "ok": True,
            "config_epoch": 7,
            "config": {
                "managed": True,
                "sources": ["claude-code", "claude-portable"],
                "custom_agents": [
                    {
                        "id": "claude-portable",
                        "name": "便携版",
                        "preset": "claude-code",
                        "paths": [str(self.portable_root)],
                    }
                ],
                "execution": {"enabled": True, "adapters": ["claude-code-cli"], "max_concurrent": 2},
                "heartbeat_interval_s": 30,
            },
        }
        code, out, err = self._run_cli(
            ["daemon", "--once", "--no-sync", "--sessions-home", str(self.scan_home)]
        )
        self.assertEqual(code, 0, msg=f"stdout={out}\nstderr={err}")
        summary = json.loads(out)
        self.assertTrue(summary["heartbeat"]["config_updated"])
        loaded = load_config(home=self.probe_home)
        self.assertTrue(loaded.managed)
        self.assertEqual(loaded.config_epoch, 7)
        self.assertEqual(loaded.sources, ["claude-code", "claude-portable"])
        self.assertEqual([a.id for a in loaded.custom_agents], ["claude-portable"])
        self.assertTrue(loaded.execution["enabled"])
        self.assertEqual(loaded.heartbeat_interval_s, 30.0)
        self.assertEqual(loaded.token, "tok-hb")
        self.assertEqual(self.state.traces, [])

    def test_daemon_once_syncs_sessions_when_configured(self) -> None:
        self._save_cfg(
            sources=["claude-portable"],
            custom_agents=[self.custom_agent],
        )
        code, out, err = self._run_cli(
            ["daemon", "--once", "--sessions-home", str(self.scan_home)]
        )
        self.assertEqual(code, 0, msg=f"stdout={out}\nstderr={err}")
        summary = json.loads(out)
        self.assertTrue(summary["ok"])
        self.assertTrue(summary["heartbeat"]["ok"])
        self.assertTrue(summary["sync"]["ok"])
        self.assertEqual(summary["sync"]["pushed"], 1)
        self.assertEqual(len(self.state.traces), 1)
        trace = self.state.traces[0][1]
        self.assertEqual(trace["adapter"], "claude-portable")

    def test_daemon_once_unreachable_exits_1_without_traceback(self) -> None:
        save_config(
            ProbeConfig(
                server_url="http://127.0.0.1:1",
                token="tok",
                fail_mode="fail-open",
                sources=[],
                timeout_s=0.5,
            ),
            home=self.probe_home,
        )
        code, out, err = self._run_cli(
            ["daemon", "--once", "--no-sync", "--sessions-home", str(self.scan_home)]
        )
        self.assertEqual(code, 1, msg=f"stdout={out}\nstderr={err}")
        summary = json.loads(out)
        self.assertFalse(summary["ok"])
        self.assertFalse(summary["heartbeat"]["ok"])
        self.assertTrue(summary["heartbeat"]["error"])
        self.assertIsNone(summary["sync"])
        self.assertNotIn("Traceback", out + err)

    def test_daemon_once_401_exits_1_with_status_code(self) -> None:
        self._save_cfg(token="wrong-token")
        code, out, err = self._run_cli(
            ["daemon", "--once", "--no-sync", "--sessions-home", str(self.scan_home)]
        )
        self.assertEqual(code, 1, msg=f"stdout={out}\nstderr={err}")
        summary = json.loads(out)
        self.assertFalse(summary["heartbeat"]["ok"])
        self.assertEqual(summary["heartbeat"]["status_code"], 401)
        self.assertNotIn("Traceback", out + err)

    def test_daemon_loop_runs_rounds_and_stops_on_keyboard_interrupt(self) -> None:
        self._save_cfg(sources=[])
        orig_sleep = probe_cli.time.sleep

        calls: list[float] = []

        def _fake_sleep(seconds: float) -> None:
            calls.append(seconds)
            if len(calls) == 1:
                return
            raise KeyboardInterrupt

        probe_cli.time.sleep = _fake_sleep  # type: ignore[assignment]
        try:
            code, out, err = self._run_cli(
                ["daemon", "--interval", "1", "--sessions-home", str(self.scan_home)]
            )
        finally:
            probe_cli.time.sleep = orig_sleep  # type: ignore[assignment]
        self.assertEqual(code, 0, msg=f"stdout={out}\nstderr={err}")
        self.assertNotIn("Traceback", out + err)
        self.assertEqual(calls, [1.0, 1.0])
        self.assertEqual(len(self.state.heartbeats), 2)


class HeartbeatImportHygieneTest(unittest.TestCase):
    def test_probe_modules_do_not_import_web_demo_or_rich(self) -> None:
        code = (
            "import sys; "
            "import agentlens.probe.cli, agentlens.probe.heartbeat, agentlens.probe.custom, "
            "agentlens.probe.identity, agentlens.probe.config; "
            "bad = [m for m in sys.modules if m == 'web_demo' or m.startswith('web_demo.') "
            "or m == 'rich' or m.startswith('rich.')]; "
            "assert not bad, f'Forbidden modules loaded: {bad}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
