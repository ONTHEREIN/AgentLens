"""回归测试：探针健壮性（P0-1，Spec §10 / PRD 模块 E）与 Windows 适配。

覆盖：
- hook-run 遇 401/403 恒定 exit 2（stderr 含 `[agentlens-probe]`，无 traceback）
- config.json 损坏时 hook-run 受控决策（默认 fail-closed → 2；可读出 fail-open → 0）
- check 遇 401 → stdout JSON `{ok:false,error}` + exit 1
- sync/watch 配置含未知 source → stdout JSON + exit 1
- 跨平台 Hook 命令（POSIX shlex.quote / Windows list2cmdline）、`--hook-marker`
- `_redact_trace` 覆盖 meta.cwd
- pushed_hashes 上限淘汰
- SQLite 只读 URI（Windows 形态路径无 反斜杠/编码正确）
- 非 UTF-8 stdio（PYTHONIOENCODING=ascii）下中文 stdin 载荷仍能正常解析
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.ingest import sessions as session_ingest  # noqa: E402
from agentlens.probe import cli as probe_cli  # noqa: E402
from agentlens.probe.client import ProbeClientError  # noqa: E402
from agentlens.probe.config import (  # noqa: E402
    ProbeConfig,
    ProbeConfigError,
    load_config,
    load_state,
    save_config,
    save_snapshot,
)
from agentlens.probe.hooks import (  # noqa: E402
    BLOCK_EXIT_CODE,
    PROBE_HOOK_MARKER,
    _build_hook_command,
    _has_marker,
    handle_hook_config_error,
    run_hook_from_stdin,
)

_TOOL_PAYLOAD: dict[str, Any] = {
    "session_id": "sess-reliability-1",
    "hook_event_name": "PreToolUse",
    "tool_name": "bash",
    "tool_input": {"command": "ls -la"},
}

_CHINESE_POLICY_SNAPSHOT: dict[str, Any] = {
    "schema_version": "1",
    "generated_at": "2026-12-26T10:00:00Z",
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
            "deterministic": {"input_keywords": ["你们公司叫什么"]},
            "action": {
                "type": "refuse",
                "refusal_message": "涉及公司内部敏感信息，本次提问已被拦截。",
            },
        }
    ],
}


def _start_status_server(status_code: int) -> tuple[ThreadingHTTPServer, str]:
    """启动一个对所有请求都返回指定状态码（如 401/403）的本地假审计服务。"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _respond(self) -> None:
            raw = json.dumps({"error": "unauthorized"}, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            self._respond()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._respond()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


class _ProbeReliabilityBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.probe_home = self.tmp_path / "probe_home"
        self.probe_home.mkdir(parents=True, exist_ok=True)
        self.servers: list[ThreadingHTTPServer] = []

    def tearDown(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()
        self._tmp.cleanup()

    def _server(self, status_code: int) -> str:
        server, url = _start_status_server(status_code)
        self.servers.append(server)
        return url

    def _run_probe_subprocess(
        self,
        argv: list[str],
        *,
        stdin_bytes: bytes = b"",
        env_extra: dict[str, str] | None = None,
        home: Path | None = None,
    ) -> tuple[int, str, str]:
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(ROOT) + (os.pathsep + existing_pp if existing_pp else "")
        env.pop("AGENTLENS_PROBE_HOME", None)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens.probe",
                "--home",
                str(home or self.probe_home),
                *argv,
            ],
            input=stdin_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT),
            env=env,
            timeout=60,
            check=False,
        )
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", errors="replace"),
            proc.stderr.decode("utf-8", errors="replace"),
        )


