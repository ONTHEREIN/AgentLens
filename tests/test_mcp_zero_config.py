"""AgentLens MCP 零配置接入（Streamable HTTP / 一键安装 / Web 管理 API / CLI）测试。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import io
import json
import os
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
from agentlens.mcp_server import is_allowed_mcp_origin  # noqa: E402
from web_demo import server as web_server  # noqa: E402


class McpSetupUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.proj = Path(self._tmp.name) / "project"
        self.home.mkdir(parents=True)
        self.proj.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_json_client_install_preserves_existing_servers_and_uninstalls(self) -> None:
        cfg_path = self.home / ".cursor" / "mcp.json"
        cfg_path.parent.mkdir(parents=True)
        cfg_path.write_text(
            json.dumps({"mcpServers": {"other": {"url": "http://127.0.0.1:9999/mcp"}}, "extra": True}),
            encoding="utf-8",
        )

        res = mcp_setup.install_client(
            "cursor",
            transport="http",
            http_url="http://127.0.0.1:8765/mcp",
            root=self.proj,
            home=self.home,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["transport"], "http")
        self.assertFalse(res["replaced"])

        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertTrue(saved["extra"])
        self.assertIn("other", saved["mcpServers"])
        self.assertEqual(saved["mcpServers"]["agentlens"], {"url": "http://127.0.0.1:8765/mcp"})

        # 再次写入为幂等替换
        res2 = mcp_setup.install_client(
            "cursor",
            transport="http",
            http_url="http://127.0.0.1:8765/mcp",
            root=self.proj,
            home=self.home,
        )
        self.assertTrue(res2["replaced"])

        # 卸载仅移除 agentlens，保留 other
        un = mcp_setup.uninstall_client("cursor", root=self.proj, home=self.home)
        self.assertTrue(un["removed"])
        after = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("agentlens", after["mcpServers"])
        self.assertIn("other", after["mcpServers"])

    def test_claude_code_project_scope_and_antigravity_server_url(self) -> None:
        res_cc = mcp_setup.install_client(
            "claude-code",
            transport="http",
            http_url="http://127.0.0.1:8765/mcp",
            scope="project",
            root=self.proj,
            home=self.home,
        )
        self.assertEqual(Path(res_cc["config_path"]), self.proj.resolve() / ".mcp.json")
        cc_data = json.loads((self.proj / ".mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(
            cc_data["mcpServers"]["agentlens"],
            {"type": "http", "url": "http://127.0.0.1:8765/mcp"},
        )

        res_ag = mcp_setup.install_client(
            "antigravity",
            transport="http",
            http_url="http://127.0.0.1:8765/mcp",
            root=self.proj,
            home=self.home,
        )
        ag_data = json.loads(Path(res_ag["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(
            ag_data["mcpServers"]["agentlens"],
            {"serverUrl": "http://127.0.0.1:8765/mcp"},
        )

    def test_claude_desktop_falls_back_to_stdio(self) -> None:
        res = mcp_setup.install_client(
            "claude-desktop",
            transport="http",
            http_url="http://127.0.0.1:8765/mcp",
            root=self.proj,
            home=self.home,
        )
        self.assertEqual(res["transport"], "stdio")
        self.assertIn("command", res["entry"])
        self.assertIn("--root", res["entry"]["args"])

    def test_codex_toml_merge_update_and_uninstall(self) -> None:
        codex_cfg = self.home / ".codex" / "config.toml"
        codex_cfg.parent.mkdir(parents=True)
        codex_cfg.write_text(
            'model = "gpt-5"\n\n[mcp_servers.other]\nurl = "http://127.0.0.1:1234/mcp"\n',
            encoding="utf-8",
        )

        res = mcp_setup.install_client(
            "codex",
            transport="http",
            http_url="http://127.0.0.1:8765/mcp",
            token="secret-token",
            root=self.proj,
            home=self.home,
        )
        self.assertTrue(res["ok"])
        content = codex_cfg.read_text(encoding="utf-8")
        self.assertIn('model = "gpt-5"', content)
        self.assertIn("[mcp_servers.other]", content)
        self.assertIn("[mcp_servers.agentlens]", content)
        self.assertIn('url = "http://127.0.0.1:8765/mcp"', content)
        self.assertIn("[mcp_servers.agentlens.http_headers]", content)

        # detect_clients 识别已安装且最新
        detected = {
            c["id"]: c
            for c in mcp_setup.detect_clients(
                http_url="http://127.0.0.1:8765/mcp",
                root=self.proj,
                home=self.home,
                transport="http",
            )
        }
        self.assertTrue(detected["codex"]["installed"])
        self.assertTrue(detected["codex"]["up_to_date"])

        # 卸载保留其他 section
        un = mcp_setup.uninstall_client("codex", root=self.proj, home=self.home)
        self.assertTrue(un["removed"])
        after = codex_cfg.read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.other]", after)
        self.assertNotIn("[mcp_servers.agentlens]", after)
        self.assertNotIn("[mcp_servers.agentlens.http_headers]", after)

    def test_origin_check(self) -> None:
        self.assertTrue(is_allowed_mcp_origin(None))
        self.assertTrue(is_allowed_mcp_origin("http://127.0.0.1:8765"))
        self.assertTrue(is_allowed_mcp_origin("http://localhost:3000"))
        self.assertTrue(is_allowed_mcp_origin("tauri://localhost"))
        self.assertFalse(is_allowed_mcp_origin("https://evil.example.com"))


class StreamableHttpAndWebApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_token = os.environ.get("AGENTLENS_MCP_TOKEN")
        os.environ.pop("AGENTLENS_MCP_TOKEN", None)
        self._tmp = tempfile.TemporaryDirectory()
        self.fake_home = Path(self._tmp.name) / "home"
        (self.fake_home / ".cursor").mkdir(parents=True)
        self.auth_db = Path(self._tmp.name) / "auth.db"
        self.index_db = Path(self._tmp.name) / "index.db"
        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            auth_db=self.auth_db,
            index_db=self.index_db,
            mcp_home=self.fake_home,
            judge_env=Path(self._tmp.name) / ".env.judge",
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

    def _raw(
        self,
        method: str,
        path: str,
        body: object | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            payload = b""
            if body is not None:
                payload = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload if body is not None else None, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.read(), resp.headers
        finally:
            conn.close()

    def _register_admin(self) -> str:
        st, _, hdrs = self._raw(
            "POST",
            "/api/auth/register",
            {"username": "admin", "display_name": "管理员", "password": "AdminPassword123"},
        )
        self.assertEqual(st, 200)
        for hdr in hdrs.get_all("Set-Cookie") or []:
            jar = SimpleCookie()
            jar.load(hdr)
            if "al_session" in jar and jar["al_session"].value:
                return f"al_session={jar['al_session'].value}"
        self.fail("未获取到管理员 Cookie")

    def test_streamable_http_full_lifecycle(self) -> None:
        # 1. initialize（无需登录 Cookie，零配置直连）
        st, raw, hdrs = self._raw(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
            },
        )
        self.assertEqual(st, 200)
        sid = hdrs.get("Mcp-Session-Id")
        self.assertTrue(sid)
        body = json.loads(raw.decode("utf-8"))
        self.assertEqual(body["result"]["serverInfo"]["name"], "agentlens")

        # 2. notification 返回 202 空体
        st, raw, _ = self._raw(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st, 202)
        self.assertEqual(raw, b"")

        # 3. tools/list
        st, raw, _ = self._raw(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st, 200)
        tools = json.loads(raw.decode("utf-8"))["result"]["tools"]
        self.assertEqual(len(tools), 14)

        # 4. tools/call（调用 agentlens_manage_agent list）
        st, raw, _ = self._raw(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "agentlens_manage_agent", "arguments": {"action": "list"}},
            },
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(st, 200)
        call_res = json.loads(raw.decode("utf-8"))["result"]
        self.assertFalse(call_res["isError"])
        parsed_inner = json.loads(call_res["content"][0]["text"])
        self.assertIn("agents", parsed_inner)

        # 5. batch 请求
        st, raw, _ = self._raw(
            "POST",
            "/mcp",
            [
                {"jsonrpc": "2.0", "id": 10, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 11, "method": "ping"},
            ],
        )
        self.assertEqual(st, 200)
        batch = json.loads(raw.decode("utf-8"))
        self.assertEqual([item["id"] for item in batch], [10, 11])

        # 6. GET /mcp -> 405，DELETE /mcp -> 200
        st, _, _ = self._raw("GET", "/mcp")
        self.assertEqual(st, 405)
        st, _, _ = self._raw("DELETE", "/mcp", headers={"Mcp-Session-Id": sid})
        self.assertEqual(st, 200)

    def test_streamable_http_origin_and_optional_bearer_token(self) -> None:
        st, _, _ = self._raw(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Origin": "https://attacker.invalid"},
        )
        self.assertEqual(st, 403)

        os.environ["AGENTLENS_MCP_TOKEN"] = "top-secret"
        st, _, _ = self._raw("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(st, 401)
        st, _, _ = self._raw(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer top-secret"},
        )
        self.assertEqual(st, 200)

    def test_web_mcp_management_apis(self) -> None:
        # 未登录拒绝
        st, _, _ = self._raw("GET", "/api/mcp/status")
        self.assertEqual(st, 401)

        # 管理员查询状态
        st, raw, _ = self._raw("GET", "/api/mcp/status", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        status = json.loads(raw.decode("utf-8"))
        self.assertEqual(status["tools_count"], 14)
        self.assertTrue(status["http_url"].endswith("/mcp"))

        # 自检
        st, raw, _ = self._raw("POST", "/api/mcp/test", {}, headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])

        # 一键接入 all（只命中了预先建好目录的 cursor）
        st, raw, _ = self._raw(
            "POST",
            "/api/mcp/install",
            {"client": "all", "transport": "http"},
            headers={"Cookie": self.admin_cookie},
        )
        self.assertEqual(st, 200)
        res = json.loads(raw.decode("utf-8"))
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["installed"][0]["client"], "cursor")
        self.assertTrue((self.fake_home / ".cursor" / "mcp.json").is_file())

        # 移除
        st, raw, _ = self._raw(
            "POST",
            "/api/mcp/uninstall",
            {"client": "cursor"},
            headers={"Cookie": self.admin_cookie},
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["removed"])

    def test_cli_mcp_install_status_uninstall(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "mcp",
                "install",
                "cursor",
                "--home",
                str(self.fake_home),
                "--url",
                "http://127.0.0.1:8765/mcp",
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["client"], "cursor")

        proc2 = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "mcp",
                "status",
                "--home",
                str(self.fake_home),
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc2.returncode, 0, msg=proc2.stderr)
        st_out = json.loads(proc2.stdout)
        cursor_row = next(c for c in st_out["clients"] if c["id"] == "cursor")
        self.assertTrue(cursor_row["installed"])
        self.assertTrue(cursor_row["up_to_date"])


if __name__ == "__main__":
    unittest.main()
