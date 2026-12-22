"""桌面端路径解耦、工作区初始化、动态端口就绪握手与优雅退出测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

_NO_PROXY_OPENER = build_opener(ProxyHandler({}))

from agentlens.paths import WORKSPACE_MARKER, ensure_workspace_initialized

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestWorkspaceInit(unittest.TestCase):
    def _make_seed(self, base: Path) -> Path:
        seed = base / "seed"
        (seed / "cases" / "demo").mkdir(parents=True)
        (seed / "cases" / "demo" / "c1.yaml").write_text("id: c1\n", encoding="utf-8")
        (seed / "results" / "run1").mkdir(parents=True)
        (seed / "results" / "run1" / "summary.json").write_text('{"name":"v1"}\n', encoding="utf-8")
        (seed / "manifest.json").write_text('{"seed_version":"2026.12"}\n', encoding="utf-8")
        return seed

    def test_first_launch_seeds_and_upgrade_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed = self._make_seed(root)
            ws = root / "workspace"

            first = ensure_workspace_initialized(ws, seed)
            self.assertEqual(first["action"], "seeded")
            self.assertTrue((ws / WORKSPACE_MARKER).is_file())
            self.assertTrue((ws / "cases" / "demo" / "c1.yaml").is_file())

            # 模拟用户新增数据与升级（seed 更新）
            user_file = ws / "results" / "user_run.json"
            user_file.write_text("user-data", encoding="utf-8")
            (seed / "cases" / "demo" / "c1.yaml").write_text("id: c1-new\n", encoding="utf-8")

            second = ensure_workspace_initialized(ws, seed)
            self.assertEqual(second["action"], "existing")
            self.assertEqual(user_file.read_text(encoding="utf-8"), "user-data")
            self.assertEqual((ws / "cases" / "demo" / "c1.yaml").read_text(encoding="utf-8"), "id: c1\n")

    def test_attach_existing_workspace_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed = self._make_seed(root)
            existing = root / "existing_repo"
            (existing / "cases").mkdir(parents=True)
            (existing / "cases" / "mine.yaml").write_text("mine", encoding="utf-8")

            res = ensure_workspace_initialized(existing, seed)
            self.assertEqual(res["action"], "attached")
            self.assertEqual((existing / "cases" / "mine.yaml").read_text(encoding="utf-8"), "mine")
            self.assertFalse((existing / "cases" / "demo").exists())

    def test_force_reset_preserves_auth_and_env_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed = self._make_seed(root)
            ws = root / "workspace"
            ensure_workspace_initialized(ws, seed)

            (ws / ".local" / "auth.db").write_text("auth-db", encoding="utf-8")
            (ws / ".local" / "agent_secrets.json").write_text('{"k":"v"}', encoding="utf-8")
            (ws / ".local" / "index.db").write_text("stale-index", encoding="utf-8")
            (ws / ".env.judge").write_text("AGENTLENS_JUDGE_API_KEY=secret\n", encoding="utf-8")
            (ws / "results" / "extra.txt").write_text("delete-me", encoding="utf-8")

            res = ensure_workspace_initialized(ws, seed, force_reset=True)
            self.assertEqual(res["action"], "reset")
            self.assertEqual((ws / ".local" / "auth.db").read_text(encoding="utf-8"), "auth-db")
            self.assertEqual((ws / ".local" / "agent_secrets.json").read_text(encoding="utf-8"), '{"k":"v"}')
            self.assertEqual((ws / ".env.judge").read_text(encoding="utf-8"), "AGENTLENS_JUDGE_API_KEY=secret\n")
            self.assertFalse((ws / ".local" / "index.db").exists())
            self.assertFalse((ws / "results" / "extra.txt").exists())
            self.assertTrue((ws / "results" / "run1" / "summary.json").is_file())


class TestServerDesktopLifecycle(unittest.TestCase):
    def test_ephemeral_port_ready_signal_and_token_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            env = dict(os.environ)
            env["AGENTLENS_BUNDLE_DIR"] = str(REPO_ROOT)
            env["AGENTLENS_DATA_DIR"] = str(ws)
            env["AGENTLENS_SHUTDOWN_TOKEN"] = "tok-test-12345"
            env["PYTHONUTF8"] = "1"

            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REPO_ROOT / "web_demo" / "server.py"),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--init-workspace",
                    "--seed-dir",
                    str(Path(tmp) / "no-seed"),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                assert proc.stdout is not None
                ready_line = ""
                for _ in range(20):
                    line = proc.stdout.readline()
                    if not line:
                        break
                    if line.startswith("AGENTLENS_READY "):
                        ready_line = line
                        break
                if not ready_line:
                    err = proc.stderr.read() if proc.stderr else ""
                    self.fail(f"未收到 AGENTLENS_READY；stderr={err}")
                info = json.loads(ready_line.removeprefix("AGENTLENS_READY ").strip())
                port = info["port"]
                self.assertGreater(port, 0)

                # 健康检查
                with _NO_PROXY_OPENER.open(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})

                # 错误 token 拒绝关闭
                bad_req = Request(
                    f"http://127.0.0.1:{port}/api/internal/shutdown",
                    method="POST",
                    headers={"X-AgentLens-Shutdown-Token": "wrong"},
                )
                with self.assertRaises(HTTPError) as ctx:
                    _NO_PROXY_OPENER.open(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)

                # 正确 token 优雅退出
                ok_req = Request(
                    f"http://127.0.0.1:{port}/api/internal/shutdown",
                    method="POST",
                    headers={"X-AgentLens-Shutdown-Token": "tok-test-12345"},
                )
                with _NO_PROXY_OPENER.open(ok_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

                exit_code = proc.wait(timeout=10)
                self.assertEqual(exit_code, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
