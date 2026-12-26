"""Tests for custom probe agents (CustomAgentConfig / generic-jsonl / runtime source table / CLI)."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from agentlens.ingest import sessions as session_ingest
from agentlens.probe import cli as probe_cli
from agentlens.probe.config import ProbeConfig, ProbeConfigError, load_config, save_config
from agentlens.probe.custom import (
    BUILTIN_AGENT_IDS,
    CustomAgentConfig,
    expand_path,
    find_agent_files,
    glob_allowed,
)
from agentlens.schema import Trace


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def _claude_records(session_id: str = "sess-portable", text: str = "帮我检查这个密钥") -> list[dict[str, Any]]:
    return [
        {
            "type": "user",
            "sessionId": session_id,
            "cwd": "/tmp/portable",
            "timestamp": "2026-12-25T10:00:00Z",
            "message": {"role": "user", "content": text},
        },
        {
            "type": "assistant",
            "sessionId": session_id,
            "timestamp": "2026-12-25T10:00:02Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4",
                "content": [{"type": "text", "text": "收到，已处理。"}],
                "usage": {"input_tokens": 12, "output_tokens": 8},
            },
        },
    ]


def _generic_records() -> list[dict[str, Any]]:
    return [
        {
            "user": "你好",
            "timestamp": "2026-12-25T10:00:00Z",
            "session_id": "gen-1",
            "cwd": "/tmp/generic",
        },
        {
            "assistant": "你好，有什么可以帮您？",
            "timestamp": "2026-12-25T10:00:01Z",
            "model": "demo-model",
        },
        {"role": "user", "content": "查一下北京天气", "timestamp": "2026-12-25T10:01:00Z"},
        {
            "role": "assistant",
            "text": "我来查询。",
            "timestamp": "2026-12-25T10:01:02Z",
            "tool_calls": [
                {"name": "get_weather", "args": {"city": "北京"}, "output": "晴 25℃", "ok": True},
                {"name": "get_pm25", "args": {"city": "北京"}, "output": "权限不足", "ok": False},
            ],
        },
    ]


class _FakePushClient:
    def __init__(self) -> None:
        self.pushed: list[dict[str, Any]] = []

    def push_trace(self, trace: dict[str, Any]) -> dict[str, Any]:
        self.pushed.append(trace)
        return {"ok": True}


class CustomAgentConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _valid(self, **overrides: Any) -> CustomAgentConfig:
        data: dict[str, Any] = {
            "id": "claude-portable",
            "name": "Claude Code（便携版）",
            "preset": "claude-code",
            "paths": [str(self.tmp / "portable")],
        }
        data.update(overrides)
        return CustomAgentConfig(**data)

    def test_builtin_ids_match_ingest_source_order(self) -> None:
        self.assertEqual(set(BUILTIN_AGENT_IDS), set(session_ingest.SOURCE_ORDER))
        self.assertEqual(len(BUILTIN_AGENT_IDS), 7)

    def test_valid_config_and_probe_config_roundtrip(self) -> None:
        agent = self._valid(glob="*/*.jsonl")
        self.assertEqual(agent.id, "claude-portable")
        self.assertEqual(agent.preset, "claude-code")
        self.assertTrue(agent.enabled)
        self.assertEqual(agent.expanded_paths(), [str(self.tmp / "portable")])

        cfg = ProbeConfig(
            sources=["claude-code", "claude-portable"],
            custom_agents=[agent],
            heartbeat_interval_s=15,
            execution={"enabled": True, "adapters": ["claude-code-cli"], "max_concurrent": 2},
            managed=True,
            config_epoch=4,
        )
        data = cfg.to_dict()
        self.assertEqual(data["custom_agents"][0]["id"], "claude-portable")
        self.assertEqual(data["heartbeat_interval_s"], 15.0)
        self.assertEqual(data["execution"]["adapters"], ["claude-code-cli"])
        self.assertTrue(data["managed"])
        self.assertEqual(data["config_epoch"], 4)

        restored = ProbeConfig.from_dict(json.loads(json.dumps(data)))
        self.assertEqual(restored.to_dict(), cfg.to_dict())
        self.assertEqual(restored.custom_agents[0].id, "claude-portable")

        # 旧 config.json（缺新字段）→ 默认值，旧字段保持
        old = ProbeConfig.from_dict(
            {
                "server_url": "http://127.0.0.1:9000",
                "token": "tok",
                "fail_mode": "fail-open",
                "sources": ["claude-code", "codex"],
                "timeout_s": 3.5,
            }
        )
        self.assertEqual(old.sources, ["claude-code", "codex"])
        self.assertEqual(old.custom_agents, [])
        self.assertEqual(old.heartbeat_interval_s, 60.0)
        self.assertEqual(old.execution, {"enabled": False, "adapters": [], "max_concurrent": 1})
        self.assertFalse(old.managed)
        self.assertEqual(old.config_epoch, 0)

    def test_invalid_ids_rejected(self) -> None:
        for bad_id in ("A", "x", "-bad", "_bad", "bad id", "bad.id", "a" * 40):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ProbeConfigError):
                    self._valid(id=bad_id)
        for builtin in session_ingest.SOURCE_ORDER:
            with self.subTest(builtin=builtin):
                with self.assertRaises(ProbeConfigError):
                    self._valid(id=builtin)
        with self.assertRaises(ProbeConfigError):
            self._valid(name="   ")
        with self.assertRaises(ProbeConfigError):
            self._valid(preset="no-such-preset")

    def test_paths_expansion_and_absolute_requirement(self) -> None:
        # 相对路径被拒绝
        with self.assertRaises(ProbeConfigError):
            self._valid(paths=["relative/dir"])
        # 空 paths / 非列表
        with self.assertRaises(ProbeConfigError):
            self._valid(paths=[])
        with self.assertRaises(ProbeConfigError):
            self._valid(paths="not-a-list")

        # ~ 展开
        home_agent = self._valid(paths=["~/.claude/projects"])
        self.assertEqual(home_agent.expanded_paths(), [str(Path.home() / ".claude" / "projects")])

        # ${VAR} / %VAR% 展开
        env_dir = str(self.tmp / "from-env")
        with mock.patch.dict(os.environ, {"AGENTLENS_TEST_DATA_DIR": env_dir}, clear=False):
            a1 = self._valid(paths=["${AGENTLENS_TEST_DATA_DIR}/projects"])
            a2 = self._valid(paths=["%AGENTLENS_TEST_DATA_DIR%/projects"])
            self.assertEqual(a1.expanded_paths(), [str(Path(env_dir) / "projects")])
            self.assertEqual(a2.expanded_paths(), [str(Path(env_dir) / "projects")])
            self.assertEqual(expand_path("${AGENTLENS_TEST_DATA_DIR}/x"), str(Path(env_dir) / "x"))

        # 未设置的环境变量 → 受控报错
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTLENS_TEST_MISSING_DIR", None)
            with self.assertRaises(ProbeConfigError):
                self._valid(paths=["${AGENTLENS_TEST_MISSING_DIR}/projects"])

        # Windows 形态盘符路径视为绝对路径（跨平台配置）
        win_agent = self._valid(paths=["D:/Tools/ClaudeData/projects"])
        self.assertEqual(win_agent.paths, ["D:/Tools/ClaudeData/projects"])

    def test_glob_and_extra_fields(self) -> None:
        for bad_glob in ("*.py", "*.txt", "../*.jsonl", "/abs/*.jsonl", "**/*"):
            with self.subTest(bad_glob=bad_glob):
                with self.assertRaises(ProbeConfigError):
                    self._valid(glob=bad_glob)
        for good_glob in ("*/*.jsonl", "**/*.jsonl", "*/chats/session-*.json", "*.db", "**/session.v*.jsonl*", "*.jsonl.zstd"):
            with self.subTest(good_glob=good_glob):
                self.assertTrue(glob_allowed(good_glob))
        self.assertIsNone(self._valid(glob="  ").glob)
        self.assertEqual(self._valid(glob="**/*.jsonl").glob, "**/*.jsonl")
        with self.assertRaises(ProbeConfigError):
            self._valid(unknown_field=True)

    def test_probe_config_validation(self) -> None:
        agent = self._valid()
        # 合法：sources 引用自定义 id
        cfg = ProbeConfig(sources=["claude-portable"], custom_agents=[agent])
        self.assertEqual(cfg.sources, ["claude-portable"])
        # 显式空 sources 保留为空（不回落默认源）
        self.assertEqual(ProbeConfig(sources=[]).sources, [])
        # 未知 source → ProbeConfigError（含未知 id）
        with self.assertRaises(ProbeConfigError) as ctx:
            ProbeConfig(sources=["claude-code", "no-such-source"])
        self.assertIn("no-such-source", str(ctx.exception))
        # 重复自定义 id
        with self.assertRaises(ProbeConfigError):
            ProbeConfig(custom_agents=[agent, agent])
        # 非法 heartbeat interval / execution / epoch
        with self.assertRaises(ProbeConfigError):
            ProbeConfig(heartbeat_interval_s=0)
        with self.assertRaises(ProbeConfigError):
            ProbeConfig(heartbeat_interval_s=-5)
        with self.assertRaises(ProbeConfigError):
            ProbeConfig(execution={"enabled": True, "adapters": "not-a-list"})
        with self.assertRaises(ProbeConfigError):
            ProbeConfig(execution={"enabled": True, "adapters": ["a"], "max_concurrent": 0})
        with self.assertRaises(ProbeConfigError):
            ProbeConfig(config_epoch=-1)
        # from_dict 保留 fail_mode 提示
        with self.assertRaises(ProbeConfigError) as ctx2:
            ProbeConfig.from_dict({"fail_mode": "fail-open", "sources": ["ghost"]})
        self.assertEqual(ctx2.exception.fail_mode, "fail-open")


class CustomAgentDetectSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.probe_home = self.tmp / "probe_home"
        self.scan_home = self.tmp / "user_home"
        self.root = self.tmp / "workspace"
        self.root.mkdir(parents=True, exist_ok=True)
        self.scan_home.mkdir(parents=True, exist_ok=True)
        # 内置 claude-code 会话
        _write_jsonl(
            self.scan_home / ".claude" / "projects" / "proj" / "builtin-1.jsonl",
            _claude_records("builtin-1", "内置会话提问"),
        )
        # 便携目录（自定义 claude-code preset）
        self.portable_root = self.tmp / "portable" / "projects"
        _write_jsonl(
            self.portable_root / "proj" / "portable-1.jsonl",
            _claude_records("portable-1", "便携会话提问"),
        )
        # 通用 JSONL 目录
        self.generic_root = self.tmp / "generic_data"
        _write_jsonl(self.generic_root / "gen-1.jsonl", _generic_records())
        self.custom_agent = CustomAgentConfig(
            id="claude-portable",
            name="Claude Code（便携版）",
            preset="claude-code",
            paths=[str(self.portable_root)],
        )
        self.generic_agent = CustomAgentConfig(
            id="my-generic",
            name="通用 JSONL",
            preset="generic-jsonl",
            paths=[str(self.generic_root)],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_detect_sources_builtin_and_custom(self) -> None:
        items = session_ingest.detect_session_sources(
            self.root,
            home=self.scan_home,
            custom_agents=[self.custom_agent, self.generic_agent],
        )
        ids = [item["id"] for item in items]
        self.assertEqual(ids[:7], list(session_ingest.SOURCE_ORDER))
        self.assertEqual(ids[7:], ["claude-portable", "my-generic"])

        by_id = {item["id"]: item for item in items}
        for sid in session_ingest.SOURCE_ORDER:
            self.assertFalse(by_id[sid]["custom"])
            self.assertEqual(by_id[sid]["preset"], sid)
            self.assertEqual(by_id[sid]["errors"], [])
            self.assertIsInstance(by_id[sid]["paths"], list)
        self.assertTrue(by_id["claude-code"]["detected"])
        self.assertEqual(by_id["claude-code"]["sessions_found"], 1)
        self.assertFalse(by_id["codex"]["detected"])

        custom = by_id["claude-portable"]
        self.assertTrue(custom["custom"])
        self.assertEqual(custom["preset"], "claude-code")
        self.assertEqual(custom["name"], "Claude Code（便携版）")
        self.assertTrue(custom["detected"])
        self.assertEqual(custom["sessions_found"], 1)
        self.assertEqual(custom["paths"], [str(self.portable_root)])
        self.assertEqual(custom["errors"], [])
        self.assertTrue(custom["supports_hook"])
        self.assertFalse(custom["hook_enabled"])

        generic = by_id["my-generic"]
        self.assertTrue(generic["custom"])
        self.assertEqual(generic["preset"], "generic-jsonl")
        self.assertTrue(generic["detected"])
        self.assertEqual(generic["sessions_found"], 1)
        self.assertEqual(generic["errors"], [])
        self.assertFalse(generic["supports_hook"])

        # 不传 custom_agents 时内置 7 源行为不变
        plain = session_ingest.detect_session_sources(self.root, home=self.scan_home)
        self.assertEqual([i["id"] for i in plain], list(session_ingest.SOURCE_ORDER))

    def test_detect_error_codes_are_not_silent(self) -> None:
        missing_agent = CustomAgentConfig(
            id="missing-agent",
            name="缺失路径",
            preset="claude-code",
            paths=[str(self.tmp / "does-not-exist")],
        )
        empty_dir = self.tmp / "empty-dir"
        empty_dir.mkdir()
        empty_agent = CustomAgentConfig(
            id="empty-agent",
            name="空目录",
            preset="claude-code",
            paths=[str(empty_dir)],
        )
        disabled_agent = CustomAgentConfig(
            id="disabled-agent",
            name="禁用",
            preset="claude-code",
            paths=[str(self.portable_root)],
            enabled=False,
        )
        mixed_agent = CustomAgentConfig(
            id="mixed-agent",
            name="混合路径",
            preset="claude-code",
            paths=[str(self.tmp / "nope"), str(self.portable_root)],
        )
        items = session_ingest.detect_session_sources(
            self.root,
            home=self.scan_home,
            custom_agents=[missing_agent, empty_agent, disabled_agent, mixed_agent],
        )
        by_id = {item["id"]: item for item in items}

        missing = by_id["missing-agent"]
        self.assertFalse(missing["detected"])
        self.assertEqual(missing["sessions_found"], 0)
        self.assertEqual(missing["errors"], ["path_not_found"])
        self.assertEqual(missing["paths"], [str(self.tmp / "does-not-exist")])

        empty = by_id["empty-agent"]
        self.assertFalse(empty["detected"])
        self.assertEqual(empty["errors"], ["no_files"])

        disabled = by_id["disabled-agent"]
        self.assertFalse(disabled["detected"])
        self.assertEqual(disabled["errors"], ["disabled"])

        mixed = by_id["mixed-agent"]
        self.assertTrue(mixed["detected"])
        self.assertEqual(mixed["sessions_found"], 1)
        self.assertEqual(mixed["errors"], ["path_not_found"])

        # 权限不可读目录（非 root 环境）
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            locked = self.tmp / "locked-dir"
            locked.mkdir()
            (locked / "a.jsonl").write_text("{}\n", encoding="utf-8")
            locked.chmod(0)
            try:
                locked_agent = CustomAgentConfig(
                    id="locked-agent",
                    name="不可读",
                    preset="claude-code",
                    paths=[str(locked)],
                )
                files, errors, _ = find_agent_files(locked_agent)
                self.assertEqual(files, [])
                self.assertEqual(errors, ["permission_denied"])
            finally:
                locked.chmod(stat.S_IRWXU)

    def test_build_source_table_entries(self) -> None:
        table = session_ingest.build_source_table(self.scan_home, [self.custom_agent])
        self.assertEqual(list(table.keys()), list(session_ingest.SOURCE_ORDER) + ["claude-portable"])
        builtin = table["claude-code"]
        self.assertEqual((builtin.kind, builtin.preset), ("builtin", "claude-code"))
        self.assertTrue(builtin.supports_hook)
        custom = table["claude-portable"]
        self.assertEqual((custom.kind, custom.preset), ("custom", "claude-code"))
        self.assertEqual(custom.paths, (str(self.portable_root),))
        self.assertEqual(len(custom.finder(self.scan_home)), 1)
        self.assertIs(custom.parser, session_ingest.parse_claude_code_session)
        self.assertIs(
            session_ingest.PRESET_PARSERS["generic-jsonl"],
            session_ingest.parse_generic_jsonl_session,
        )
        self.assertEqual(
            set(session_ingest.PRESET_PARSERS.keys()),
            set(session_ingest.SOURCE_ORDER) | {"generic-jsonl"},
        )

    def test_sync_and_push_custom_source_rewrites_namespace_and_dedups(self) -> None:
        cfg = ProbeConfig(
            server_url="http://127.0.0.1:1",
            token="tok",
            fail_mode="fail-open",
            sources=["claude-portable", "my-generic"],
            custom_agents=[self.custom_agent, self.generic_agent],
        )
        fake = _FakePushClient()
        res1 = probe_cli.sync_and_push(
            cfg,
            home=self.probe_home,
            sessions_home=self.scan_home,
            client=fake,  # type: ignore[arg-type]
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["pushed"], 3)
        self.assertEqual(res1["scanned"], 3)
        self.assertEqual(set(res1["sources"].keys()), {"claude-portable", "my-generic"})
        self.assertEqual(len(fake.pushed), 3)

        by_agent = {t["adapter"]: t for t in fake.pushed}
        self.assertEqual(set(by_agent.keys()), {"claude-portable", "my-generic"})
        claude_trace = by_agent["claude-portable"]
        self.assertTrue(claude_trace["run_id"].startswith("chat-claude-portable-"))
        self.assertTrue(claude_trace["case_id"].startswith("claude-portable-"))
        self.assertTrue(claude_trace["conversation_id"].startswith("claude-portable-"))
        self.assertEqual(claude_trace["meta"]["agent_source"], "claude-portable")
        Trace.model_validate(claude_trace)
        self.assertNotIn("builtin-1", json.dumps(claude_trace, ensure_ascii=False))

        generic_trace = by_agent["my-generic"]
        self.assertEqual(generic_trace["adapter"], "my-generic")
        self.assertTrue(generic_trace["run_id"].startswith("chat-my-generic-"))
        self.assertTrue(generic_trace["case_id"].startswith("my-generic-"))
        Trace.model_validate(generic_trace)

        # 二次同步：全部去重跳过
        res2 = probe_cli.sync_and_push(
            cfg,
            home=self.probe_home,
            sessions_home=self.scan_home,
            client=fake,  # type: ignore[arg-type]
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["pushed"], 0)
        self.assertEqual(res2["skipped"], 3)
        self.assertEqual(len(fake.pushed), 3)

    def test_sync_and_push_builtin_unchanged_and_unknown_source(self) -> None:
        cfg = ProbeConfig(
            server_url="http://127.0.0.1:1",
            token="tok",
            fail_mode="fail-open",
            sources=["claude-code"],
            custom_agents=[self.custom_agent],
        )
        fake = _FakePushClient()
        res = probe_cli.sync_and_push(
            cfg,
            home=self.probe_home,
            sessions_home=self.scan_home,
            client=fake,  # type: ignore[arg-type]
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["pushed"], 1)
        trace = fake.pushed[0]
        self.assertEqual(trace["adapter"], "claude-code")
        self.assertTrue(trace["case_id"].startswith("claude-code-"))
        self.assertFalse(trace["case_id"].startswith("claude-portable-"))
        Trace.model_validate(trace)

        with self.assertRaises(ValueError):
            probe_cli.sync_and_push(
                cfg,
                home=self.probe_home,
                sessions_home=self.scan_home,
                sources=["no-such-source"],
                client=fake,  # type: ignore[arg-type]
            )

    def test_generic_jsonl_parser(self) -> None:
        file = self.generic_root / "gen-1.jsonl"
        traces = session_ingest.parse_generic_jsonl_session(file)
        self.assertEqual(len(traces), 2)
        for trace in traces:
            Trace.model_validate(trace)
            self.assertEqual(trace["adapter"], "generic-jsonl")
            self.assertEqual(trace["model"], "demo-model")
            self.assertEqual(trace["meta"]["cwd"], "/tmp/generic")
        first, second = traces
        self.assertIn("你好", first["answer"])
        self.assertEqual(first["conversation_id"], "generic-jsonl-gen-1")
        self.assertTrue(first["case_id"].endswith("-t0"))
        self.assertTrue(second["case_id"].endswith("-t1"))
        self.assertEqual(second["turn"], 1)
        span_kinds = [(s["span"], s.get("name")) for s in second["spans"]]
        self.assertIn(("tool_call", "get_weather"), span_kinds)
        self.assertIn(("tool_call", "get_pm25"), span_kinds)
        self.assertEqual(sum(1 for k, _ in span_kinds if k == "observation"), 2)
        self.assertTrue(second["meta"].get("tool_errors"))
        self.assertEqual(second["status"], "ok")

        # 单行同时含 user + assistant
        single = _write_jsonl(
            self.tmp / "single.jsonl",
            [{"user": "一", "assistant": "二", "timestamp": "2026-12-25T10:00:00Z"}],
        )
        single_traces = session_ingest.parse_generic_jsonl_session(single)
        self.assertEqual(len(single_traces), 1)
        self.assertEqual(single_traces[0]["answer"], "二")
        Trace.model_validate(single_traces[0])
        # 非法文件返回空列表
        self.assertEqual(session_ingest.parse_generic_jsonl_session(self.tmp / "absent.jsonl"), [])


class CustomAgentCLITest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.probe_home = self.tmp / "probe_home"
        self.portable_root = self.tmp / "portable" / "projects"
        _write_jsonl(
            self.portable_root / "proj" / "portable-1.jsonl",
            _claude_records("portable-1", "便携会话提问"),
        )
        self.empty_dir = self.tmp / "empty-dir"
        self.empty_dir.mkdir()
        self.missing_dir = self.tmp / "missing-dir"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str], *, home: Path | None = None) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            try:
                code = probe_cli.main(["--home", str(home or self.probe_home), *argv])
            except SystemExit as exc:  # argparse 错误
                code = int(exc.code or 0)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def _add_args(self, **overrides: Any) -> list[str]:
        data: dict[str, Any] = {
            "id": "claude-portable",
            "name": "Claude Code（便携版）",
            "preset": "claude-code",
            "path": str(self.portable_root),
        }
        data.update(overrides)
        argv = ["agent", "add", "--id", data["id"], "--name", data["name"], "--preset", data["preset"]]
        paths = data["path"] if isinstance(data["path"], list) else [data["path"]]
        for p in paths:
            argv.extend(["--path", p])
        if data.get("glob"):
            argv.extend(["--glob", data["glob"]])
        return argv

    def test_agent_add_list_remove_roundtrip(self) -> None:
        code, out, err = self._run_cli(self._add_args())
        self.assertEqual(code, 0, msg=f"stdout={out}\nstderr={err}")
        added = json.loads(out)
        self.assertTrue(added["ok"])
        self.assertEqual(added["agent_id"], "claude-portable")
        self.assertTrue(added["detected"])
        self.assertEqual(added["sessions_found"], 1)
        self.assertEqual(added["errors"], [])
        self.assertTrue(added["saved"])
        self.assertTrue((self.probe_home / "config.json").is_file())

        cfg = load_config(home=self.probe_home)
        self.assertEqual([a.id for a in cfg.custom_agents], ["claude-portable"])
        self.assertEqual(cfg.custom_agents[0].paths, [str(self.portable_root)])
        self.assertIn("claude-portable", cfg.sources)
        self.assertEqual(cfg.config_epoch, 1)

        code, out, _ = self._run_cli(["agent", "list"])
        self.assertEqual(code, 0)
        listed = json.loads(out)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["count"], 1)
        entry = listed["custom_agents"][0]
        self.assertEqual(entry["id"], "claude-portable")
        self.assertEqual(entry["preset"], "claude-code")
        self.assertEqual(entry["name"], "Claude Code（便携版）")
        self.assertEqual(entry["paths"], [str(self.portable_root)])
        self.assertTrue(entry["detected"])
        self.assertEqual(entry["sessions_found"], 1)

        code, out, _ = self._run_cli(["agent", "remove", "--id", "claude-portable"])
        self.assertEqual(code, 0)
        removed = json.loads(out)
        self.assertTrue(removed["ok"])
        self.assertEqual(removed["removed"], "claude-portable")
        self.assertNotIn("claude-portable", removed["sources"])
        cfg2 = load_config(home=self.probe_home)
        self.assertEqual(cfg2.custom_agents, [])
        self.assertNotIn("claude-portable", cfg2.sources)
        self.assertEqual(cfg2.config_epoch, 2)

        # 重复删除 / 未知 id
        code, out, _ = self._run_cli(["agent", "remove", "--id", "claude-portable"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

    def test_agent_add_rejects_missing_or_unreadable_path_without_writing(self) -> None:
        code, out, err = self._run_cli(self._add_args(path=str(self.missing_dir)))
        self.assertEqual(code, 1, msg=err)
        parsed = json.loads(out)
        self.assertFalse(parsed["ok"])
        self.assertFalse(parsed["saved"])
        self.assertIn("path_not_found", parsed["errors"])
        self.assertFalse((self.probe_home / "config.json").exists())
        self.assertNotIn("Traceback", err)

        if hasattr(os, "geteuid") and os.geteuid() != 0:
            locked = self.tmp / "locked"
            locked.mkdir()
            locked.chmod(0)
            try:
                code, out, _ = self._run_cli(self._add_args(path=str(locked)))
                self.assertEqual(code, 1)
                parsed = json.loads(out)
                self.assertIn("permission_denied", parsed["errors"])
                self.assertFalse(parsed["saved"])
                self.assertFalse((self.probe_home / "config.json").exists())
            finally:
                locked.chmod(stat.S_IRWXU)

    def test_agent_add_readable_but_empty_dir_saved_with_no_files(self) -> None:
        code, out, err = self._run_cli(self._add_args(path=str(self.empty_dir)))
        self.assertEqual(code, 0, msg=err)
        parsed = json.loads(out)
        self.assertTrue(parsed["ok"])
        self.assertTrue(parsed["saved"])
        self.assertFalse(parsed["detected"])
        self.assertEqual(parsed["sessions_found"], 0)
        self.assertEqual(parsed["errors"], ["no_files"])
        cfg = load_config(home=self.probe_home)
        self.assertEqual([a.id for a in cfg.custom_agents], ["claude-portable"])

    def test_agent_add_validation_and_duplicates(self) -> None:
        code, out, _ = self._run_cli(self._add_args(id="Bad ID"))
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

        code, out, _ = self._run_cli(self._add_args(id="claude-code"))
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        self.assertIn("内置", json.loads(out)["error"])

        code, out, _ = self._run_cli(self._add_args(path="relative/path"))
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

        # 首次成功，重复 id 被拒绝
        code, _, _ = self._run_cli(self._add_args())
        self.assertEqual(code, 0)
        code, out, _ = self._run_cli(self._add_args())
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])
        self.assertIn("already exists", json.loads(out)["error"])
        self.assertEqual(len(load_config(home=self.probe_home).custom_agents), 1)

    def test_agent_add_managed_config_marks_warning(self) -> None:
        save_config(
            ProbeConfig(
                server_url="http://127.0.0.1:1",
                token="tok",
                fail_mode="fail-open",
                sources=[],
                managed=True,
                config_epoch=5,
            ),
            home=self.probe_home,
        )
        code, out, _ = self._run_cli(self._add_args())
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed.get("warning"), "managed_by_server")
        cfg = load_config(home=self.probe_home)
        self.assertEqual(cfg.config_epoch, 5)
        self.assertEqual([a.id for a in cfg.custom_agents], ["claude-portable"])

    def test_sync_unknown_source_and_invalid_config_json_errors(self) -> None:
        save_config(
            ProbeConfig(
                server_url="http://127.0.0.1:1",
                token="tok",
                fail_mode="fail-open",
                sources=[],
            ),
            home=self.probe_home,
        )
        code, out, err = self._run_cli(
            ["sync", "--source", "no-such-source", "--sessions-home", str(self.tmp)]
        )
        self.assertEqual(code, 1, msg=err)
        parsed = json.loads(out)
        self.assertFalse(parsed["ok"])
        self.assertIn("no-such-source", parsed["error"])
        self.assertNotIn("Traceback", err + out)

        # config.json 中脏 source（绕过 ProbeConfig 直接写盘）→ 受控 JSON 错误
        bad_home = self.probe_home / "bad"
        bad_home.mkdir(parents=True)
        (bad_home / "config.json").write_text(
            json.dumps({"fail_mode": "fail-open", "sources": ["ghost-source"]}),
            encoding="utf-8",
        )
        for argv in (["sync", "--sessions-home", str(self.tmp)], ["agent", "list"], ["daemon", "--once", "--no-sync"]):
            code, out, err = self._run_cli(argv, home=bad_home)
            self.assertEqual(code, 1, msg=f"argv={argv}\nstdout={out}\nstderr={err}")
            parsed = json.loads(out)
            self.assertFalse(parsed["ok"])
            self.assertIn("ghost-source", parsed["error"])
            self.assertNotIn("Traceback", err + out)

    def test_status_includes_probe_id_and_custom_agents(self) -> None:
        self._run_cli(self._add_args())
        code, out, err = self._run_cli(["status"])
        self.assertEqual(code, 0, msg=err)
        status = json.loads(out)
        self.assertIn("probe_id", status)
        self.assertIsNone(status["probe_id"])
        self.assertEqual(status["custom_agents_count"], 1)
        self.assertEqual(status["custom_agents"][0]["id"], "claude-portable")
        self.assertTrue(status["custom_agents"][0]["detected"])
        # 旧字段保持
        self.assertIn("home", status)
        self.assertIn("local_snapshot", status)
        self.assertIn("server", status)


if __name__ == "__main__":
    unittest.main()
