"""web_demo /api/settings 接口测试（离线/在线模式切换与 API 配置读写）。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web_demo import server as web_server  # noqa: E402

ENV_KEYS = (
    "AGENTLENS_JUDGE_API_KEY",
    "AGENTLENS_JUDGE_MODEL",
    "AGENTLENS_JUDGE_BASE_URL",
    "AGENTLENS_JUDGE_PROTOCOL",
)


class SettingsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.judge_env = Path(self._tmp.name) / ".env.judge"
        self.auth_db = Path(self._tmp.name) / "auth.db"
        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            judge_env=self.judge_env,
            auth_db=self.auth_db,
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        self.admin_cookie = self._register_admin()

    def _extract_cookie(self, headers: http.client.HTTPMessage) -> str | None:
        for hdr in headers.get_all("Set-Cookie") or []:
            jar = SimpleCookie()
            jar.load(hdr)
            if "al_session" in jar and jar["al_session"].value:
                return f"al_session={jar['al_session'].value}"
        return None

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

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._tmp.cleanup()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _request_raw(
        self, method: str, path: str, body: dict | None = None, *, cookie: str | None = None,
    ) -> tuple[int, dict, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {}
            active_cookie = self.admin_cookie if cookie is None else cookie
            if active_cookie:
                headers["Cookie"] = active_cookie
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status, data, resp.headers
        finally:
            conn.close()

    def _request(
        self, method: str, path: str, body: dict | None = None, *, cookie: str | None = None,
    ) -> tuple[int, dict]:
        st, data, _ = self._request_raw(method, path, body, cookie=cookie)
        return st, data

    def test_defaults_to_offline_and_unconfigured(self) -> None:
        status, data = self._request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(data["mode"], "offline")
        self.assertFalse(data["judge"]["configured"])
        self.assertNotIn("agent", data)
        cat_status, cat = self._request("GET", "/api/catalog")
        self.assertEqual(cat_status, 200)
        self.assertEqual(cat["mode"], "offline")

    def test_save_api_config_masks_key_and_preserves_on_blank(self) -> None:
        status, data = self._request("POST", "/api/settings", {
            "mode": "live",
            "judge": {
                "base_url": "https://api.example.com/v1",
                "model": "deepseek-chat",
                "api_key": "sk-secret-1234567890abcd",
            },
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["mode"], "live")
        self.assertTrue(data["judge"]["configured"])
        self.assertEqual(data["judge"]["key_hint"], "sk-••••abcd")
        self.assertNotIn("sk-secret-1234567890abcd", json.dumps(data))

        # 留空 api_key 更新模型时应保留原密钥
        status2, data2 = self._request("POST", "/api/settings", {
            "mode": "offline",
            "judge": {
                "base_url": "https://api.example.com/v1",
                "model": "gpt-4o-mini",
                "api_key": "",
            },
        })
        self.assertEqual(status2, 200)
        self.assertEqual(data2["mode"], "offline")
        self.assertTrue(data2["judge"]["has_key"])
        self.assertEqual(data2["judge"]["key_hint"], "sk-••••abcd")
        self.assertEqual(data2["judge"]["model"], "gpt-4o-mini")

    def test_rejects_invalid_mode_and_base_url(self) -> None:
        status, _ = self._request("POST", "/api/settings", {"mode": "invalid"})
        self.assertEqual(status, 400)
        status2, _ = self._request("POST", "/api/settings", {
            "judge": {"base_url": "ftp://bad.example.com", "model": "x"},
        })
        self.assertEqual(status2, 400)
        status3, _ = self._request("POST", "/api/settings/test", {"target": "agent"})
        self.assertEqual(status3, 400)

    def test_non_admin_gets_403_on_settings(self) -> None:
        # Unauthenticated gets 401
        st_unauth, _ = self._request("GET", "/api/settings", cookie="")
        self.assertEqual(st_unauth, 401)

        # Register and approve a reviewer
        st_reg, reg_data = self._request(
            "POST",
            "/api/auth/register",
            {"username": "rev1", "display_name": "评审员", "password": "RevPassword123"},
            cookie="",
        )
        self.assertEqual(st_reg, 200)
        rev_id = reg_data["user"]["id"]
        st_app, _ = self._request("POST", f"/api/users/{rev_id}/approve", {"role": "reviewer"})
        self.assertEqual(st_app, 200)

        st_login, _, hdrs = self._request_raw(
            "POST",
            "/api/auth/login",
            {"username": "rev1", "password": "RevPassword123"},
            cookie="",
        )
        self.assertEqual(st_login, 200)
        rev_cookie = self._extract_cookie(hdrs)
        self.assertIsNotNone(rev_cookie)

        st_get, _ = self._request("GET", "/api/settings", cookie=rev_cookie)
        self.assertEqual(st_get, 403)
        st_post, _ = self._request("POST", "/api/settings", {"mode": "live"}, cookie=rev_cookie)
        self.assertEqual(st_post, 403)
        st_test, _ = self._request("POST", "/api/settings/test", {"target": "judge"}, cookie=rev_cookie)
        self.assertEqual(st_test, 403)
        st_models, _ = self._request("POST", "/api/settings/models", {"target": "judge"}, cookie=rev_cookie)
        self.assertEqual(st_models, 403)

    def test_protocol_persistence_and_fetch_models(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received_headers: list[dict[str, str]] = []

        class _MockProvider(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                received_headers.append({k.lower(): v for k, v in self.headers.items()})
                if self.path.endswith("/models"):
                    body = json.dumps({
                        "data": [{"id": "claude-sonnet-4"}, {"id": "gpt-4.1-mini"}],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        mock_srv = HTTPServer(("127.0.0.1", 0), _MockProvider)
        mock_port = mock_srv.server_address[1]
        t = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        t.start()
        try:
            # 1. 保存 anthropic 协议并校验持久化
            st, data = self._request("POST", "/api/settings", {
                "judge": {
                    "base_url": f"http://127.0.0.1:{mock_port}/v1",
                    "model": "claude-sonnet-4",
                    "protocol": "anthropic",
                    "api_key": "sk-ant-test-key",
                },
            })
            self.assertEqual(st, 200)
            self.assertEqual(data["judge"]["protocol"], "anthropic")

            # 2. 非法协议返回 400
            st_bad, _ = self._request("POST", "/api/settings", {
                "judge": {"protocol": "invalid-proto"},
            })
            self.assertEqual(st_bad, 400)

            # 3. 拉取模型（复用已保存的 key，且按 anthropic 协议发送 x-api-key + anthropic-version）
            st_m, res_m = self._request("POST", "/api/settings/models", {
                "target": "judge",
                "base_url": f"http://127.0.0.1:{mock_port}/v1",
                "protocol": "anthropic",
            })
            self.assertEqual(st_m, 200)
            self.assertTrue(res_m["ok"])
            self.assertEqual(res_m["models"], ["claude-sonnet-4", "gpt-4.1-mini"])
            self.assertEqual(received_headers[-1].get("x-api-key"), "sk-ant-test-key")
            self.assertEqual(received_headers[-1].get("anthropic-version"), "2023-06-01")

            # 4. 切换 response 协议测试连接（使用 Authorization: Bearer）
            st_t, res_t = self._request("POST", "/api/settings/test", {
                "target": "judge",
                "base_url": f"http://127.0.0.1:{mock_port}/v1",
                "protocol": "response",
            })
            self.assertEqual(st_t, 200)
            self.assertTrue(res_t["ok"])
            self.assertEqual(received_headers[-1].get("authorization"), "Bearer sk-ant-test-key")
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
