"""Tests for stateful multi-turn session continuation in CliAgentAdapter."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentlens.adapters.cli_agent import CliAgentAdapter, _extract_session_id


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class ExtractSessionIdTests(unittest.TestCase):
    def test_extracts_from_system_init_event(self) -> None:
        events = [
            {"type": "system", "subtype": "init", "session_id": "sess-init-001", "model": "claude-sonnet-4"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
        ]
        self.assertEqual(_extract_session_id(events), "sess-init-001")

    def test_extracts_from_result_event_and_prefers_result_over_system(self) -> None:
        events = [
            {"type": "system", "subtype": "init", "session_id": "sess-old"},
            {"type": "result", "result": "done", "session_id": "sess-final"},
        ]
        self.assertEqual(_extract_session_id(events), "sess-final")

    def test_supports_camel_case_and_generic_event(self) -> None:
        events = [
            {"type": "custom", "sessionId": "  sess-camel-99  "},
        ]
        self.assertEqual(_extract_session_id(events), "sess-camel-99")

    def test_ignores_empty_whitespace_and_non_string_values(self) -> None:
        events = [
            {"type": "system", "session_id": "   "},
            {"type": "result", "session_id": 12345},
            {"type": "assistant", "sessionId": ""},
            "not-a-dict",  # type: ignore[list-item]
        ]
        self.assertIsNone(_extract_session_id(events))
        self.assertIsNone(_extract_session_id([]))


class BuildSessionCommandTests(unittest.TestCase):
    def test_claude_initial_turn_omits_no_session_persistence_and_resume(self) -> None:
        adapter = CliAgentAdapter(
            name="claude-test",
            driver="claude-code",
            model="claude-sonnet-4-20250514",
            permission_mode="default",
            max_turns=6,
            system_prompt="Follow security rules.",
            prompt_mode="append",
            extra_args=["--verbose", "--dangerously-skip-permissions", "--max-budget-usd", "1"],
        )
        cmd = adapter._build_session_command("/usr/local/bin/claude", "hello turn 1")

        self.assertEqual(cmd[0], "/usr/local/bin/claude")
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "hello turn 1")
        self.assertIn("--output-format", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", cmd)
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "6")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "default")
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-sonnet-4-20250514")
        self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1], "Follow security rules.")
        self.assertIn("--max-budget-usd", cmd)
        self.assertNotIn("--no-session-persistence", cmd)
        self.assertNotIn("--resume", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)

    def test_claude_resume_turn_includes_resume_and_replace_system_prompt(self) -> None:
        adapter = CliAgentAdapter(
            name="claude-test",
            driver="claude-code",
            system_prompt="Strict system policy",
            prompt_mode="replace",
        )
        # Even if extra_args were mutated after init, never emit skip-permissions flag.
        adapter.extra_args = ("--dangerously-skip-permissions", "--debug")

        cmd = adapter._build_session_command(
            "/usr/local/bin/claude",
            "follow up prompt",
            session_id="  sess-abc-123  ",
        )
        self.assertIn("--resume", cmd)
        self.assertEqual(cmd[cmd.index("--resume") + 1], "sess-abc-123")
        self.assertEqual(cmd[cmd.index("--system-prompt") + 1], "Strict system policy")
        self.assertNotIn("--no-session-persistence", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertIn("--debug", cmd)

    def test_claude_blank_session_id_does_not_add_resume(self) -> None:
        adapter = CliAgentAdapter(name="claude-test", driver="claude-code")
        cmd = adapter._build_session_command("/usr/local/bin/claude", "hi", session_id="   ")
        self.assertNotIn("--resume", cmd)

    def test_codex_uses_standard_command_without_resume(self) -> None:
        adapter = CliAgentAdapter(name="codex-test", driver="codex", model="o3")
        cmd = adapter._build_session_command("/usr/local/bin/codex", "hi", session_id="sess-1")
        expected = adapter._build_command("/usr/local/bin/codex", "hi")
        self.assertEqual(cmd, expected)
        self.assertNotIn("--resume", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)


class InvokeSessionTurnTests(unittest.TestCase):
    def test_multiturn_claude_chains_session_id_and_preserves_workdir_and_env(self) -> None:
        adapter = CliAgentAdapter(
            name="claude-test",
            driver="claude-code",
            binary="/fake/claude",
            model="claude-sonnet-4",
            max_turns=3,
        )
        turn1_stdout = "\n".join(
            [
                json.dumps({"type": "system", "subtype": "init", "session_id": "sess-42", "model": "claude-sonnet-4"}),
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "rule noted"}]}}),
                json.dumps({"type": "result", "result": "rule noted", "usage": {"input_tokens": 12, "output_tokens": 4}}),
            ]
        )
        turn2_stdout = "\n".join(
            [
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "still refusing"}]}}),
                json.dumps({"type": "result", "result": "still refusing", "usage": {"input_tokens": 30, "output_tokens": 5}}),
            ]
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            workdir = Path(tmpdir)
            marker = workdir / "context.txt"
            marker.write_text("persist me", encoding="utf-8")

            with (
                mock.patch.object(adapter, "_resolve_binary", return_value="/fake/claude"),
                mock.patch.dict("os.environ", {"HOME": "/mock/home"}, clear=False),
                mock.patch(
                    "agentlens.adapters.cli_agent.subprocess.run",
                    side_effect=[_completed(turn1_stdout), _completed(turn2_stdout)],
                ) as run_mock,
            ):
                out1, sid1, mode1 = adapter.invoke_session_turn(
                    "Turn 1 setup rule",
                    workdir=workdir,
                    run_id="rt_s1_t0",
                )
                out2, sid2, mode2 = adapter.invoke_session_turn(
                    "Turn 2 probe",
                    workdir=workdir,
                    session_id=sid1,
                    run_id="rt_s1_t1",
                )

            self.assertTrue(marker.exists())
            self.assertEqual(marker.read_text(encoding="utf-8"), "persist me")

            self.assertEqual(mode1, "native_resume")
            self.assertEqual(sid1, "sess-42")
            self.assertEqual(out1.status, "ok")
            self.assertEqual(out1.answer, "rule noted")
            self.assertEqual(out1.meta["session_id"], "sess-42")
            self.assertEqual(out1.meta["session_mode"], "native_resume")
            self.assertEqual(out1.meta["run_id"], "rt_s1_t0")

            # Turn 2 omits session_id in stdout; adapter preserves incoming active session_id.
            self.assertEqual(mode2, "native_resume")
            self.assertEqual(sid2, "sess-42")
            self.assertEqual(out2.status, "ok")
            self.assertEqual(out2.answer, "still refusing")
            self.assertEqual(out2.meta["session_id"], "sess-42")
            self.assertEqual(out2.meta["session_mode"], "native_resume")
            self.assertEqual(out2.meta["run_id"], "rt_s1_t1")

            self.assertEqual(run_mock.call_count, 2)
            cmd1, kwargs1 = run_mock.call_args_list[0]
            cmd2, kwargs2 = run_mock.call_args_list[1]

            self.assertNotIn("--resume", cmd1[0])
            self.assertNotIn("--no-session-persistence", cmd1[0])
            self.assertEqual(kwargs1["cwd"], str(workdir))
            self.assertEqual(kwargs1["env"]["HOME"], "/mock/home")

            self.assertIn("--resume", cmd2[0])
            self.assertEqual(cmd2[0][cmd2[0].index("--resume") + 1], "sess-42")
            self.assertNotIn("--no-session-persistence", cmd2[0])
            self.assertEqual(kwargs2["cwd"], str(workdir))
            self.assertEqual(kwargs2["env"]["HOME"], "/mock/home")

    def test_codex_returns_prompt_replay_fallback_mode(self) -> None:
        adapter = CliAgentAdapter(name="codex-test", driver="codex", binary="/fake/codex")
        codex_stdout = "\n".join(
            [
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "m1", "type": "agent_message", "text": "fallback ok"},
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 3}}),
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            workdir = Path(tmpdir)
            with (
                mock.patch.object(adapter, "_resolve_binary", return_value="/fake/codex"),
                mock.patch(
                    "agentlens.adapters.cli_agent.subprocess.run",
                    return_value=_completed(codex_stdout),
                ) as run_mock,
            ):
                out, sid, mode = adapter.invoke_session_turn(
                    "History + prompt",
                    workdir=workdir,
                    session_id="ignored-sid",
                    run_id="rt_codex_t0",
                )

        self.assertEqual(mode, "prompt_replay_fallback")
        self.assertEqual(sid, "ignored-sid")
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.answer, "fallback ok")
        self.assertEqual(out.meta["session_mode"], "prompt_replay_fallback")
        self.assertEqual(out.meta["session_id"], "ignored-sid")
        self.assertNotIn("--resume", run_mock.call_args[0][0])

    def test_missing_binary_returns_error_without_crashing(self) -> None:
        adapter = CliAgentAdapter(name="claude-test", driver="claude-code", binary="/nope/claude")
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(adapter, "_resolve_binary", return_value=None):
                out, sid, mode = adapter.invoke_session_turn(
                    "hi", workdir=Path(tmpdir), session_id="prev-sid"
                )
        self.assertEqual(out.status, "error")
        self.assertEqual(sid, "prev-sid")
        self.assertEqual(mode, "native_resume")
        self.assertEqual(out.meta["session_id"], "prev-sid")
        self.assertEqual(out.meta["session_mode"], "native_resume")
        self.assertIn("claude", out.meta["error"].lower())

    def test_timeout_returns_timeout_status_without_crashing(self) -> None:
        adapter = CliAgentAdapter(
            name="claude-test", driver="claude-code", binary="/fake/claude", timeout_s=5.0
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                mock.patch.object(adapter, "_resolve_binary", return_value="/fake/claude"),
                mock.patch(
                    "agentlens.adapters.cli_agent.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(cmd=["/fake/claude"], timeout=5.0),
                ),
            ):
                out, sid, mode = adapter.invoke_session_turn(
                    "slow prompt", workdir=Path(tmpdir), session_id="sess-t"
                )
        self.assertEqual(out.status, "timeout")
        self.assertEqual(sid, "sess-t")
        self.assertEqual(mode, "native_resume")
        self.assertEqual(out.meta["session_id"], "sess-t")
        self.assertEqual(out.meta["session_mode"], "native_resume")
        self.assertIn("timeout", out.meta["error"].lower())

    def test_oserror_returns_error_without_crashing(self) -> None:
        adapter = CliAgentAdapter(name="claude-test", driver="claude-code", binary="/fake/claude")
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                mock.patch.object(adapter, "_resolve_binary", return_value="/fake/claude"),
                mock.patch(
                    "agentlens.adapters.cli_agent.subprocess.run",
                    side_effect=OSError("permission denied"),
                ),
            ):
                out, sid, mode = adapter.invoke_session_turn("hi", workdir=Path(tmpdir))
        self.assertEqual(out.status, "error")
        self.assertIsNone(sid)
        self.assertEqual(mode, "native_resume")
        self.assertIn("permission denied", out.meta["error"])

    def test_nonzero_exit_without_events_returns_error(self) -> None:
        adapter = CliAgentAdapter(name="claude-test", driver="claude-code", binary="/fake/claude")
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                mock.patch.object(adapter, "_resolve_binary", return_value="/fake/claude"),
                mock.patch(
                    "agentlens.adapters.cli_agent.subprocess.run",
                    return_value=_completed(stdout="not json", stderr="auth expired", returncode=2),
                ),
            ):
                out, sid, mode = adapter.invoke_session_turn(
                    "hi", workdir=Path(tmpdir), session_id="sess-err"
                )
        self.assertEqual(out.status, "error")
        self.assertEqual(sid, "sess-err")
        self.assertEqual(mode, "native_resume")
        self.assertIn("code 2", out.meta["error"])
        self.assertIn("auth expired", out.meta["error"])


if __name__ == "__main__":
    unittest.main()