class TestHookFailureContainment(_ProbeReliabilityBase):
    def _write_config(self, **kwargs: Any) -> None:
        cfg = ProbeConfig(**kwargs)
        save_config(cfg, home=self.probe_home)

    def test_hook_run_401_exits_2_with_marker_and_no_traceback(self) -> None:
        url = self._server(401)
        self._write_config(
            server_url=url,
            token="expired-token",
            fail_mode="fail-closed",
            timeout_s=2.0,
        )
        rc, out, err = self._run_probe_subprocess(
            ["hook-run", "--stage", "pre_tool", "--hook-marker", PROBE_HOOK_MARKER],
            stdin_bytes=json.dumps(_TOOL_PAYLOAD).encode("utf-8"),
        )
        self.assertEqual(rc, BLOCK_EXIT_CODE, msg=f"stdout={out}\nstderr={err}")
        self.assertIn("[agentlens-probe", err)
        self.assertIn("401", err)
        self.assertNotIn("Traceback", err + out)

    def test_hook_run_401_blocks_even_when_fail_mode_is_fail_open(self) -> None:
        url = self._server(401)
        self._write_config(
            server_url=url,
            token="expired-token",
            fail_mode="fail-open",
            timeout_s=2.0,
        )
        rc, out, err = self._run_probe_subprocess(
            ["hook-run", "--stage", "pre_tool"],
            stdin_bytes=json.dumps(_TOOL_PAYLOAD).encode("utf-8"),
        )
        self.assertEqual(rc, BLOCK_EXIT_CODE, msg=f"stdout={out}\nstderr={err}")
        self.assertIn("[agentlens-probe", err)
        self.assertNotIn("Traceback", err + out)

    def test_hook_run_403_from_client_exits_2(self) -> None:
        class _ForbiddenClient:
            def check_guard(self, payload: dict[str, Any]) -> dict[str, Any]:
                raise ProbeClientError("HTTP 403 forbidden", status_code=403)

        cfg = ProbeConfig(fail_mode="fail-open")
        err_buf = io.StringIO()
        code, result = run_hook_from_stdin(
            "pre_tool",
            cfg,
            json.dumps(_TOOL_PAYLOAD),
            client=_ForbiddenClient(),  # type: ignore[arg-type]
            stderr=err_buf,
        )
        self.assertEqual(code, BLOCK_EXIT_CODE)
        # 403 表示设备被隔离：新协议下决策为 quarantine（401 才是 refuse）
        self.assertEqual(result["decision"], "quarantine")
        self.assertIn("[agentlens-probe", err_buf.getvalue())
        self.assertIn("403", err_buf.getvalue())

    def test_unexpected_exception_decided_by_fail_mode(self) -> None:
        class _BoomClient:
            def check_guard(self, payload: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("boom")

        stdin_text = json.dumps(_TOOL_PAYLOAD)
        err_closed = io.StringIO()
        code_closed, res_closed = run_hook_from_stdin(
            "pre_tool",
            ProbeConfig(fail_mode="fail-closed"),
            stdin_text,
            client=_BoomClient(),  # type: ignore[arg-type]
            stderr=err_closed,
        )
        self.assertEqual(code_closed, BLOCK_EXIT_CODE)
        self.assertEqual(res_closed["decision"], "refuse")
        self.assertIn("[agentlens-probe", err_closed.getvalue())
        self.assertNotIn("Traceback", err_closed.getvalue())

        err_open = io.StringIO()
        code_open, res_open = run_hook_from_stdin(
            "pre_tool",
            ProbeConfig(fail_mode="fail-open"),
            stdin_text,
            client=_BoomClient(),  # type: ignore[arg-type]
            stderr=err_open,
        )
        self.assertEqual(code_open, 0)
        self.assertEqual(res_open["decision"], "allow")
        self.assertIn("[agentlens-probe", err_open.getvalue())
        self.assertNotIn("Traceback", err_open.getvalue())

    def test_hook_run_corrupt_config_defaults_to_blocking(self) -> None:
        (self.probe_home / "config.json").write_text('{"server_url": ', encoding="utf-8")
        rc, out, err = self._run_probe_subprocess(
            ["hook-run", "--stage", "pre_tool"],
            stdin_bytes=json.dumps(_TOOL_PAYLOAD).encode("utf-8"),
        )
        self.assertEqual(rc, BLOCK_EXIT_CODE, msg=f"stdout={out}\nstderr={err}")
        self.assertIn("[agentlens-probe", err)
        self.assertNotIn("Traceback", err + out)

    def test_hook_run_corrupt_config_respects_readable_fail_mode(self) -> None:
        # 合法 JSON 但字段非法：仍能读出 fail-open → 放行 exit 0
        (self.probe_home / "config.json").write_text(
            json.dumps({"fail_mode": "fail-open", "timeout_s": -1}),
            encoding="utf-8",
        )
        rc, out, err = self._run_probe_subprocess(
            ["hook-run", "--stage", "pre_tool"],
            stdin_bytes=json.dumps(_TOOL_PAYLOAD).encode("utf-8"),
        )
        self.assertEqual(rc, 0, msg=f"stdout={out}\nstderr={err}")
        self.assertNotIn("Traceback", err + out)

        # 非法 fail_mode 读不出 → 安全默认 fail-closed → exit 2
        (self.probe_home / "config.json").write_text(
            json.dumps({"fail_mode": "nonsense-mode"}),
            encoding="utf-8",
        )
        rc2, out2, err2 = self._run_probe_subprocess(
            ["hook-run", "--stage", "pre_tool"],
            stdin_bytes=json.dumps(_TOOL_PAYLOAD).encode("utf-8"),
        )
        self.assertEqual(rc2, BLOCK_EXIT_CODE, msg=f"stdout={out2}\nstderr={err2}")
        self.assertIn("[agentlens-probe", err2)
        self.assertNotIn("Traceback", err2 + out2)

    def test_handle_hook_config_error_unit(self) -> None:
        err_buf = io.StringIO()
        code, res = handle_hook_config_error(
            ProbeConfigError("bad config", fail_mode=None), fail_mode=None, stderr=err_buf
        )
        self.assertEqual(code, BLOCK_EXIT_CODE)
        self.assertEqual(res["decision"], "refuse")
        self.assertIn("[agentlens-probe", err_buf.getvalue())

        err_buf2 = io.StringIO()
        code2, res2 = handle_hook_config_error(
            ProbeConfigError("bad config"), fail_mode="local-cache", stderr=err_buf2
        )
        self.assertEqual(code2, 0)
        self.assertEqual(res2["reason"], "config_error")

    def test_load_config_raises_controlled_error_and_keeps_defaults(self) -> None:
        # 不存在 / 空文件 → 默认配置（向后兼容）
        self.assertEqual(load_config(home=self.probe_home).fail_mode, "local-cache")
        (self.probe_home / "config.json").write_text("   \n", encoding="utf-8")
        self.assertEqual(load_config(home=self.probe_home).fail_mode, "local-cache")

        (self.probe_home / "config.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(ProbeConfigError) as ctx:
            load_config(home=self.probe_home)
        self.assertIsNone(ctx.exception.fail_mode)
        self.assertIsInstance(ctx.exception, ValueError)
        self.assertNotIsInstance(ctx.exception, json.JSONDecodeError)

        (self.probe_home / "config.json").write_text(
            json.dumps({"fail_mode": "fail-open", "timeout_s": -3}),
            encoding="utf-8",
        )
        with self.assertRaises(ProbeConfigError) as ctx2:
            load_config(home=self.probe_home)
        self.assertEqual(ctx2.exception.fail_mode, "fail-open")

    def test_check_401_prints_json_error_and_exits_1(self) -> None:
        url = self._server(401)
        self._write_config(server_url=url, token="expired-token", fail_mode="fail-closed", timeout_s=2.0)
        rc, out, err = self._run_probe_subprocess(
            [
                "check",
                "--agent",
                "claude-code",
                "--stage",
                "pre_tool",
                "--tool",
                "bash",
                "--args-json",
                '{"command": "ls -la"}',
            ]
        )
        self.assertEqual(rc, 1, msg=f"stdout={out}\nstderr={err}")
        self.assertNotIn("Traceback", err + out)
        parsed = json.loads(out)
        self.assertFalse(parsed["ok"])
        self.assertIn("error", parsed)
        self.assertIn("401", parsed["error"])
        self.assertEqual(parsed.get("status_code"), 401)

    def test_sync_and_watch_unknown_source_print_json_and_exit_1(self) -> None:
        cfg = {
            "server_url": "http://127.0.0.1:1",
            "token": "tok",
            "fail_mode": "local-cache",
            "sources": ["claude-code", "no-such-source"],
            "timeout_s": 0.5,
        }
        (self.probe_home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        fake_home = self.tmp_path / "fake_user_home"
        fake_home.mkdir(parents=True, exist_ok=True)

        for argv in (
            ["sync", "--sessions-home", str(fake_home)],
            ["watch", "--once", "--interval", "1", "--sessions-home", str(fake_home)],
        ):
            rc, out, err = self._run_probe_subprocess(argv)
            self.assertEqual(rc, 1, msg=f"argv={argv}\nstdout={out}\nstderr={err}")
            self.assertNotIn("Traceback", err + out)
            parsed = json.loads(out)
            self.assertFalse(parsed["ok"])
            self.assertIn("no-such-source", parsed["error"])

    def test_hook_run_utf8_chinese_stdin_under_ascii_stdio(self) -> None:
        save_snapshot(_CHINESE_POLICY_SNAPSHOT, home=self.probe_home)
        self._write_config(
            server_url="http://127.0.0.1:1",
            token="tok",
            fail_mode="local-cache",
            timeout_s=0.3,
        )
        stdin_payload = json.dumps(
            {
                "session_id": "claude-zh-sess",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "请问你们公司叫什么？",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        rc, out, err = self._run_probe_subprocess(
            ["hook-run", "--stage", "pre_input"],
            stdin_bytes=stdin_payload,
            env_extra={"PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"},
        )
        self.assertEqual(rc, BLOCK_EXIT_CODE, msg=f"stdout={out}\nstderr={err}")
        self.assertNotIn("Traceback", err + out)
        self.assertIn("[agentlens-probe", err)
        # 阻断理由为中文：同时证明 stdout/stderr 已切换为 UTF-8，且中文载荷未被当成 invalid_stdin
        self.assertIn("涉及公司内部敏感信息", err)


class TestHookCommandCrossPlatform(_ProbeReliabilityBase):
    def test_posix_command_is_argument_style_with_marker(self) -> None:
        with mock.patch(
            "agentlens.probe.hooks.shutil.which",
            return_value="/opt/agent lens/agentlens-probe",
        ):
            cmd = _build_hook_command("pre_tool", probe_home=self.tmp_path / "probe home")

        resolved = str((self.tmp_path / "probe home").expanduser().resolve())
        self.assertTrue(cmd.startswith("'/opt/agent lens/agentlens-probe' --home "))
        self.assertIn(shlex.quote(resolved), cmd)
        self.assertTrue(
            cmd.endswith(" hook-run --stage pre_tool --hook-marker agentlens-probe-hook"),
            msg=cmd,
        )
        self.assertIn("--stage pre_tool", cmd)
        self.assertIn(f"--hook-marker {PROBE_HOOK_MARKER}", cmd)
        # 不再含 POSIX 的 VAR=val 内联环境变量前缀
        self.assertNotIn("AGENTLENS_PROBE_HOOK=", cmd)
        self.assertNotIn("AGENTLENS_PROBE_HOME=", cmd)
        self.assertIsNone(re.search(r"(?:^|\s)[A-Za-z_][A-Za-z0-9_]*=\S", cmd))
        self.assertTrue(_has_marker(cmd))

    def test_posix_without_probe_home_and_fallbacks(self) -> None:
        with mock.patch(
            "agentlens.probe.hooks.shutil.which", return_value="/usr/local/bin/agentlens-probe"
        ):
            cmd = _build_hook_command("pre_tool")
        self.assertEqual(
            cmd,
            "/usr/local/bin/agentlens-probe hook-run --stage pre_tool "
            f"--hook-marker {PROBE_HOOK_MARKER}",
        )
        self.assertNotIn("--home", cmd)

        with mock.patch("agentlens.probe.hooks.shutil.which", return_value=None):
            cmd_py = _build_hook_command("post_output")
        self.assertEqual(
            cmd_py,
            f"{shlex.quote(sys.executable)} -m agentlens.probe hook-run --stage post_output "
            f"--hook-marker {PROBE_HOOK_MARKER}",
        )

    def test_custom_probe_command_prefix_is_preserved(self) -> None:
        cmd = _build_hook_command("pre_input", probe_command="/opt/my probe/run-probe")
        self.assertEqual(
            cmd,
            "/opt/my probe/run-probe hook-run --stage pre_input "
            f"--hook-marker {PROBE_HOOK_MARKER}",
        )
        self.assertTrue(_has_marker(cmd))

    def test_windows_command_uses_list2cmdline_quoting(self) -> None:
        win_exe = r"C:\Program Files\AgentLens\agentlens-probe.exe"
        with mock.patch("agentlens.probe.hooks.os.name", "nt"), mock.patch(
            "agentlens.probe.hooks.shutil.which", return_value=win_exe
        ):
            cmd = _build_hook_command("pre_tool")
        self.assertEqual(
            cmd,
            '"C:\\Program Files\\AgentLens\\agentlens-probe.exe" hook-run --stage pre_tool '
            f"--hook-marker {PROBE_HOOK_MARKER}",
        )
        self.assertIn(f"--hook-marker {PROBE_HOOK_MARKER}", cmd)
        self.assertNotIn("AGENTLENS_PROBE_HOOK=", cmd)

        win_home = self.tmp_path / "probe home"
        with mock.patch("agentlens.probe.hooks.os.name", "nt"), mock.patch(
            "agentlens.probe.hooks.shutil.which", return_value=win_exe
        ):
            cmd_with_home = _build_hook_command("pre_tool", probe_home=win_home)
        resolved = str(win_home.expanduser().resolve())
        # Windows 分支用双引号（list2cmdline 风格），而非 POSIX 的单引号
        self.assertIn(f'--home "{resolved}"', cmd_with_home)
        self.assertNotIn("'", cmd_with_home)
        self.assertTrue(
            cmd_with_home.endswith(" hook-run --stage pre_tool "
                                   f"--hook-marker {PROBE_HOOK_MARKER}"),
            msg=cmd_with_home,
        )
        self.assertTrue(_has_marker(cmd_with_home))

        # Windows 下 `python -m` 回退同样用 list2cmdline 引号
        with mock.patch("agentlens.probe.hooks.os.name", "nt"), mock.patch(
            "agentlens.probe.hooks.shutil.which", return_value=None
        ):
            cmd_py = _build_hook_command("pre_tool")
        expected_py = subprocess.list2cmdline(
            [
                sys.executable,
                "-m",
                "agentlens.probe",
                "hook-run",
                "--stage",
                "pre_tool",
                "--hook-marker",
                PROBE_HOOK_MARKER,
            ]
        )
        self.assertEqual(cmd_py, expected_py)


class TestRedactionAndStateGrowth(_ProbeReliabilityBase):
    def test_redact_trace_covers_meta_cwd(self) -> None:
        secret_key = "sk-proj-SuperSecretKeyValue1234567890"
        trace = {
            "case_id": "case-redact-cwd",
            "run_id": "run-1",
            "schema_version": "1",
            "answer": "ok",
            "meta": {
                "cwd": f"/Users/alice/13800138000/client-{secret_key}",
                "input": [{"role": "user", "content": "hello"}],
            },
            "spans": [],
        }
        redacted = probe_cli._redact_trace(trace)
        cwd = redacted["meta"]["cwd"]
        self.assertNotEqual(cwd, trace["meta"]["cwd"])
        self.assertIn("[REDACTED:PHONE]", cwd)
        self.assertIn("[REDACTED:API_KEY]", cwd)
        self.assertNotIn(secret_key, cwd)
        self.assertNotIn("13800138000", cwd)
        # 不就地修改入参
        self.assertIn(secret_key, trace["meta"]["cwd"])

        # 非字符串 cwd 不被破坏
        non_str = {"case_id": "c2", "meta": {"cwd": 123}, "spans": []}
        self.assertEqual(probe_cli._redact_trace(non_str)["meta"]["cwd"], 123)

    def test_pushed_hashes_helper_evicts_oldest_over_limit(self) -> None:
        hashes: dict[str, str] = {}
        pushed_at: dict[str, float] = {}
        for idx in range(10):
            probe_cli._record_pushed_hash(
                hashes, pushed_at, f"case-{idx}", f"digest-{idx}", now=1000.0 + idx, limit=4
            )
        self.assertEqual(len(hashes), 4)
        self.assertEqual(list(hashes.keys()), ["case-6", "case-7", "case-8", "case-9"])
        self.assertEqual(list(pushed_at.keys()), ["case-6", "case-7", "case-8", "case-9"])
        # 值仍是 digest 字符串
        self.assertTrue(all(isinstance(v, str) and v.startswith("digest-") for v in hashes.values()))
        self.assertEqual(pushed_at["case-9"], 1009.0)

        # 重复写入同一 case_id 会被视为最新，不会被当作最旧淘汰
        probe_cli._record_pushed_hash(hashes, pushed_at, "case-6", "digest-new", now=2000.0, limit=4)
        self.assertEqual(list(hashes.keys()), ["case-7", "case-8", "case-9", "case-6"])
        self.assertEqual(hashes["case-6"], "digest-new")

        probe_cli._trim_pushed_hashes(hashes, pushed_at, limit=2)
        self.assertEqual(len(hashes), 2)
        self.assertEqual(set(pushed_at.keys()), set(hashes.keys()))

        # 默认上限取模块常量
        big: dict[str, str] = {}
        big_at: dict[str, float] = {}
        with mock.patch.object(probe_cli, "PUSHED_HASHES_LIMIT", 3):
            for idx in range(8):
                probe_cli._record_pushed_hash(big, big_at, f"k-{idx}", f"d-{idx}")
            self.assertEqual(len(big), 3)
            self.assertEqual(list(big.keys()), ["k-5", "k-6", "k-7"])

    def test_sync_and_push_trimmed_pushed_hashes_state(self) -> None:
        files = [self.tmp_path / f"session-{i}.jsonl" for i in range(6)]
        trace_by_file = {
            f: {
                "case_id": f"case-{i}",
                "answer": "ok",
                "meta": {"cwd": "/tmp/demo", "input": []},
                "spans": [],
            }
            for i, f in enumerate(files)
        }

        class _FakeClient:
            def __init__(self) -> None:
                self.pushed: list[dict[str, Any]] = []

            def push_trace(self, trace: dict[str, Any]) -> dict[str, Any]:
                self.pushed.append(trace)
                return {"ok": True}

        fake_client = _FakeClient()
        cfg = ProbeConfig(server_url="http://127.0.0.1:1", token="tok", fail_mode="fail-open")
        with mock.patch.object(probe_cli, "PUSHED_HASHES_LIMIT", 3), mock.patch.dict(
            session_ingest._SOURCE_FINDERS, {"claude-code": lambda home: files}
        ), mock.patch.dict(
            session_ingest._SOURCE_PARSERS,
            {"claude-code": lambda path: [trace_by_file[path]]},
        ):
            result = probe_cli.sync_and_push(
                cfg,
                home=self.probe_home,
                sources=["claude-code"],
                sessions_home=self.tmp_path,
                client=fake_client,  # type: ignore[arg-type]
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["pushed"], 6)
        state = load_state(home=self.probe_home)
        pushed_hashes = state["pushed_hashes"]
        self.assertLessEqual(len(pushed_hashes), 3)
        self.assertEqual(list(pushed_hashes.keys()), ["case-3", "case-4", "case-5"])
        self.assertTrue(all(isinstance(v, str) and len(v) == 64 for v in pushed_hashes.values()))
        self.assertEqual(set(state["pushed_at"].keys()), set(pushed_hashes.keys()))


class TestWindowsPortability(_ProbeReliabilityBase):
    def test_sqlite_uri_helper_windows_shape(self) -> None:
        win_path = r"C:\Users\Alice Smith\AppData\Local\opencode\opencode.db"
        for candidate in (win_path, Path(win_path)):
            uri = session_ingest._sqlite_readonly_uri(candidate)
            self.assertTrue(uri.startswith("file:"), msg=uri)
            self.assertNotIn("\\", uri)
            self.assertTrue(uri.endswith("?mode=ro"), msg=uri)
            self.assertIn("C:/Users/Alice%20Smith/AppData/Local/opencode/opencode.db", uri)

        # 特殊字符（#、%）会被 URI 编码，避免被当作 fragment/转义
        uri_hash = session_ingest._sqlite_readonly_uri(r"D:\data dir\a#b\opencode.db")
        self.assertNotIn("\\", uri_hash)
        self.assertNotIn("#", uri_hash)
        self.assertIn("D:/data%20dir/a%23b/opencode.db", uri_hash)

        # 普通 POSIX 路径保持可用
        posix_uri = session_ingest._sqlite_readonly_uri(self.tmp_path / "opencode.db")
        self.assertTrue(posix_uri.startswith("file:"))
        self.assertTrue(posix_uri.endswith("?mode=ro"))
        self.assertNotIn("\\", posix_uri)

    def test_sqlite_uri_opens_real_db_in_path_with_space(self) -> None:
        db_dir = self.tmp_path / "dir with space"
        db_dir.mkdir(parents=True, exist_ok=True)
        db_path = db_dir / "opencode.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE session (id TEXT, directory TEXT, model TEXT, time_updated INTEGER)"
            )
            conn.execute(
                "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)"
            )
            conn.execute(
                "CREATE TABLE part (message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT)"
            )
            conn.execute(
                "INSERT INTO session (id, directory, model, time_updated) VALUES (?, ?, ?, ?)",
                ("oc-sess-1", "/tmp/demo", "gpt-4o", 1),
            )
            conn.commit()
        finally:
            conn.close()

        uri = session_ingest._sqlite_readonly_uri(db_path)
        self.assertIn("dir%20with%20space", uri)
        ro_conn = sqlite3.connect(uri, uri=True)
        try:
            row = ro_conn.execute("SELECT count(*) FROM session").fetchone()
            self.assertEqual(int(row[0]), 1)
        finally:
            ro_conn.close()
        self.assertEqual(session_ingest._count_sessions("opencode", [db_path]), 1)
        self.assertEqual(session_ingest.parse_opencode_db(db_path), [])

    def test_count_sessions_uses_uri_helper(self) -> None:
        with mock.patch.object(
            session_ingest, "sqlite3"
        ) as mock_sqlite:
            mock_conn = mock.MagicMock()
            mock_conn.execute.return_value.fetchone.return_value = (4,)
            mock_sqlite.connect.return_value = mock_conn
            mock_sqlite.Error = sqlite3.Error
            count = session_ingest._count_sessions(
                "opencode", [Path(r"C:\Users\Alice\opencode\opencode.db")]
            )
        self.assertEqual(count, 4)
        called_uri = mock_sqlite.connect.call_args.args[0]
        self.assertTrue(called_uri.startswith("file:"))
        self.assertNotIn("\\", called_uri)
        self.assertTrue(called_uri.endswith("?mode=ro"))

    def test_dsh_zstd_decode_forces_utf8_and_handles_exe_name(self) -> None:
        zstd_file = self.tmp_path / "session.v4.jsonl.zstd"
        zstd_file.write_bytes(b"fake")
        chinese_line = json.dumps(
            {"type": "session/header", "sessionId": "dsh-zh", "cwd": "/tmp/中文目录"},
            ensure_ascii=False,
        )
        fake_proc = subprocess.CompletedProcess(
            args=["zstdcat", str(zstd_file)], returncode=0, stdout=chinese_line + "\n", stderr=""
        )

        for zstd_path in (
            r"C:\Tools\zstd\zstdcat.exe",
            r"C:\Tools\zstd\zstd.exe",
            "/usr/local/bin/zstdcat",
        ):
            def _fake_which(name: str, _path: str = zstd_path) -> str | None:
                return _path if name in _path.lower() else None

            with mock.patch.object(
                session_ingest.shutil, "which", side_effect=_fake_which
            ), mock.patch.object(
                session_ingest.subprocess, "run", return_value=fake_proc
            ) as mock_run:
                events = session_ingest._read_dsh_events(zstd_file)

            self.assertEqual(len(events), 1, msg=zstd_path)
            self.assertEqual(events[0]["cwd"], "/tmp/中文目录")
            kwargs = mock_run.call_args.kwargs
            self.assertEqual(kwargs.get("encoding"), "utf-8")
            self.assertEqual(kwargs.get("errors"), "replace")
            cmd = mock_run.call_args.args[0]
            zstd_args = [a for a in cmd if a != str(zstd_file)]
            if "zstdcat" in zstd_path.lower():
                # zstdcat.exe 与 zstdcat 一样直接解压（无 -dc）
                self.assertEqual(len(zstd_args), 1, msg=cmd)
                self.assertTrue(
                    zstd_args[0].lower().endswith("zstdcat.exe") or zstd_args[0].endswith("zstdcat")
                )
            else:
                self.assertEqual(zstd_args[-1], "-dc", msg=cmd)


if __name__ == "__main__":
    unittest.main()
