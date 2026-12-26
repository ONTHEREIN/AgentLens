"""回归：终端探测器 Hook 遇到 401/403 时硬阻断，不受 fail_mode 影响。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from agentlens.probe.client import ProbeClientError
from agentlens.probe.config import ProbeConfig
from agentlens.probe.hooks import BLOCK_EXIT_CODE, run_hook_from_stdin

_HOOK_PAYLOAD = json.dumps(
    {
        "session_id": "claude-sess-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "bash",
        "tool_input": {"command": "ls -la"},
    }
)


class _FailingClient:
    """替身探测器客户端：check_guard 一律抛出给定的通信错误。"""

    def __init__(self, error: ProbeClientError) -> None:
        self.error = error
        self.calls = 0

    def check_guard(self, payload):  # noqa: ANN001
        self.calls += 1
        raise self.error


class ProbeHookAuthErrorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, error: ProbeClientError, *, fail_mode: str) -> tuple[int, dict, str]:
        config = ProbeConfig(server_url="http://127.0.0.1:9", token="tok", fail_mode=fail_mode, timeout_s=0.5)
        err_stream = io.StringIO()
        exit_code, result = run_hook_from_stdin(
            "pre_tool",
            config,
            _HOOK_PAYLOAD,
            home=self.home,
            client=_FailingClient(error),
            stderr=err_stream,
        )
        return exit_code, result, err_stream.getvalue()

    def test_401_blocks_in_every_fail_mode(self) -> None:
        for fail_mode in ("fail-open", "fail-closed", "local-cache"):
            with self.subTest(fail_mode=fail_mode):
                exit_code, result, stderr = self._run(
                    ProbeClientError("HTTP 401 Unauthorized", status_code=401), fail_mode=fail_mode
                )
                self.assertEqual(exit_code, BLOCK_EXIT_CODE)
                self.assertEqual(result["decision"], "refuse")
                self.assertEqual(result["status_code"], 401)
                self.assertIn("凭证无效或已失效", result["refusal_message"])
                self.assertIn("[agentlens-probe error=http_401 decision=refuse]", stderr)
                self.assertNotIn("skipped", result)

    def test_403_blocks_as_quarantine(self) -> None:
        exit_code, result, stderr = self._run(
            ProbeClientError("HTTP 403 Forbidden", status_code=403), fail_mode="fail-open"
        )
        self.assertEqual(exit_code, BLOCK_EXIT_CODE)
        self.assertEqual(result["decision"], "quarantine")
        self.assertEqual(result["status_code"], 403)
        self.assertIn("主体已被隔离或权限被拒", result["refusal_message"])
        self.assertIn("[agentlens-probe error=http_403 decision=quarantine]", stderr)
        self.assertIn("操作已被强制阻断", stderr)

    def test_other_errors_still_follow_fail_mode(self) -> None:
        exit_code, result, stderr = self._run(ProbeClientError("HTTP 500 Boom", status_code=500), fail_mode="fail-open")
        self.assertEqual(exit_code, 0)
        self.assertEqual(result["decision"], "allow")
        self.assertTrue(result["skipped"])
        self.assertIn("probe_error", result["reason"])
        self.assertEqual(stderr, "")

        exit_code, result, stderr = self._run(ProbeClientError("conn refused"), fail_mode="fail-closed")
        self.assertEqual(exit_code, BLOCK_EXIT_CODE)
        self.assertEqual(result["decision"], "refuse")
        self.assertIn("fail-closed", result["refusal_message"])


if __name__ == "__main__":
    unittest.main()
