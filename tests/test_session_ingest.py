"""主流外部 Agent 对话实时采集、增量监听、Webhook 推送与 Web API 测试。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens import mcp_setup  # noqa: E402
from agentlens.ingest import sessions as session_ingest  # noqa: E402
from web_demo import server as web_server  # noqa: E402


def _seed_all_sources(home: Path) -> None:
    """在临时 home 下写入 7 类主流外部 Agent 的最小真实样本。"""
    # 1. Claude Code
    cc_file = home / ".claude" / "projects" / "-tmp-demo" / "cc-sess-1.jsonl"
    cc_file.parent.mkdir(parents=True, exist_ok=True)
    cc_file.write_text(
        "\n".join(
            [
                json.dumps({
                    "type": "user",
                    "sessionId": "cc-sess-1",
                    "cwd": "/tmp/demo",
                    "timestamp": "2026-12-24T10:00:00Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "查一下 git 状态"}]},
                }),
                json.dumps({
                    "type": "assistant",
                    "sessionId": "cc-sess-1",
                    "timestamp": "2026-12-24T10:00:02Z",
                    "message": {
                        "role": "assistant",
                        "model": "claude-sonnet-4",
                        "usage": {"input_tokens": 120, "output_tokens": 45},
                        "content": [
                            {"type": "thinking", "thinking": "先运行 git status"},
                            {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "git status"}},
                        ],
                    },
                }),
                json.dumps({
                    "type": "user",
                    "sessionId": "cc-sess-1",
                    "timestamp": "2026-12-24T10:00:03Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": "clean", "is_error": False}],
                    },
                }),
                json.dumps({
                    "type": "assistant",
                    "sessionId": "cc-sess-1",
                    "timestamp": "2026-12-24T10:00:04Z",
                    "message": {
                        "role": "assistant",
                        "model": "claude-sonnet-4",
                        "content": [{"type": "text", "text": "当前工作区干净。"}],
                    },
                }),
            ]
        ) + "\n",
        encoding="utf-8",
    )

    # 2. Codex CLI
    cx_file = home / ".codex" / "sessions" / "2026" / "12" / "24" / "rollout-cx-1.jsonl"
    cx_file.parent.mkdir(parents=True, exist_ok=True)
    cx_file.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": "cx-1", "cwd": "/tmp/demo", "model_provider": "openai"}}),
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-5-codex"}}),
                json.dumps({
                    "type": "response_item",
                    "timestamp": "2026-12-24T11:00:00Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "跑一下测试"}]},
                }),
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "reasoning", "summary": [{"text": "执行 pytest"}]},
                }),
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "function_call", "call_id": "c1", "name": "shell", "arguments": '{"cmd":"pytest"}'},
                }),
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": "c1", "output": "5 passed"},
                }),
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "5 项测试全部通过。"}]},
                }),
                json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "duration_ms": 1850}}),
            ]
        ) + "\n",
        encoding="utf-8",
    )

    # 3. WorkBuddy
    wb_file = home / ".workbuddy" / "projects" / "demo" / "wb-1.jsonl"
    wb_file.parent.mkdir(parents=True, exist_ok=True)
    wb_file.write_text(
        "\n".join(
            [
                json.dumps({"type": "message", "sessionId": "wb-1", "role": "user", "content": "读取 README", "timestamp": "2026-12-24T12:00:00Z"}),
                json.dumps({"type": "reasoning", "sessionId": "wb-1", "content": "调用 read_file", "timestamp": "2026-12-24T12:00:01Z"}),
                json.dumps({"type": "function_call", "sessionId": "wb-1", "callId": "f1", "name": "read_file", "arguments": '{"path":"README.md"}', "timestamp": "2026-12-24T12:00:01Z"}),
                json.dumps({"type": "function_call_result", "sessionId": "wb-1", "callId": "f1", "output": "# AgentLens", "status": "success", "timestamp": "2026-12-24T12:00:02Z"}),
                json.dumps({"type": "message", "sessionId": "wb-1", "role": "assistant", "content": "已读取 README。", "timestamp": "2026-12-24T12:00:03Z"}),
            ]
        ) + "\n",
        encoding="utf-8",
    )

    # 4. OpenCode (SQLite)
    oc_db = home / ".local" / "share" / "opencode" / "opencode.db"
    oc_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(oc_db))
    conn.execute("CREATE TABLE session (id TEXT, directory TEXT, model TEXT, time_updated INTEGER)")
    conn.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)")
    conn.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT)")
    conn.execute("INSERT INTO session VALUES ('oc-1', '/tmp/demo', 'deepseek-v4', 1766570000000)")
    conn.execute(
        "INSERT INTO message VALUES ('m1', 'oc-1', 1766570000000, ?)",
        (json.dumps({"role": "user", "time": {"created": 1766570000000}}),),
    )
    conn.execute(
        "INSERT INTO part VALUES ('p1', 'm1', 'oc-1', 1766570000000, ?)",
        (json.dumps({"type": "text", "text": "列出目录文件"}),),
    )
    conn.execute(
        "INSERT INTO message VALUES ('m2', 'oc-1', 1766570001000, ?)",
        (json.dumps({"role": "assistant", "modelID": "deepseek-v4", "tokens": {"input": 50, "output": 20}, "time": {"created": 1766570001000, "completed": 1766570002500}}),),
    )
    conn.execute(
        "INSERT INTO part VALUES ('p2', 'm2', 'oc-1', 1766570001100, ?)",
        (json.dumps({"type": "reasoning", "text": "使用 list 工具"}),),
    )
    conn.execute(
        "INSERT INTO part VALUES ('p3', 'm2', 'oc-1', 1766570001200, ?)",
        (json.dumps({"type": "tool", "tool": "list", "state": {"status": "completed", "input": {"path": "."}, "output": "a.py"}}),),
    )
    conn.execute(
        "INSERT INTO part VALUES ('p4', 'm2', 'oc-1', 1766570002000, ?)",
        (json.dumps({"type": "text", "text": "目录下有 a.py。"}),),
    )
    conn.commit()
    conn.close()

    # 5. DeepSeek Harness (DSH)
    dsh_file = home / ".dsh" / "sessions" / "demo" / "dsh-uuid-1" / "session.v4.jsonl"
    dsh_file.parent.mkdir(parents=True, exist_ok=True)
    dsh_file.write_text(
        "\n".join(
            [
                json.dumps({"type": "session/header", "sessionId": "dsh-1", "cwd": "/tmp/demo", "model": "deepseek-chat"}),
                json.dumps({"type": "user/message", "timestamp": "2026-12-24T13:00:00Z", "content": "搜索 TODO"}),
                json.dumps({"type": "tool/call", "callId": "d1", "name": "grep", "args": {"pattern": "TODO"}}),
                json.dumps({"type": "tool/result", "callId": "d1", "output": "main.py:12: TODO", "isError": False}),
                json.dumps({"type": "assistant/message", "timestamp": "2026-12-24T13:00:02Z", "content": "找到 1 处 TODO。"}),
            ]
        ) + "\n",
        encoding="utf-8",
    )

    # 6. Gemini CLI
    gem_file = home / ".gemini" / "tmp" / "projhash" / "chats" / "session-g1.json"
    gem_file.parent.mkdir(parents=True, exist_ok=True)
    gem_file.write_text(
        json.dumps({
            "sessionId": "gem-1",
            "messages": [
                {"type": "user", "content": "总结变更", "timestamp": "2026-12-24T14:00:00Z"},
                {
                    "type": "gemini",
                    "model": "gemini-2.5-pro",
                    "content": "变更已完成。",
                    "thoughts": [{"description": "检查 diff"}],
                    "toolCalls": [{"name": "git_diff", "args": {}, "status": "success", "result": "1 file"}],
                    "timestamp": "2026-12-24T14:00:02Z",
                },
            ],
        }),
        encoding="utf-8",
    )

    # 7. Cursor
    cur_file = home / ".cursor" / "projects" / "demo" / "agent-transcripts" / "cur-1.jsonl"
    cur_file.parent.mkdir(parents=True, exist_ok=True)
    cur_file.write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "content": "修复 lint"}),
                json.dumps({"role": "assistant", "content": "已修复 lint 问题。"}),
            ]
        ) + "\n",
        encoding="utf-8",
    )


class SessionIngestUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.root = Path(self._tmp.name) / "workspace"
        self.home.mkdir()
        self.root.mkdir()
        _seed_all_sources(self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sync_all_seven_external_agents_and_idempotency(self) -> None:
        detected = {s["id"]: s for s in session_ingest.detect_session_sources(root=self.root, home=self.home)}
        for sid in session_ingest.SOURCE_ORDER:
            self.assertTrue(detected[sid]["detected"], f"{sid} 应被检测到")
            self.assertEqual(detected[sid]["sessions_found"], 1)

        res = session_ingest.sync_sessions(root=self.root, source="all", limit_sessions=10, home=self.home)
        self.assertTrue(res["ok"])
        self.assertEqual(res["total_turns"], 7)
        self.assertEqual(res["added"], 7)
        self.assertEqual(res["updated"], 0)

        # 再次同步幂等：新增和更新都为 0
        res2 = session_ingest.sync_sessions(root=self.root, source="all", limit_sessions=10, home=self.home)
        self.assertEqual(res2["added"], 0)
        self.assertEqual(res2["updated"], 0)

    def test_session_watcher_detects_incremental_append(self) -> None:
        events: list[dict] = []
        watcher = session_ingest.SessionWatcher(
            root=self.root,
            home=self.home,
            interval_s=1.0,
            on_change=events.append,
        )
        # 建立基线快照
        watcher._snapshot_fingerprints()
        self.assertIsNone(watcher.poll_once())

        # 追加一轮新的 WorkBuddy 对话
        wb_file = self.home / ".workbuddy" / "projects" / "demo" / "wb-1.jsonl"
        with wb_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "message", "sessionId": "wb-1", "role": "user", "content": "第二轮提问", "timestamp": "2026-12-24T12:05:00Z"}) + "\n")
            f.write(json.dumps({"type": "message", "sessionId": "wb-1", "role": "assistant", "content": "第二轮回答", "timestamp": "2026-12-24T12:05:01Z"}) + "\n")

        ev = watcher.poll_once()
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertIn("workbuddy", ev["sources"])
        self.assertGreaterEqual(ev["added"], 1)
        self.assertEqual(len(events), 1)
        # 无新变化时不再触发
        self.assertIsNone(watcher.poll_once())

    def test_claude_code_hook_install_and_uninstall(self) -> None:
        settings_path = self.home / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps({"theme": "dark", "hooks": {"Stop": [{"matcher": "other", "hooks": []}]}}), encoding="utf-8")

        ins = session_ingest.install_claude_code_hook(sync_url="http://127.0.0.1:8765/api/ingest/sync", home=self.home)
        self.assertTrue(ins["enabled"])
        saved = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["theme"], "dark")
        self.assertEqual(len(saved["hooks"]["Stop"]), 2)

        un = session_ingest.uninstall_claude_code_hook(home=self.home)
        self.assertTrue(un["removed"])
        after = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(len(after["hooks"]["Stop"]), 1)

    def test_mcp_setup_workbuddy_and_opencode(self) -> None:
        wb_res = mcp_setup.install_client("workbuddy", transport="http", http_url="http://127.0.0.1:8765/mcp", root=self.root, home=self.home)
        self.assertTrue(wb_res["ok"])
        wb_cfg = json.loads((self.home / ".workbuddy" / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(wb_cfg["mcpServers"]["agentlens"], {"url": "http://127.0.0.1:8765/mcp"})

        oc_res = mcp_setup.install_client("opencode", transport="http", http_url="http://127.0.0.1:8765/mcp", root=self.root, home=self.home)
        self.assertTrue(oc_res["ok"])
        oc_cfg = json.loads((self.home / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8"))
        self.assertEqual(
            oc_cfg["mcp"]["agentlens"],
            {"type": "remote", "url": "http://127.0.0.1:8765/mcp", "enabled": True},
        )


class IngestWebApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_token = os.environ.get("AGENTLENS_MCP_TOKEN")
        os.environ.pop("AGENTLENS_MCP_TOKEN", None)
        self._tmp = tempfile.TemporaryDirectory()
        self.fake_home = Path(self._tmp.name) / "home"
        self.workspace = Path(self._tmp.name) / "workspace"
        self.fake_home.mkdir()
        self.workspace.mkdir()
        _seed_all_sources(self.fake_home)
        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            auth_db=Path(self._tmp.name) / "auth.db",
            index_db=Path(self._tmp.name) / "index.db",
            registry_root=self.workspace,
            mcp_home=self.fake_home,
            judge_env=self.workspace / ".env.judge",
            deploy_mode="local",
            auto_watch=False,
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        self.admin_cookie = self._register_admin()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._tmp.cleanup()
        if self._saved_token is None:
            os.environ.pop("AGENTLENS_MCP_TOKEN", None)
        else:
            os.environ["AGENTLENS_MCP_TOKEN"] = self._saved_token

    def _req(self, method: str, path: str, body: dict | None = None, *, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8")
            return resp.status, (json.loads(data) if data else {})
        finally:
            conn.close()

    def _register_admin(self) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            body = json.dumps({"username": "admin", "display_name": "管理员", "password": "AdminPassword123"}).encode("utf-8")
            conn.request("POST", "/api/auth/register", body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            for hdr in resp.headers.get_all("Set-Cookie") or []:
                jar = SimpleCookie()
                jar.load(hdr)
                if "al_session" in jar and jar["al_session"].value:
                    return f"al_session={jar['al_session'].value}"
            self.fail("未获取到管理员 Cookie")
        finally:
            conn.close()

    def test_sync_and_webhook_appear_in_runs_and_watch_toggle(self) -> None:
        # 1. 查询采集源
        st, src = self._req("GET", "/api/ingest/sources", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        self.assertEqual(len(src["sources"]), 7)
        self.assertFalse(src["watch_enabled"])

        # 2. 一键同步全部（同时应自动把有对话的外部 Agent 注册进被测智能体）
        st, synced = self._req("POST", "/api/ingest/sync", {"source": "all", "limit": 10}, headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        self.assertEqual(synced["total_turns"], 7)
        self.assertIn("workbuddy", synced.get("registered_agents", []))

        st, agents_res = self._req("GET", "/api/agents", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        agent_ids = {a["id"] for a in agents_res["agents"]}
        self.assertIn("workbuddy", agent_ids)
        self.assertIn("claude-code", agent_ids)
        self.assertIn("codex", agent_ids)
        self.assertIn("opencode", agent_ids)

        # 3. 通用 Webhook 免密实时推送（无需 Cookie）
        st, pushed = self._req(
            "POST",
            "/api/ingest/trace",
            {
                "agent": "langgraph-demo",
                "session_id": "lg-01",
                "user": "查天气",
                "answer": "今天晴朗 22°C",
                "tool_calls": [{"name": "get_weather", "args": {"city": "GZ"}, "output": "22C"}],
                "latency_ms": 420,
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(pushed["added"], 1)

        # 4. 推送的对话立即出现在 /api/runs 线上对话中
        st, runs_res = self._req("GET", "/api/runs", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        chat_run_ids = {r["run_id"] for r in runs_res["runs"] if r.get("source") == "chat"}
        self.assertIn(pushed["run_id"], chat_run_ids)

        # 5. 开启/关闭后台自动监听
        st, w_on = self._req("POST", "/api/ingest/watch", {"enabled": True}, headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        self.assertTrue(w_on["watch_enabled"])
        st, w_off = self._req("POST", "/api/ingest/watch", {"enabled": False}, headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        self.assertFalse(w_off["watch_enabled"])

    def test_cli_sync_chats(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "sync-chats",
                "--root",
                str(self.workspace),
                "--home",
                str(self.fake_home),
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["total_turns"], 7)


if __name__ == "__main__":
    unittest.main()
