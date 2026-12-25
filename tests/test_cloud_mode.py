"""AgentLens 云端部署模式（安全收敛、SSRF 防护、登录限流、环境变量初始化）测试。"""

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
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.auth import AuthStore  # noqa: E402
from agentlens.cloud import (  # noqa: E402
    LoginRateLimiter,
    SSRFError,
    bootstrap_admin_from_env,
    resolve_deploy_mode,
    validate_outbound_url,
)
from agentlens.mcp_server import is_allowed_mcp_origin  # noqa: E402
from web_demo import server as web_server  # noqa: E402


class CloudHelpersUnitTest(unittest.TestCase):
    def test_resolve_deploy_mode(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTLENS_DEPLOY_MODE", None)
            self.assertEqual(resolve_deploy_mode(), "local")
            self.assertEqual(resolve_deploy_mode(True), "cloud")
            self.assertEqual(resolve_deploy_mode(False), "local")
        with patch.dict(os.environ, {"AGENTLENS_DEPLOY_MODE": "cloud"}):
            self.assertEqual(resolve_deploy_mode(), "cloud")
            self.assertEqual(resolve_deploy_mode(False), "local")

    def test_ssrf_guard_blocks_private_and_metadata_targets(self) -> None:
        blocked = [
            "http://127.0.0.1:8000/v1",
            "http://localhost:8765/api",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/chat",
            "http://172.16.0.1/chat",
            "http://192.168.1.10/chat",
            "http://[::1]:8080/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "ftp://example.com/file",
        ]
        for url in blocked:
            with self.subTest(url=url):
                with self.assertRaises(SSRFError):
                    validate_outbound_url(url, allow_private=False)

        # allow_private=True 时放行回环与私网，但仍校验协议
        validate_outbound_url("http://127.0.0.1:8000/v1", allow_private=True)
        with self.assertRaises(SSRFError):
            validate_outbound_url("file:///etc/passwd", allow_private=True)

        # 公网 IP 允许通过
        validate_outbound_url("https://93.184.216.34/v1/models", allow_private=False)

    def test_login_rate_limiter_blocks_and_resets(self) -> None:
        limiter = LoginRateLimiter(max_attempts=3, window_seconds=60)
        key = "1.2.3.4|admin"
        for _ in range(3):
            ok, retry = limiter.check(key)
            self.assertTrue(ok)
            self.assertEqual(retry, 0)
            limiter.record_failure(key)

        ok, retry = limiter.check(key)
        self.assertFalse(ok)
        self.assertGreaterEqual(retry, 1)

        limiter.reset(key)
        ok, _ = limiter.check(key)
        self.assertTrue(ok)

    def test_bootstrap_admin_from_env_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = AuthStore(Path(tmp) / "auth.db")
            self.assertTrue(store.needs_setup())
            with patch.dict(
                os.environ,
                {
                    "AGENTLENS_ADMIN_USER": "cloudadmin",
                    "AGENTLENS_ADMIN_PASSWORD": "password1234",
                    "AGENTLENS_ADMIN_DISPLAY_NAME": "云端管理员",
                },
            ):
                created = bootstrap_admin_from_env(store)
                self.assertIsNotNone(created)
                assert created is not None
                self.assertEqual(created["username"], "cloudadmin")
                self.assertEqual(created["role"], "admin")
                self.assertFalse(store.needs_setup())

                # 再次调用不重复创建
                second = bootstrap_admin_from_env(store)
                self.assertIsNone(second)

    def test_mcp_origin_allowlist_supports_cloud_domains(self) -> None:
        self.assertFalse(is_allowed_mcp_origin("https://lens.example.com", allowed_origins=""))
        self.assertTrue(
            is_allowed_mcp_origin(
                "https://lens.example.com",
                allowed_origins="https://lens.example.com",
            )
        )
        self.assertTrue(
            is_allowed_mcp_origin(
                "https://lens.example.com:8443",
                allowed_origins="lens.example.com",
            )
        )
        self.assertTrue(is_allowed_mcp_origin("https://any.example.org", allowed_origins="*"))


class CloudServerIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.auth_db = self.tmp_dir / "auth.db"
        self.index_db = self.tmp_dir / "index.db"
        self.judge_env = self.tmp_dir / ".env.judge"
        self.agent_env = self.tmp_dir / ".env.agent"
        self._env_patch = patch.dict(
            os.environ,
            {
                "AGENTLENS_ADMIN_USER": "cloudadmin",
                "AGENTLENS_ADMIN_PASSWORD": "password1234",
                "AGENTLENS_DEPLOY_MODE": "cloud",
                "AGENTLENS_ALLOW_PRIVATE_URLS": "0",
            },
        )
        self._env_patch.start()
        os.environ.pop("AGENTLENS_MCP_TOKEN", None)
        os.environ.pop("AGENTLENS_PUBLIC_URL", None)

        self.srv = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            suites={},
            judge_env=self.judge_env,
            agent_env=self.agent_env,
            auth_db=self.auth_db,
            index_db=self.index_db,
            deploy_mode="cloud",
        )
        self.port = int(self.srv.server_address[1])
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._thread.join(timeout=3)
        self._env_patch.stop()
        self._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        req_headers = dict(headers or {})
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, hdrs, (json.loads(raw) if raw else {})

    def _login_admin(self) -> str:
        status, hdrs, data = self._request(
            "POST",
            "/api/auth/login",
            {"username": "cloudadmin", "password": "password1234"},
        )
        self.assertEqual(status, 200, data)
        cookie = SimpleCookie()
        cookie.load(hdrs.get("set-cookie", ""))
        return f"al_session={cookie['al_session'].value}"

    def test_health_and_admin_bootstrap(self) -> None:
        status, _, data = self._request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True, "deploy_mode": "cloud"})

        status, _, me = self._request("GET", "/api/auth/me")
        self.assertEqual(status, 200)
        self.assertFalse(me["authenticated"])
        self.assertFalse(me["needs_setup"])

    def test_mcp_fails_closed_without_token_and_works_with_token(self) -> None:
        rpc_ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        status, _, data = self._request("POST", "/mcp", rpc_ping)
        self.assertEqual(status, 503)
        self.assertIn("AGENTLENS_MCP_TOKEN", data["error"])

        with patch.dict(os.environ, {"AGENTLENS_MCP_TOKEN": "super-secret-token"}):
            status_unauth, _, _ = self._request("POST", "/mcp", rpc_ping)
            self.assertEqual(status_unauth, 401)

            status_ok, _, ok_data = self._request(
                "POST",
                "/mcp",
                rpc_ping,
                headers={"Authorization": "Bearer super-secret-token"},
            )
            self.assertEqual(status_ok, 200, ok_data)
            self.assertIn("result", ok_data)

    def test_cloud_disables_local_mcp_install_and_exposes_remote_status(self) -> None:
        cookie = self._login_admin()

        status, _, data = self._request(
            "GET",
            "/api/mcp/status",
            headers={
                "Cookie": cookie,
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "lens.example.com",
            },
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(data["deploy_mode"], "cloud")
        self.assertFalse(data["local_install_enabled"])
        self.assertEqual(data["http_url"], "https://lens.example.com/mcp")
        self.assertEqual(data["root"], "")
        self.assertTrue(all(c["supports_http"] and c["config_path"] == "" for c in data["clients"]))

        st_in, _, err_in = self._request(
            "POST",
            "/api/mcp/install",
            {"client": "cursor"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(st_in, 403, err_in)

        st_un, _, err_un = self._request(
            "POST",
            "/api/mcp/uninstall",
            {"client": "cursor"},
            headers={"Cookie": cookie},
        )
        self.assertEqual(st_un, 403, err_un)

    def test_settings_test_blocks_ssrf_in_cloud_mode(self) -> None:
        cookie = self._login_admin()
        status, _, data = self._request(
            "POST",
            "/api/settings/test",
            {
                "target": "judge",
                "api_key": "sk-test-dummy",
                "base_url": "http://169.254.169.254/latest/meta-data",
            },
            headers={"Cookie": cookie},
        )
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertIn("云端模式下禁止访问", data["message"])

    def test_login_rate_limiting(self) -> None:
        self.srv.login_limiter = LoginRateLimiter(max_attempts=2, window_seconds=60)
        for _ in range(2):
            st, _, _ = self._request(
                "POST",
                "/api/auth/login",
                {"username": "cloudadmin", "password": "wrong-password"},
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            self.assertEqual(st, 401)

        st, hdrs, data = self._request(
            "POST",
            "/api/auth/login",
            {"username": "cloudadmin", "password": "wrong-password"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        self.assertEqual(st, 429, data)
        self.assertIn("retry-after", hdrs)


if __name__ == "__main__":
    unittest.main()
