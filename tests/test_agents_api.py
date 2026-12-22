"""web_demo /api/agents 接口、权限矩阵、密钥隔离、安全删除与热加载测试。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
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

from agentlens.registry import AgentRegistry  # noqa: E402
from web_demo import server as web_server  # noqa: E402


class _MockOpenAIHandler(BaseHTTPRequestHandler):
    expected_key = "sk-live-test-key-987654321"

    def log_message(self, fmt: str, *args) -> None:
        return

    def do_POST(self) -> None:
        auth = self.headers.get("Authorization") or ""
        if auth != f"Bearer {self.expected_key}":
            body = json.dumps({"error": {"message": "invalid api key"}}).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        length = int(self.headers.get("Content-Length", "0"))
        req = json.loads((self.rfile.read(length) if length else b"{}").decode("utf-8"))
        body = json.dumps({
            "id": "chatcmpl-mock",
            "model": req.get("model", "mock-model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start_mock_judge() -> tuple[HTTPServer, list[dict]]:
    """本地最小裁判端点（OpenAI 兼容）：记录收到的请求体，固定回复「忠实，5 分」。不触网。"""
    requests: list[dict] = []

    class _JudgeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_GET(self) -> None:
            body = json.dumps({"object": "list", "data": [{"id": "mock-judge"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            requests.append(json.loads((self.rfile.read(length) if length else b"{}").decode("utf-8")))
            body = json.dumps({
                "id": "chatcmpl-judge-mock",
                "model": "mock-judge",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant",
                    "content": json.dumps({"faithful": True, "score": 5, "issues": []}),
                }}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _JudgeHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, requests


class AgentsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "agents").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "cases" / "campus_copilot").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "results").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "reviews").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "chat").mkdir(parents=True, exist_ok=True)

        # 在临时根目录下放入受保护内置桩配置
        self.registry = AgentRegistry(self.tmp_root)
        self.registry.create_agent(
            {
                "id": "campus_copilot",
                "name": "CampusCopilot 桩对象",
                "short": "CampusCopilot",
                "protected": True,
                "adapter_type": "builtin",
                "builtin_adapter": "campus_copilot",
                "cases_dir": "cases/campus_copilot",
                "judge_profile": "campus",
            },
            init_scaffold=True,
        )

        self._patches = [
            mock.patch.object(web_server, "RESULTS_DIR", self.tmp_root / "results"),
            mock.patch.object(web_server, "LABELS_FILE", self.tmp_root / "reviews" / "labels.jsonl"),
            mock.patch.object(web_server, "QUEUES_FILE", self.tmp_root / "reviews" / "queues.json"),
            mock.patch.object(web_server, "CHAT_DIR", self.tmp_root / "chat"),
        ]
        for p in self._patches:
            p.start()

        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            None,
            loops_dir=self.tmp_root / "reviews" / "loops",
            judge_env=self.tmp_root / ".env.judge",
            agent_env=self.tmp_root / ".env.agent",
            auth_db=self.tmp_root / "auth.db",
            index_db=self.tmp_root / "index.db",
            registry=self.registry,
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        self.admin_cookie = self._register_admin()
        self.viewer_cookie = self._create_viewer()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _extract_cookie(self, headers: http.client.HTTPMessage) -> str | None:
        for hdr in headers.get_all("Set-Cookie") or []:
            jar = SimpleCookie()
            jar.load(hdr)
            if "al_session" in jar and jar["al_session"].value:
                return f"al_session={jar['al_session'].value}"
        return None

    def _request_raw(
        self, method: str, path: str, body: dict | None = None, *, cookie: str | None = None,
    ) -> tuple[int, dict, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers: dict[str, str] = {}
            active_cookie = self.admin_cookie if cookie is None else cookie
            if active_cookie:
                headers["Cookie"] = active_cookie
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            text = resp.read().decode("utf-8")
            data = json.loads(text) if text else {}
            return resp.status, data, resp.headers
        finally:
            conn.close()

    def _request(
        self, method: str, path: str, body: dict | None = None, *, cookie: str | None = None,
    ) -> tuple[int, dict]:
        st, data, _ = self._request_raw(method, path, body, cookie=cookie)
        return st, data

    def _register_admin(self) -> str:
        st, _, hdrs = self._request_raw(
            "POST",
            "/api/auth/register",
            {"username": "admin", "display_name": "管理员", "password": "AdminPassword123"},
            cookie="",
        )
        self.assertEqual(st, 200)
        cookie = self._extract_cookie(hdrs)
        self.assertIsNotNone(cookie)
        assert cookie is not None
        return cookie

    def _create_viewer(self) -> str:
        st, reg = self._request(
            "POST",
            "/api/auth/register",
            {"username": "viewer1", "display_name": "只读成员", "password": "ViewerPassword123"},
            cookie="",
        )
        self.assertEqual(st, 200)
        uid = reg["user"]["id"]
        st_ap, _ = self._request("POST", f"/api/users/{uid}/approve", {"role": "viewer"})
        self.assertEqual(st_ap, 200)
        st_lg, _, hdrs = self._request_raw(
            "POST",
            "/api/auth/login",
            {"username": "viewer1", "password": "ViewerPassword123"},
            cookie="",
        )
        self.assertEqual(st_lg, 200)
        cookie = self._extract_cookie(hdrs)
        self.assertIsNotNone(cookie)
        assert cookie is not None
        return cookie

    def test_auth_matrix_admin_vs_viewer_and_unauthenticated(self) -> None:
        # 未登录全部 401
        st, _ = self._request("GET", "/api/agents", cookie="")
        self.assertEqual(st, 401)
        st, _ = self._request("POST", "/api/agents", {"id": "x"}, cookie="")
        self.assertEqual(st, 401)
        st, _ = self._request("PATCH", "/api/agents/campus_copilot", {"name": "x"}, cookie="")
        self.assertEqual(st, 401)
        st, _ = self._request("DELETE", "/api/agents/campus_copilot", {}, cookie="")
        self.assertEqual(st, 401)

        # viewer 可读，写/测返回 403
        st, data = self._request("GET", "/api/agents", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        self.assertEqual([a["id"] for a in data["agents"]], ["campus_copilot"])

        st, _ = self._request("POST", "/api/agents", {"id": "vbot"}, cookie=self.viewer_cookie)
        self.assertEqual(st, 403)
        st, _ = self._request("PATCH", "/api/agents/campus_copilot", {"name": "hack"}, cookie=self.viewer_cookie)
        self.assertEqual(st, 403)
        st, _ = self._request("DELETE", "/api/agents/campus_copilot", {}, cookie=self.viewer_cookie)
        self.assertEqual(st, 403)
        st, _ = self._request("POST", "/api/agents/test", {"agent_id": "campus_copilot"}, cookie=self.viewer_cookie)
        self.assertEqual(st, 403)

    def test_crud_secret_isolation_and_hot_reload(self) -> None:
        secret = "sk-super-secret-do-not-leak-999"
        # 1. 创建 HTTP 智能体 + init_scaffold + api_key
        st, created = self._request("POST", "/api/agents", {
            "id": "customer_bot",
            "name": "客服智能体",
            "short": "客服",
            "adapter_type": "http",
            "cases_dir": "cases/customer_bot",
            "recordings_dir": "recordings/customer_bot",
            "capabilities": ["generate"],
            "judge_profile": "general",
            "http": {
                "base_url": "https://api.example.com/v1",
                "model": "gpt-4.1-mini",
                "system_prompt": "你是客服助手",
            },
            "api_key": secret,
            "init_scaffold": True,
        })
        self.assertEqual(st, 201)
        agent = created["agent"]
        self.assertEqual(agent["id"], "customer_bot")
        self.assertTrue(agent["has_secret"])
        self.assertEqual(agent["cases_count"], 1)
        self.assertNotIn(secret, json.dumps(created))

        # 确认 YAML 不含明文密钥，示例脚手架已生成
        yaml_text = (self.tmp_root / "agents" / "customer_bot.yaml").read_text(encoding="utf-8")
        self.assertNotIn(secret, yaml_text)
        self.assertTrue((self.tmp_root / "cases" / "customer_bot" / "smoke_001.yaml").is_file())
        self.assertTrue((self.tmp_root / "cases" / "customer_bot" / "tools.yaml").is_file())

        # 2. GET /api/agents 不泄露明文 Key
        st, listed = self._request("GET", "/api/agents")
        self.assertEqual(st, 200)
        self.assertNotIn(secret, json.dumps(listed))
        by_id = {a["id"]: a for a in listed["agents"]}
        self.assertIn("customer_bot", by_id)
        self.assertTrue(by_id["customer_bot"]["has_secret"])

        # 3. 热加载验证：不重启服务，直接出现在 /api/overview 和 /api/catalog
        st_ov, ov = self._request("GET", "/api/overview")
        self.assertEqual(st_ov, 200)
        self.assertIn("customer_bot", ov["targets"])
        self.assertIn("customer_bot", [s["id"] for s in ov["suites"]])

        st_cat, cat = self._request("GET", "/api/catalog")
        self.assertEqual(st_cat, 200)
        self.assertIn("customer_bot", cat["targets"])
        self.assertIn("customer_bot", [s["id"] for s in cat["suites"]])

        # 4. PATCH 留空 api_key 保留原密钥，并可切换 enabled 热卸载
        st_p, patched = self._request("PATCH", "/api/agents/customer_bot", {
            "name": "售后客服智能体",
            "api_key": "",
            "enabled": False,
        })
        self.assertEqual(st_p, 200)
        self.assertEqual(patched["agent"]["name"], "售后客服智能体")
        self.assertFalse(patched["agent"]["enabled"])
        self.assertTrue(patched["agent"]["has_secret"])
        self.assertEqual(self.registry.resolve_secret("customer_bot_key"), secret)

        # 停用后立即从 /api/overview 的 targets/suites 中移除
        st_ov2, ov2 = self._request("GET", "/api/overview")
        self.assertEqual(st_ov2, 200)
        self.assertNotIn("customer_bot", ov2["targets"])
        self.assertNotIn("customer_bot", [s["id"] for s in ov2["suites"]])

    def test_hot_reload_relabels_runs_without_restart(self) -> None:
        """/api/runs 与 SQLite traces 索引在热加载后立即更新历史运行的用例集归属（新增 / 停用 / 启用 / 删除）。"""
        run_id = "20261222_120000"
        run_dir = self.tmp_root / "results" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "traces.jsonl").write_text(
            json.dumps({
                "schema_version": "0.1",
                "run_id": run_id,
                "case_id": "hot_bot_smoke_001",
                "turn": 0,
                "adapter": "hot_bot",
                "model": "gpt-4.1-mini",
                "status": "ok",
                "latency_ms": 12.5,
                "tokens": {"prompt": 5, "completion": 2},
                "spans": [
                    {"span": "generate", "t_ms": 12.5, "text": "好的", "tokens_in": 5, "tokens_out": 2}
                ],
                "verdict": {"rule": "pass", "checks": []},
                "layer": None,
                "layer_reason": None,
                "meta": {},
            })
            + "\n",
            encoding="utf-8",
        )
        (run_dir / "summary.json").write_text(
            json.dumps({"run_id": run_id, "generated_at": "2026-12-22T12:00:00"}),
            encoding="utf-8",
        )

        def suite_of_run() -> str | None:
            st, data = self._request("GET", "/api/runs")
            self.assertEqual(st, 200)
            self.assertIn(run_id, [r["run_id"] for r in data["runs"]])
            return {r["run_id"]: r for r in data["runs"]}[run_id].get("suite")

        # 用例所属对象尚未注册：这次运行归不到任何用例集
        self.assertIsNone(suite_of_run())

        # 新增对象（脚手架生成的用例 id 与该运行一致）：不重启即归属到新对象名下
        st, _ = self._request("POST", "/api/agents", {
            "id": "hot_bot",
            "name": "热加载对象",
            "adapter_type": "http",
            "cases_dir": "cases/hot_bot",
            "http": {"base_url": "http://127.0.0.1:9/v1", "model": "gpt-4.1-mini"},
            "init_scaffold": True,
        })
        self.assertEqual(st, 201)
        self.assertEqual(suite_of_run(), "hot_bot")
        self.assertEqual(len(self.httpd.index_store.filter_traces(suite="hot_bot")), 1)

        # 停用：用例集立即卸载，归属回到未知；启用后恢复
        st, _ = self._request("PATCH", "/api/agents/hot_bot", {"enabled": False})
        self.assertEqual(st, 200)
        self.assertIsNone(suite_of_run())
        self.assertEqual(len(self.httpd.index_store.filter_traces(suite="hot_bot")), 0)
        st, _ = self._request("PATCH", "/api/agents/hot_bot", {"enabled": True})
        self.assertEqual(st, 200)
        self.assertEqual(suite_of_run(), "hot_bot")
        self.assertEqual(len(self.httpd.index_store.filter_traces(suite="hot_bot")), 1)

        # 删除注册配置（默认不清磁盘）：归属随之失效
        st, _ = self._request("DELETE", "/api/agents/hot_bot", {})
        self.assertEqual(st, 200)
        self.assertIsNone(suite_of_run())
        self.assertEqual(len(self.httpd.index_store.filter_traces(suite="hot_bot")), 0)
        self.assertTrue((self.tmp_root / "cases" / "hot_bot").is_dir())

    def _wait_job(self, job_id: str, timeout: float = 10.0) -> dict:
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st, data = self._request("GET", "/api/jobs")
            self.assertEqual(st, 200)
            for job in data["jobs"]:
                if job["job_id"] == job_id and job["status"] in ("completed", "failed", "cancelled"):
                    return job
            time.sleep(0.05)
        self.fail(f"job {job_id} did not finish within {timeout}s")

    def _write_replay_fixture(self, agent_id: str, question: str) -> None:
        """一条带 rubric 的用例 + 对应的 http 离线录制（rubric 让 LLM 裁判在无工具观测时也会介入）。"""
        cases_dir = self.tmp_root / "cases" / agent_id
        cases_dir.mkdir(parents=True, exist_ok=True)
        (cases_dir / "judge_probe_001.yaml").write_text(
            "id: judge_probe_001\n"
            "title: 裁判 Profile 联动探针\n"
            "dimension: functional_accuracy\n"
            "difficulty: easy\n"
            "source: golden\n"
            "tags: [judge_probe]\n"
            "input:\n"
            "  messages:\n"
            "    - role: user\n"
            f"      content: {question}\n"
            "expect:\n"
            "  mode: contains\n"
            "  rubric: 回答必须与工具观测一致\n",
            encoding="utf-8",
        )
        recordings_dir = self.tmp_root / "recordings" / agent_id
        recordings_dir.mkdir(parents=True, exist_ok=True)
        (recordings_dir / "judge_probe_001.json").write_text(
            json.dumps({
                "format": "agentlens-http-v1",
                "case_id": "judge_probe_001",
                "model": "gpt-4.1-mini",
                "request": {"model": "gpt-4.1-mini", "messages": []},
                "response": {
                    "id": "chatcmpl-probe",
                    "model": "gpt-4.1-mini",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": "今天的高数课在教一 301。"},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
                },
                "latency_ms": 8.0,
            }, ensure_ascii=False),
            encoding="utf-8",
        )

    def test_delete_results_removes_real_runs_produced_by_api_run(self) -> None:
        """delete_results 清理的是 /api/run 真实产出的运行目录，且只删属于该对象的运行。"""
        # 用例要先于注册存在：reload_suites() 在新增时读取用例目录
        self._write_replay_fixture("replay_bot", "帮我查一下今天的课表")
        st, _ = self._request("POST", "/api/agents", {
            "id": "replay_bot",
            "name": "离线回放对象",
            "adapter_type": "http",
            "cases_dir": "cases/replay_bot",
            "recordings_dir": "recordings/replay_bot",
            "capabilities": ["generate"],
            "http": {"base_url": "http://127.0.0.1:9/v1", "model": "gpt-4.1-mini"},
        })
        self.assertEqual(st, 201)

        # 两次真实运行：一次属于 replay_bot，一次属于内置桩对象（seed 套件，作为对照）
        st, job = self._request("POST", "/api/run", {"suite": "replay_bot", "llm_judge": False})
        self.assertEqual(st, 202, job)
        replay_job = self._wait_job(job["job_id"])
        self.assertEqual(replay_job["status"], "completed", replay_job)
        st, job = self._request("POST", "/api/run", {"suite": "seed", "llm_judge": False})
        self.assertEqual(st, 202, job)
        seed_job = self._wait_job(job["job_id"])
        self.assertEqual(seed_job["status"], "completed", seed_job)
        run_dirs = sorted(p.name for p in (self.tmp_root / "results").iterdir() if p.is_dir())
        self.assertEqual(run_dirs, sorted([replay_job["run_id"], seed_job["run_id"]]))
        adapters = {
            d.name: json.loads((d / "traces.jsonl").read_text(encoding="utf-8").splitlines()[0])["adapter"]
            for d in (self.tmp_root / "results").iterdir() if d.is_dir()
        }
        self.assertEqual(adapters[replay_job["run_id"]], "replay_bot")
        self.assertEqual(adapters[seed_job["run_id"]], "campus_copilot")

        # 不带 confirm_id：拒绝，运行目录原样保留
        st, bad = self._request("DELETE", "/api/agents/replay_bot", {"delete_results": True})
        self.assertEqual(st, 400)
        self.assertIn("confirm_id", bad["error"])
        self.assertEqual(
            sorted(p.name for p in (self.tmp_root / "results").iterdir() if p.is_dir()), run_dirs
        )

        # confirm_id 正确：只删属于 replay_bot 的那次运行，对照运行保留
        st, res = self._request(
            "DELETE", "/api/agents/replay_bot", {"confirm_id": "replay_bot", "delete_results": True}
        )
        self.assertEqual(st, 200, res)
        self.assertTrue(res["deleted"])
        self.assertEqual(res["deleted_results"], [replay_job["run_id"]])
        self.assertFalse((self.tmp_root / "results" / replay_job["run_id"]).exists())
        self.assertTrue((self.tmp_root / "results" / seed_job["run_id"]).is_dir())
        # 默认不勾选的磁盘路径保持不动
        self.assertTrue((self.tmp_root / "cases" / "replay_bot").is_dir())
        self.assertTrue((self.tmp_root / "recordings" / "replay_bot").is_dir())

    def test_web_run_uses_registry_judge_profile(self) -> None:
        """/api/run 按注册表配置的 judge_profile 裁判，与 CLI / MCP 一致：对象卡片上写的规则在 Web 端生效。"""
        import agentlens.judge.llm as judge_llm
        import os
        import agentlens.runner as runner

        judge_srv, judge_requests = _start_mock_judge()
        cache_dir = self.tmp_root / "judge-cache"
        config = judge_llm.JudgeConfig(
            api_key="sk-mock-judge", model="mock-judge",
            base_url=f"http://127.0.0.1:{judge_srv.server_address[1]}/v1",
        )

        def _run_and_traces() -> list[dict]:
            st, job = self._request("POST", "/api/run", {"suite": "judge_bot", "llm_judge": True})
            self.assertEqual(st, 202, job)
            job = self._wait_job(job["job_id"])
            self.assertEqual(job["status"], "completed", job)
            path = self.tmp_root / "results" / job["run_id"] / "traces.jsonl"
            return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        try:
            # 用例要先于注册存在：reload_suites() 在新增时读取用例目录
            self._write_replay_fixture("judge_bot", "judge_bot：今天的高数课在哪个教室")
            st, _ = self._request("POST", "/api/agents", {
                "id": "judge_bot",
                "name": "裁判联动对象",
                "adapter_type": "http",
                "cases_dir": "cases/judge_bot",
                "recordings_dir": "recordings/judge_bot",
                "capabilities": ["generate"],
                "judge_profile": "general",
                "http": {"base_url": "http://127.0.0.1:9/v1", "model": "gpt-4.1-mini"},
            })
            self.assertEqual(st, 201)
            # 卡片与 /api/catalog 都声明该对象用 general
            _, listed = self._request("GET", "/api/agents")
            self.assertEqual({a["id"]: a for a in listed["agents"]}["judge_bot"]["judge_profile"], "general")

            # 在线模式（未命中缓存才调用裁判）：裁判配置指向本地 mock，缓存目录指向临时目录，
            # 不触网、不写仓库 judgements/
            self.httpd.runtime_mode = "live"
            with (
                mock.patch.object(runner, "CACHE_DIR", cache_dir),
                mock.patch.object(judge_llm.JudgeConfig, "load", return_value=config),
            ):
                _run_and_traces()

            self.assertEqual(len(judge_requests), 1, "LLM 裁判应恰好被调用一次")
            self.assertIn("judge_bot：今天的高数课在哪个教室", judge_requests[0]["messages"][1]["content"])
            self.assertNotIn("时间上下文以材料中的", judge_requests[0]["messages"][1]["content"], "不应带上 campus 独有规则")
            (record,) = [json.loads(p.read_text(encoding="utf-8")) for p in cache_dir.glob("*.json")]
            self.assertEqual(record["profile"], "general")

            # 回到离线模式：按同一 profile 命中刚写入的缓存——不加载裁判配置、不联网、不降级
            self.httpd.runtime_mode = "offline"
            with (
                mock.patch.object(runner, "CACHE_DIR", cache_dir),
                mock.patch.object(
                    judge_llm.JudgeConfig, "load",
                    side_effect=AssertionError("离线模式不得加载裁判配置"),
                ),
            ):
                traces = _run_and_traces()
            self.assertEqual(len(judge_requests), 1)
            self.assertFalse(any(t["verdict"]["judge_degraded"] for t in traces))
        finally:
            self.httpd.runtime_mode = "offline"
            judge_srv.shutdown()
            judge_srv.server_close()

    def test_offline_run_judges_from_cache_only_and_never_calls_the_judge(self) -> None:
        """离线模式下 LLM 裁判只查缓存：不加载裁判配置、不联网，未命中只标记降级；在线模式未命中才调用。"""
        import agentlens.judge.llm as judge_llm
        import os
        import agentlens.runner as runner

        judge_srv, judge_requests = _start_mock_judge()
        cache_dir = self.tmp_root / "judge-cache"
        config = judge_llm.JudgeConfig(
            api_key="sk-mock-judge", model="mock-judge",
            base_url=f"http://127.0.0.1:{judge_srv.server_address[1]}/v1",
        )

        def _run_and_traces() -> tuple[dict, list[dict]]:
            st, job = self._request("POST", "/api/run", {"suite": "cache_bot", "llm_judge": True})
            self.assertEqual(st, 202, job)
            job = self._wait_job(job["job_id"])
            self.assertEqual(job["status"], "completed", job)
            lines = (self.tmp_root / "results" / job["run_id"] / "traces.jsonl").read_text(encoding="utf-8").splitlines()
            return job, [json.loads(line) for line in lines if line.strip()]

        try:
            self._write_replay_fixture("cache_bot", "cache_bot：今天的高数课在哪个教室")
            st, _ = self._request("POST", "/api/agents", {
                "id": "cache_bot",
                "name": "离线裁判探针",
                "adapter_type": "http",
                "cases_dir": "cases/cache_bot",
                "recordings_dir": "recordings/cache_bot",
                "capabilities": ["generate"],
                "judge_profile": "general",
                "http": {"base_url": "http://127.0.0.1:9/v1", "model": "gpt-4.1-mini"},
            })
            self.assertEqual(st, 201)

            # 离线模式（默认）+ 缓存为空：裁判配置一旦被加载就直接报错，证明「零联网」不靠运气
            with (
                mock.patch.object(runner, "CACHE_DIR", cache_dir),
                mock.patch.object(
                    judge_llm.JudgeConfig, "load",
                    side_effect=AssertionError("离线模式不得加载裁判配置"),
                ),
            ):
                job, traces = _run_and_traces()
                # 按需裁判（追踪详情）在离线模式下同样不加载配置
                st, _ = self._request("GET", f"/api/trace?run={job['run_id']}&case={traces[0]['case_id']}")
                self.assertEqual(st, 200)
            self.assertEqual(judge_requests, [])
            self.assertEqual(list(cache_dir.glob("*.json")), [])
            self.assertTrue(traces and all(t["verdict"]["judge_degraded"] for t in traces))

            # 在线模式：未命中缓存才调用裁判模型，并写出缓存
            self.httpd.runtime_mode = "live"
            with (
                mock.patch.object(runner, "CACHE_DIR", cache_dir),
                mock.patch.object(judge_llm.JudgeConfig, "load", return_value=config),
            ):
                _, traces = _run_and_traces()
            self.assertEqual(len(judge_requests), 1)
            self.assertEqual(len(list(cache_dir.glob("*.json"))), 1)
            self.assertFalse(any(t["verdict"]["judge_degraded"] for t in traces))

            # 回到离线模式：命中刚写入的缓存，既不联网也不降级
            self.httpd.runtime_mode = "offline"
            with (
                mock.patch.object(runner, "CACHE_DIR", cache_dir),
                mock.patch.object(
                    judge_llm.JudgeConfig, "load",
                    side_effect=AssertionError("离线模式不得加载裁判配置"),
                ),
            ):
                _, traces = _run_and_traces()
            self.assertEqual(len(judge_requests), 1)
            self.assertFalse(any(t["verdict"]["judge_degraded"] for t in traces))
        finally:
            self.httpd.runtime_mode = "offline"
            judge_srv.shutdown()
            judge_srv.server_close()

    def test_broken_config_file_never_breaks_startup_or_listing(self) -> None:
        """手改坏的 agents/*.yaml：服务照常启动与热加载；列表接口返回 200 并在 errors 里报告。"""
        broken = self.tmp_root / "agents" / "broken_bot.yaml"
        broken.write_text("id: broken_bot\nname: [unclosed\n", encoding="utf-8")

        # 启动路径（以注册表热加载构造服务端）不受影响，坏文件对应的对象只是缺席
        second = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0), None,
            loops_dir=self.tmp_root / "reviews" / "loops-startup",
            judge_env=self.tmp_root / ".env.judge", agent_env=self.tmp_root / ".env.agent",
            auth_db=self.tmp_root / "auth-startup.db", index_db=self.tmp_root / "index-startup.db",
            registry=self.registry,
        )
        try:
            self.assertNotIn("broken_bot", second.suites)
            self.assertEqual([e["file"] for e in second.registry_errors], ["broken_bot.yaml"])
        finally:
            second.server_close()

        # 任意一次增删改都会触发热加载：同样不受影响
        self._write_replay_fixture("probe_bot", "probe_bot：你好")
        st, _ = self._request("POST", "/api/agents", {
            "id": "probe_bot",
            "name": "热加载探针",
            "adapter_type": "http",
            "cases_dir": "cases/probe_bot",
            "recordings_dir": "recordings/probe_bot",
            "capabilities": ["generate"],
            "http": {"base_url": "http://127.0.0.1:9/v1", "model": "gpt-4.1-mini"},
        })
        self.assertEqual(st, 201)
        self.assertNotIn("broken_bot", self.httpd.suites)
        self.assertEqual([e["file"] for e in self.httpd.registry_errors], ["broken_bot.yaml"])

        st, listed = self._request("GET", "/api/agents")
        self.assertEqual(st, 200)
        self.assertEqual([e["file"] for e in listed["errors"]], ["broken_bot.yaml"])
        self.assertIn("broken_bot.yaml", listed["errors"][0]["message"])
        agent_ids = [a["id"] for a in listed["agents"]]
        self.assertNotIn("broken_bot", agent_ids)
        self.assertIn("probe_bot", agent_ids)
        st, _ = self._request("GET", "/api/overview")
        self.assertEqual(st, 200)

        # 修好文件后：错误消失，对象出现
        broken.write_text(
            "id: broken_bot\nname: 修好了\nadapter_type: otel\ncases_dir: cases/campus_copilot\n",
            encoding="utf-8",
        )
        st, listed = self._request("GET", "/api/agents")
        self.assertEqual(st, 200)
        self.assertEqual(listed["errors"], [])
        self.assertIn("broken_bot", [a["id"] for a in listed["agents"]])

    def test_protected_delete_blocked_and_safe_cleanup(self) -> None:
        # protected 对象禁删
        st, data = self._request("DELETE", "/api/agents/campus_copilot", {})
        self.assertEqual(st, 400)
        self.assertIn("禁止删除", data["error"])

        # 创建可删对象 + 伪造录制与历史运行
        st_c, _ = self._request("POST", "/api/agents", {
            "id": "otel_demo",
            "name": "OTel 演示",
            "adapter_type": "otel",
            "cases_dir": "cases/otel_demo",
            "recordings_dir": "recordings/otel/otel_demo",
            "init_scaffold": True,
        })
        self.assertEqual(st_c, 201)
        rec_dir = self.tmp_root / "recordings" / "otel" / "otel_demo"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "otel_demo_smoke_001.json").write_text("{}", encoding="utf-8")

        run_dir = self.tmp_root / "results" / "20261218_000001"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "summary.json").write_text(json.dumps({"adapter": "otel_demo"}), encoding="utf-8")
        (run_dir / "traces.jsonl").write_text(
            json.dumps({"adapter": "otel_demo", "case_id": "otel_demo_smoke_001"}) + "\n",
            encoding="utf-8",
        )

        # 勾选清理但 confirm_id 不匹配 -> 400 且未删除文件
        st_bad, bad = self._request("DELETE", "/api/agents/otel_demo", {
            "confirm_id": "wrong_id",
            "delete_cases": True,
            "delete_recordings": True,
            "delete_results": True,
        })
        self.assertEqual(st_bad, 400)
        self.assertIn("confirm_id", bad["error"])
        self.assertTrue((self.tmp_root / "agents" / "otel_demo.yaml").is_file())
        self.assertTrue((self.tmp_root / "cases" / "otel_demo").is_dir())
        self.assertTrue(rec_dir.is_dir())
        self.assertTrue(run_dir.is_dir())

        # confirm_id 匹配 -> 成功删除配置 + 三个目录，并热重载移除
        st_ok, ok = self._request("DELETE", "/api/agents/otel_demo", {
            "confirm_id": "otel_demo",
            "delete_cases": True,
            "delete_recordings": True,
            "delete_results": True,
        })
        self.assertEqual(st_ok, 200)
        self.assertTrue(ok["deleted"])
        self.assertEqual(ok["deleted_results"], ["20261218_000001"])
        self.assertFalse((self.tmp_root / "agents" / "otel_demo.yaml").exists())
        self.assertFalse((self.tmp_root / "cases" / "otel_demo").exists())
        self.assertFalse(rec_dir.exists())
        self.assertFalse(run_dir.exists())

        _, ov = self._request("GET", "/api/overview")
        self.assertNotIn("otel_demo", ov["targets"])

    def test_agents_test_endpoint_http_and_agent_id(self) -> None:
        mock_srv = HTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
        mock_port = mock_srv.server_address[1]
        t = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        t.start()
        try:
            base_url = f"http://127.0.0.1:{mock_port}/v1"
            # 1. 临时 HTTP 配置 + 正确 Key 连通性测试
            st, res = self._request("POST", "/api/agents/test", {
                "http": {"base_url": base_url, "model": "mock-gpt"},
                "api_key": _MockOpenAIHandler.expected_key,
            })
            self.assertEqual(st, 200)
            self.assertTrue(res["ok"])
            self.assertIn("latency_ms", res)

            # 2. 错误 Key 返回 ok=False
            st_bad, res_bad = self._request("POST", "/api/agents/test", {
                "http": {"base_url": base_url, "model": "mock-gpt"},
                "api_key": "sk-wrong-key",
            })
            self.assertEqual(st_bad, 200)
            self.assertFalse(res_bad["ok"])

            # 3. 按已注册 agent_id 测试（builtin 与 http）
            st_bi, res_bi = self._request("POST", "/api/agents/test", {"agent_id": "campus_copilot"})
            self.assertEqual(st_bi, 200)
            self.assertTrue(res_bi["ok"])
            self.assertEqual(res_bi["cases_count"], 1)

            st_cr, _ = self._request("POST", "/api/agents", {
                "id": "live_http",
                "name": "在线 HTTP 助手",
                "adapter_type": "http",
                "cases_dir": "cases/live_http",
                "http": {"base_url": base_url, "model": "mock-gpt"},
                "api_key": _MockOpenAIHandler.expected_key,
                "init_scaffold": True,
            })
            self.assertEqual(st_cr, 201)

            st_ag, res_ag = self._request("POST", "/api/agents/test", {"agent_id": "live_http"})
            self.assertEqual(st_ag, 200)
            self.assertTrue(res_ag["ok"])
            self.assertEqual(res_ag["cases_count"], 1)
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()
            t.join(timeout=2)

    def test_live_mode_end_to_end_with_local_mock_endpoints(self) -> None:
        """在线模式全链路验证：切换 live + 配裁判 -> 连通性探活 -> 实时录制被测端点 -> 实时 LLM 裁判 -> 切回 offline。"""
        import os
        import agentlens.runner as runner

        agent_requests: list[dict] = []

        class _LiveAgentHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                agent_requests.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": json.loads((self.rfile.read(length) if length else b"{}").decode("utf-8")),
                })
                body = json.dumps({
                    "id": "chatcmpl-live-agent",
                    "model": "mock-live-agent",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": "今天的高数课在教一 301。"},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 9, "completion_tokens": 8, "total_tokens": 17},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        agent_srv = HTTPServer(("127.0.0.1", 0), _LiveAgentHandler)
        agent_thread = threading.Thread(target=agent_srv.serve_forever, daemon=True)
        agent_thread.start()
        judge_srv, judge_requests = _start_mock_judge()

        agent_base = f"http://127.0.0.1:{agent_srv.server_address[1]}/v1"
        judge_base = f"http://127.0.0.1:{judge_srv.server_address[1]}/v1"
        cache_dir = self.tmp_root / "live-judge-cache"
        orig_env = {k: os.environ.get(k) for k in (
            "AGENTLENS_JUDGE_API_KEY", "AGENTLENS_JUDGE_MODEL", "AGENTLENS_JUDGE_BASE_URL",
        )}
        try:
            # 1) 切到在线模式并配置本地 mock 裁判（写入临时 .env.judge，不碰仓库）
            st, cfg = self._request("POST", "/api/settings", {
                "mode": "live",
                "judge": {
                    "api_key": "sk-mock-live-judge",
                    "model": "mock-judge",
                    "base_url": judge_base,
                },
            })
            self.assertEqual(st, 200, cfg)
            self.assertEqual(cfg["mode"], "live")
            self.assertTrue(cfg["judge"]["configured"])

            # 2) 在线模式裁判连通性探活
            st, probe = self._request("POST", "/api/settings/test", {"target": "judge"})
            self.assertEqual(st, 200, probe)
            self.assertTrue(probe["ok"], probe)

            # 3) 仅写用例、不写任何预录制文件，注册 HTTP 被测对象指向本地 mock 端点
            cases_dir = self.tmp_root / "cases" / "live_e2e"
            cases_dir.mkdir(parents=True, exist_ok=True)
            (cases_dir / "live_001.yaml").write_text(
                "id: live_001\n"
                "title: 在线全链路探针\n"
                "dimension: functional_accuracy\n"
                "difficulty: easy\n"
                "source: golden\n"
                "tags: [live_e2e]\n"
                "input:\n"
                "  messages:\n"
                "    - role: user\n"
                "      content: 今天的高数课在哪个教室\n"
                "expect:\n"
                "  mode: contains\n"
                "  answer_contains: [教一 301]\n"
                "  rubric: 必须准确回答教室位置\n",
                encoding="utf-8",
            )
            st, _ = self._request("POST", "/api/agents", {
                "id": "live_e2e",
                "name": "在线全链路助手",
                "adapter_type": "http",
                "cases_dir": "cases/live_e2e",
                "recordings_dir": "recordings/live_e2e",
                "capabilities": ["generate"],
                "judge_profile": "general",
                "http": {"base_url": agent_base, "model": "mock-live-agent"},
                "api_key": "sk-mock-live-agent",
            })
            self.assertEqual(st, 201)

            # 4) 在线模式触发 record=True + llm_judge=True 运行
            judge_before = len(judge_requests)
            with mock.patch.object(runner, "CACHE_DIR", cache_dir):
                st, job = self._request("POST", "/api/run", {
                    "suite": "live_e2e",
                    "record": True,
                    "llm_judge": True,
                })
                self.assertEqual(st, 202, job)
                self.assertEqual(job["mode"], "live")
                self.assertTrue(job["record"])
                done = self._wait_job(job["job_id"])
            self.assertEqual(done["status"], "completed", done)

            # 5) 核实：真实命中本地 mock 被测端点并落盘录制 + 真实命中本地 mock 裁判并给出通过结论
            self.assertEqual(len(agent_requests), 1)
            self.assertEqual(agent_requests[0]["auth"], "Bearer sk-mock-live-agent")
            self.assertTrue((self.tmp_root / "recordings" / "live_e2e" / "live_001.json").is_file())
            self.assertEqual(len(judge_requests) - judge_before, 1)

            traces_path = self.tmp_root / "results" / done["run_id"] / "traces.jsonl"
            traces = [json.loads(line) for line in traces_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(traces), 1)
            self.assertEqual(traces[0]["verdict"]["rule"], "pass")
            self.assertFalse(traces[0]["verdict"]["judge_degraded"])

            _, runs_data = self._request("GET", "/api/runs")
            by_id = {r["run_id"]: r for r in runs_data["runs"]}
            self.assertIn(done["run_id"], by_id)
            self.assertEqual(by_id[done["run_id"]]["suite"], "live_e2e")

            # 6) 切回离线模式
            st, cfg_off = self._request("POST", "/api/settings", {"mode": "offline"})
            self.assertEqual(st, 200)
            self.assertEqual(cfg_off["mode"], "offline")
        finally:
            self.httpd.runtime_mode = "offline"
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            agent_srv.shutdown()
            agent_srv.server_close()
            agent_thread.join(timeout=2)
            judge_srv.shutdown()
            judge_srv.server_close()


if __name__ == "__main__":
    unittest.main()
