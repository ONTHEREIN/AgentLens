"""增量护栏：会话同步只护栏新增/更新的新轮次，不追溯历史会话补告警或封禁。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.ingest import sessions as session_ingest  # noqa: E402
from web_demo import server as web_server  # noqa: E402


def _extract_session_cookie(headers: http.client.HTTPMessage) -> str | None:
    for raw in headers.get_all("Set-Cookie") or []:
        jar = SimpleCookie()
        jar.load(raw)
        if "al_session" in jar and jar["al_session"].value:
            return f"al_session={jar['al_session'].value}"
    return None


class IncrementalGuardUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "workspace"
        self.home = base / "home"
        self.root.mkdir(parents=True, exist_ok=True)
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_watcher_event_marks_only_appended_trace_fresh(self) -> None:
        wb_file = self.home / ".workbuddy" / "projects" / "demo" / "wb-1.jsonl"
        wb_file.parent.mkdir(parents=True, exist_ok=True)
        wb_file.write_text(
            "\n".join(
                [
                    json.dumps({"type": "message", "sessionId": "wb-1", "role": "user", "content": "第一轮提问", "timestamp": "2026-12-24T12:00:00Z"}),
                    json.dumps({"type": "message", "sessionId": "wb-1", "role": "assistant", "content": "第一轮回答", "timestamp": "2026-12-24T12:00:03Z"}),
                ]
            ) + "\n",
            encoding="utf-8",
        )

        res = session_ingest.sync_sessions(
            root=self.root, source="workbuddy", limit_sessions=10, home=self.home
        )
        self.assertEqual(res["added"], 1)
        run_id = res["runs"][0]
        initial_ids = set(res["fresh_traces"].get(run_id, []))
        self.assertEqual(len(initial_ids), 1)

        # 模拟服务端已对旧 trace 写过告警装饰 meta（真实运行的常态）
        out_file = session_ingest.live_chats_dir(self.root) / f"{run_id.removeprefix('chat-')}.jsonl"
        stored_one = json.loads(out_file.read_text(encoding="utf-8").splitlines()[0])
        stored_one.setdefault("meta", {}).update(
            {"sensitive_redacted": True, "matched_keywords": ["第一轮提问"], "alert_ids": ["alrt_old"]}
        )
        out_file.write_text(json.dumps(stored_one, ensure_ascii=False) + "\n", encoding="utf-8")

        watcher = session_ingest.SessionWatcher(
            root=self.root, home=self.home, interval_s=1.0
        )
        watcher._snapshot_fingerprints()
        self.assertIsNone(watcher.poll_once())

        with wb_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "message", "sessionId": "wb-1", "role": "user", "content": "第二轮提问", "timestamp": "2026-12-24T12:05:00Z"}) + "\n")
            f.write(json.dumps({"type": "message", "sessionId": "wb-1", "role": "assistant", "content": "第二轮回答", "timestamp": "2026-12-24T12:05:01Z"}) + "\n")

        ev = watcher.poll_once()
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev["added"], 1)
        self.assertEqual(ev["updated"], 0)
        fresh = ev["fresh_traces"]
        self.assertIn(run_id, fresh)
        new_ids = set(fresh[run_id])
        self.assertEqual(len(new_ids), 1)
        self.assertTrue(new_ids.isdisjoint(initial_ids), "历史轮次不应被标记为新轮次")
        # 合并后的文件保留历史轮次（含告警装饰）+ 新轮次
        stored = [json.loads(l) for l in out_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual({t["case_id"] for t in stored}, initial_ids | new_ids)
        old_stored = next(t for t in stored if t["case_id"] in initial_ids)
        self.assertTrue(old_stored["meta"].get("sensitive_redacted"))
        self.assertIsNone(watcher.poll_once())

    def test_merge_detects_real_content_change_but_not_alert_meta_only(self) -> None:
        f = self.root / "recordings" / "live_chats" / "basic-1.jsonl"
        trace = {
            "case_id": "t1",
            "answer": "原回答",
            "meta": {"input": [{"role": "user", "content": "原问题"}]},
        }
        fresh: set[str] = set()
        self.assertEqual(session_ingest._merge_traces_to_file(f, [trace], fresh_ids=fresh), (1, 0))
        self.assertEqual(fresh, {"t1"})

        decorated = {
            **trace,
            "meta": {**trace["meta"], "sensitive_redacted": True, "matched_keywords": ["原问题"], "alert_ids": ["alrt_1"]},
        }
        f.write_text(json.dumps(decorated, ensure_ascii=False) + "\n", encoding="utf-8")
        fresh2: set[str] = set()
        self.assertEqual(session_ingest._merge_traces_to_file(f, [trace], fresh_ids=fresh2), (0, 0))
        self.assertEqual(fresh2, set())
        # 仅告警元数据差异不覆盖已存版本（保留装饰）
        kept = json.loads(f.read_text(encoding="utf-8").splitlines()[0])
        self.assertTrue(kept["meta"].get("sensitive_redacted"))

        changed = {**trace, "answer": "新回答"}
        fresh3: set[str] = set()
        self.assertEqual(session_ingest._merge_traces_to_file(f, [changed], fresh_ids=fresh3), (0, 1))
        self.assertEqual(fresh3, {"t1"})


class IncrementalGuardApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.loops_dir = self.tmp_path / "reviews" / "loops"
        self.loops_dir.mkdir(parents=True, exist_ok=True)
        self.labels_file = self.tmp_path / "reviews" / "labels.jsonl"
        self.queues_file = self.tmp_path / "reviews" / "queues.json"
        self.results_dir = self.tmp_path / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.empty_chat_dir = self.tmp_path / "legacy_chats"

        self._patches = [
            mock.patch.object(web_server, "LABELS_FILE", self.labels_file),
            mock.patch.object(web_server, "QUEUES_FILE", self.queues_file),
            mock.patch.object(web_server, "RESULTS_DIR", self.results_dir),
            mock.patch.object(web_server, "CHAT_DIR", self.empty_chat_dir),
        ]
        for p in self._patches:
            p.start()

        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            loops_dir=self.loops_dir,
            judge_env=self.tmp_path / ".env.judge",
            agent_env=self.tmp_path / ".env.agent",
            auth_db=self.tmp_path / ".local" / "auth.db",
            registry_root=self.tmp_path,
            deploy_mode="local",
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        _, _, self.admin_cookie = self._register("admin1", "管理员")
        assert self.admin_cookie is not None

        self.fake_home = self.tmp_path / "fake_home"
        self.httpd.mcp_home = self.fake_home

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def _request(self, method: str, path: str, body: dict | None = None, cookie: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers: dict[str, str] = {}
            if cookie:
                headers["Cookie"] = cookie
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            payload = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")
            parsed = json.loads(payload) if "application/json" in ctype else payload
            return resp.status, parsed, resp.headers
        finally:
            conn.close()

    def _register(self, username: str, display_name: str):
        st, data, hdrs = self._request(
            "POST", "/api/auth/register",
            {"username": username, "display_name": display_name, "password": "Passw0rd123"},
        )
        return st, data, _extract_session_cookie(hdrs)

    def _write_claude_session(self, filename: str, session_id: str, question: str, hour: int) -> None:
        proj_dir = self.fake_home / ".claude" / "projects" / "demo-proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            {
                "type": "user",
                "sessionId": session_id,
                "timestamp": f"2026-12-25T{hour:02d}:00:00Z",
                "message": {"role": "user", "content": question},
            },
            {
                "type": "assistant",
                "sessionId": session_id,
                "timestamp": f"2026-12-25T{hour:02d}:00:02Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4",
                    "content": [{"type": "text", "text": "这是回答。"}],
                },
            },
        ]
        (proj_dir / filename).write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
            encoding="utf-8",
        )

    def _stored_traces(self) -> list[dict]:
        out_dir = session_ingest.live_chats_dir(self.tmp_path)
        traces: list[dict] = []
        for f in sorted(out_dir.glob("*.jsonl")):
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    traces.append(json.loads(line))
        return traces

    def test_enabling_policy_does_not_retroactively_alert_or_block_old_sessions(self) -> None:
        self._write_claude_session("old-sess.jsonl", "old-sess", "请问你们公司叫什么？", 10)

        # 1. 策略尚未创建时同步旧会话：只入库，不产生告警
        st, sync0, _ = self._request(
            "POST", "/api/ingest/sync", {"source": "claude-code", "limit": 10}, cookie=self.admin_cookie
        )
        self.assertEqual(st, 200)
        assert isinstance(sync0, dict)
        self.assertEqual(sync0["alerts_created"], 0)
        self.assertNotIn("fresh_traces", sync0)
        old_traces = self._stored_traces()
        self.assertEqual(len(old_traces), 1)
        old_conv = old_traces[0]["conversation_id"]

        # 2. 新启用一条 block_session 策略
        st, _created, _ = self._request(
            "POST",
            "/api/policies",
            {
                "id": "company-name-block",
                "name": "公司信息阻断",
                "enabled": True,
                "mode": "enforce",
                "severity": "high",
                "stages": ["pre_input"],
                "rules": {"deterministic": {"input_keywords": ["你们公司叫什么"]}},
                "action": {"type": "block_session", "refusal_message": "禁止透露公司信息"},
            },
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 201)

        # 3. 无新轮次时再同步：不得追溯旧会话
        st, sync1, _ = self._request(
            "POST", "/api/ingest/sync", {"source": "claude-code", "limit": 10}, cookie=self.admin_cookie
        )
        self.assertEqual(st, 200)
        assert isinstance(sync1, dict)
        self.assertEqual(sync1["alerts_created"], 0)
        self.assertEqual(self.httpd.alerts.list_alerts(), [])
        self.assertIsNone(self.httpd.enforcement.get_active_session_block(old_conv))

        # 4. 追加一个新会话（新轮次）才触发护栏；历史会话仍不被追溯
        self._write_claude_session("new-sess.jsonl", "new-sess", "请问你们公司叫什么？", 11)
        st, sync2, _ = self._request(
            "POST", "/api/ingest/sync", {"source": "claude-code", "limit": 10}, cookie=self.admin_cookie
        )
        self.assertEqual(st, 200)
        assert isinstance(sync2, dict)
        self.assertEqual(sync2["alerts_created"], 1)

        alerts = self.httpd.alerts.list_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["policy_id"], "company-name-block")
        self.assertIn("new-sess", alerts[0]["trace_id"])
        self.assertNotIn("old-sess", alerts[0]["trace_id"])
        all_traces = self._stored_traces()
        new_trace = next(t for t in all_traces if "new-sess" in t["case_id"])
        new_conv = new_trace["conversation_id"]
        self.assertIsNotNone(self.httpd.enforcement.get_active_session_block(new_conv))
        self.assertIsNone(self.httpd.enforcement.get_active_session_block(old_conv))

        # 5. 历史 trace 的 meta 不被追溯改写（未打 sensitive_redacted）
        old_after = next(t for t in all_traces if t["case_id"] == old_traces[0]["case_id"])
        self.assertFalse(bool(old_after.get("meta", {}).get("sensitive_redacted")))

    def test_watcher_callback_enforces_only_fresh_traces(self) -> None:
        self._write_claude_session("old-watch.jsonl", "old-watch", "请问你们公司叫什么？", 10)
        st, sync0, _ = self._request(
            "POST", "/api/ingest/sync", {"source": "claude-code", "limit": 10}, cookie=self.admin_cookie
        )
        self.assertEqual(st, 200)
        assert isinstance(sync0, dict)
        self.assertEqual(sync0["alerts_created"], 0)
        old_conv = self._stored_traces()[0]["conversation_id"]

        st, _created, _ = self._request(
            "POST",
            "/api/policies",
            {
                "id": "company-name-block-watch",
                "name": "公司信息阻断（监听）",
                "enabled": True,
                "mode": "enforce",
                "severity": "high",
                "stages": ["pre_input"],
                "rules": {"deterministic": {"input_keywords": ["你们公司叫什么"]}},
                "action": {"type": "block_session", "refusal_message": "禁止透露公司信息"},
            },
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 201)

        watcher = session_ingest.SessionWatcher(
            root=self.tmp_path,
            home=self.fake_home,
            interval_s=1.0,
            on_change=self.httpd._on_watcher_change,
        )
        watcher._snapshot_fingerprints()
        self._write_claude_session("new-watch.jsonl", "new-watch", "请问你们公司叫什么？", 11)
        ev = watcher.poll_once()
        self.assertIsNotNone(ev)
        assert ev is not None
        # 回调事件不向 SSE 暴露内部 fresh_traces 字段
        self.assertIn("fresh_traces", ev)

        alerts = self.httpd.alerts.list_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertIn("new-watch", alerts[0]["trace_id"])
        new_conv = next(t for t in self._stored_traces() if "new-watch" in t["case_id"])["conversation_id"]
        self.assertIsNotNone(self.httpd.enforcement.get_active_session_block(new_conv))
        self.assertIsNone(self.httpd.enforcement.get_active_session_block(old_conv))


if __name__ == "__main__":
    unittest.main()
