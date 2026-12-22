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
    "AGENT_LLM_API_KEY",
    "AGENT_LLM_MODEL",
    "AGENT_LLM_BASE_URL",
)


class SettingsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.judge_env = Path(self._tmp.name) / ".env.judge"
        self.agent_env = Path(self._tmp.name) / ".env.agent"
        self.auth_db = Path(self._tmp.name) / "auth.db"
        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            judge_env=self.judge_env,
            agent_env=self.agent_env,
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
        self.assertFalse(data["agent"]["configured"])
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
            "agent": {"base_url": "ftp://bad.example.com", "model": "x"},
        })
        self.assertEqual(status2, 400)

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


if __name__ == "__main__":
    unittest.main()
