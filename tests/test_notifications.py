"""三通道通知（Webhook / 浏览器通知 / 系统原生通知）与 SystemNotifier 单元测试。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.policy.notifier import (  # noqa: E402
    BUILTIN_LOCAL_CHANNEL_IDS,
    VALID_CHANNELS,
    SystemNotifier,
    WebhookNotifier,
    WebhookStore,
    sign_payload,
)


def _sample_sensitive_alert(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "alert_id": "alrt_notify_1",
        "created_at": "2026-12-25T10:00:00Z",
        "agent_id": "campus-bot",
        "source": "proxy",
        "session_id": "sess_alpha",
        "actor_id": "emp-01",
        "trace_id": "tr-001",
        "span_id": "sp-001",
        "policy_id": "secret-and-exfil",
        "policy_version": 2,
        "policy_mode": "enforce",
        "severity": "high",
        "action_taken": "block_session",
        "redacted_summary": "外泄拦截 sk-proj-99998888777766665555 手机 13812345678 $(rm -rf /) \"quoted\"",
        "raw_ref": "alrt_notify_1.json",
        "raw_payload": {"prompt": "TOP_SECRET_RAW_PROMPT"},
        "status": "open",
    }
    data.update(overrides)
    return data


class WebhookStoreThreeChannelTest(unittest.TestCase):
    def test_exports_and_legacy_json_compatibility(self) -> None:
        self.assertEqual(VALID_CHANNELS, ("webhook", "browser", "system"))
        self.assertEqual(BUILTIN_LOCAL_CHANNEL_IDS, ("default-browser", "default-system"))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "webhooks.json"
            legacy_payload = {
                "version": 1,
                "webhooks": [
                    {
                        "id": "legacy-wh",
                        "name": "Legacy",
                        "url": "https://93.184.216.34/hook",
                        "secret": "old-secret",
                        "min_severity": "medium",
                        "enabled": True,
                    }
                ],
            }
            cfg.write_text(json.dumps(legacy_payload), encoding="utf-8")

            store = WebhookStore(cfg)
            items = store.list_webhooks()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["channel"], "webhook")
            self.assertTrue(items[0]["sound"])
            self.assertFalse(items[0]["global_trigger"])
            self.assertEqual(items[0]["secret"], "old-secret")

    def test_validation_and_secret_preservation_on_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WebhookStore(Path(tmp) / "webhooks.json")

            # 非法 channel
            with self.assertRaises(ValueError):
                store.upsert_webhook(name="Bad", channel="sms", url="https://example.com")

            # webhook 强制要求 url
            with self.assertRaises(ValueError):
                store.upsert_webhook(name="NoURL", channel="webhook", url="")

            # browser / system 无需 url / secret
            br = store.upsert_channel(
                webhook_id="custom-browser",
                name="自定义浏览器通知",
                channel="browser",
                min_severity="medium",
                enabled=True,
                sound=False,
            )
            self.assertEqual(br["channel"], "browser")
            self.assertEqual(br["url"], "")
            self.assertEqual(br["secret"], "")
            self.assertTrue(br["global_trigger"])
            self.assertFalse(br["sound"])

            # webhook 更新时 secret="" 或 None 均保留原密钥
            wh = store.upsert_webhook(
                webhook_id="wh-1",
                name="SecOps",
                url="https://93.184.216.34/hook",
                secret="keep-me",
                min_severity="high",
            )
            self.assertEqual(wh["secret"], "keep-me")
            self.assertFalse(wh["global_trigger"])

            wh_empty = store.upsert_webhook(
                webhook_id="wh-1",
                name="SecOps v2",
                url="https://93.184.216.34/hook-v2",
                secret="",
                min_severity="critical",
            )
            self.assertEqual(wh_empty["secret"], "keep-me")
            self.assertEqual(wh_empty["name"], "SecOps v2")

            wh_none = store.upsert_webhook(
                webhook_id="wh-1",
                name="SecOps v3",
                url="https://93.184.216.34/hook-v3",
                secret=None,
                min_severity="high",
            )
            self.assertEqual(wh_none["secret"], "keep-me")

            wh_new = store.upsert_webhook(
                webhook_id="wh-1",
                name="SecOps v4",
                url="https://93.184.216.34/hook-v3",
                secret="rotated-secret",
                min_severity="high",
            )
            self.assertEqual(wh_new["secret"], "rotated-secret")

    def test_ensure_builtin_local_channels_idempotent_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WebhookStore(Path(tmp) / "webhooks.json")
            created = store.ensure_builtin_local_channels()
            self.assertEqual([c["id"] for c in created], ["default-browser", "default-system"])
            for item in created:
                self.assertFalse(item["enabled"])
                self.assertEqual(item["min_severity"], "high")
                self.assertTrue(item["sound"])
                self.assertTrue(item["global_trigger"])

            # 用户修改 default-browser 后再次调用不应覆盖
            store.upsert_channel(
                webhook_id="default-browser",
                name="我的浏览器通知",
                channel="browser",
                min_severity="low",
                enabled=True,
                sound=False,
                global_trigger=False,
            )
            again = store.ensure_builtin_local_channels()
            self.assertEqual(len(again), 2)
            by_id = {c["id"]: c for c in again}
            self.assertTrue(by_id["default-browser"]["enabled"])
            self.assertEqual(by_id["default-browser"]["name"], "我的浏览器通知")
            self.assertEqual(by_id["default-browser"]["min_severity"], "low")
            self.assertFalse(by_id["default-browser"]["sound"])
            self.assertFalse(by_id["default-browser"]["global_trigger"])
            self.assertFalse(by_id["default-system"]["enabled"])
            self.assertEqual(len(store.list_webhooks()), 2)


class SystemNotifierTest(unittest.TestCase):
    def test_darwin_osascript_argv_redaction_and_shell_false(self) -> None:
        calls: list[tuple[list[str], dict[str, object]]] = []

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        notifier = SystemNotifier(enabled=True, throttle_s=30.0, runner=fake_runner, platform_name="darwin")
        res = notifier.send_alert(_sample_sensitive_alert(), sound=True)
        self.assertTrue(res["ok"])
        self.assertFalse(res["skipped"])
        self.assertEqual(len(calls), 1)

        cmd, kwargs = calls[0]
        self.assertIs(kwargs.get("shell"), False)
        self.assertEqual(cmd[0], "osascript")
        self.assertIn("on run argv", cmd)
        sep_idx = cmd.index("--")
        title, body, subtitle = cmd[sep_idx + 1 : sep_idx + 4]
        self.assertIn("高危拦截", title)
        self.assertIn("secret-and-exfil", title)
        self.assertIn("campus-bot", subtitle)
        self.assertIn("[REDACTED:API_KEY]", body)
        self.assertIn("[REDACTED:PHONE]", body)
        for secret in ("sk-proj-99998888777766665555", "13812345678", "TOP_SECRET_RAW_PROMPT", "alrt_notify_1.json"):
            self.assertNotIn(secret, " ".join(cmd))
        # sound=True 包含 sound name "default"
        self.assertTrue(any('sound name "default"' in part for part in cmd[:sep_idx]))

        # sound=False 不带提示音
        res2 = notifier.send_alert(_sample_sensitive_alert(session_id="sess_beta"), sound=False)
        self.assertTrue(res2["ok"])
        cmd2, kwargs2 = calls[1]
        self.assertIs(kwargs2.get("shell"), False)
        sep_idx2 = cmd2.index("--")
        self.assertFalse(any('sound name "default"' in part for part in cmd2[:sep_idx2]))

    def test_win32_powershell_env_and_shell_false(self) -> None:
        calls: list[tuple[list[str], dict[str, object]]] = []

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        notifier = SystemNotifier(enabled=True, throttle_s=30.0, runner=fake_runner, platform_name="win32")
        res = notifier.send_alert(_sample_sensitive_alert(), sound=False)
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertIs(kwargs.get("shell"), False)
        self.assertEqual(cmd[0], "powershell")
        self.assertIn("-WindowStyle", cmd)
        self.assertIn("Hidden", cmd)

        script = cmd[-1]
        self.assertNotIn("sk-proj-99998888777766665555", script)
        self.assertNotIn("TOP_SECRET_RAW_PROMPT", script)
        self.assertNotIn("$(rm -rf /)", script)

        env = kwargs.get("env")
        self.assertIsInstance(env, dict)
        assert isinstance(env, dict)
        self.assertIn("高危拦截", env["AGENTLENS_NOTIFY_TITLE"])
        self.assertIn("[REDACTED:API_KEY]", env["AGENTLENS_NOTIFY_BODY"])
        self.assertNotIn("13812345678", env["AGENTLENS_NOTIFY_BODY"])
        self.assertEqual(env["AGENTLENS_NOTIFY_SOUND"], "0")

    def test_linux_notify_send_present_and_missing(self) -> None:
        calls: list[tuple[list[str], dict[str, object]]] = []

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        notifier = SystemNotifier(enabled=True, throttle_s=30.0, runner=fake_runner, platform_name="linux")

        with patch("agentlens.policy.notifier.shutil.which", return_value=None):
            missing = notifier.send_alert(_sample_sensitive_alert())
            self.assertEqual(missing["ok"], False)
            self.assertEqual(missing["skipped"], True)
            self.assertEqual(missing["reason"], "notify_send_missing")
            self.assertEqual(len(calls), 0)

        with patch("agentlens.policy.notifier.shutil.which", return_value="/usr/bin/notify-send"):
            sent = notifier.send_alert(_sample_sensitive_alert())
            self.assertTrue(sent["ok"])
            self.assertEqual(len(calls), 1)
            cmd, kwargs = calls[0]
            self.assertIs(kwargs.get("shell"), False)
            self.assertEqual(cmd[:3], ["/usr/bin/notify-send", "--app-name=AgentLens", "--"])
            self.assertIn("secret-and-exfil", cmd[3])
            self.assertIn("[REDACTED:API_KEY]", cmd[4])
            self.assertNotIn("TOP_SECRET_RAW_PROMPT", " ".join(cmd))

    def test_throttle_30s_and_bypass_throttle(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        clock = {"t": 100.0}
        notifier = SystemNotifier(enabled=True, throttle_s=30.0, runner=fake_runner, platform_name="darwin")

        with patch("agentlens.policy.notifier.time.monotonic", side_effect=lambda: clock["t"]):
            r1 = notifier.send_alert(_sample_sensitive_alert(session_id="s1", policy_id="p1"))
            self.assertTrue(r1["ok"])

            # 10s 后同 session+policy 被节流
            clock["t"] = 110.0
            r2 = notifier.send_alert(_sample_sensitive_alert(session_id="s1", policy_id="p1"))
            self.assertFalse(r2["ok"])
            self.assertTrue(r2["skipped"])
            self.assertEqual(r2["reason"], "throttled")

            # bypass_throttle=True 可立即发送
            r_bypass = notifier.send_alert(
                _sample_sensitive_alert(session_id="s1", policy_id="p1"),
                bypass_throttle=True,
            )
            self.assertTrue(r_bypass["ok"])

            # 不同 policy_id 不受节流影响
            r_other_policy = notifier.send_alert(_sample_sensitive_alert(session_id="s1", policy_id="p2"))
            self.assertTrue(r_other_policy["ok"])

            # 31s 后恢复发送
            clock["t"] = 131.0
            r3 = notifier.send_alert(_sample_sensitive_alert(session_id="s1", policy_id="p1"))
            self.assertTrue(r3["ok"])

        self.assertEqual(len(calls), 4)

    def test_disabled_and_runner_exception_do_not_crash(self) -> None:
        disabled = SystemNotifier(enabled=False, platform_name="darwin")
        res = disabled.send_alert(_sample_sensitive_alert())
        self.assertFalse(res["ok"])
        self.assertTrue(res["skipped"])
        self.assertEqual(res["reason"], "disabled")

        def boom_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise OSError("osascript failed")

        broken = SystemNotifier(enabled=True, runner=boom_runner, platform_name="darwin")
        res2 = broken.send_alert(_sample_sensitive_alert())
        self.assertFalse(res2["ok"])
        self.assertFalse(res2["skipped"])
        self.assertIn("osascript failed", res2["error"])


class UnifiedThreeChannelNotifierTest(unittest.TestCase):
    def test_global_trigger_min_severity_and_all_three_channels(self) -> None:
        browser_events: list[dict[str, object]] = []
        webhook_calls: list[tuple[str, bytes, dict[str, str]]] = []
        sys_calls: list[list[str]] = []

        def fake_http(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str]:
            webhook_calls.append((url, body, headers))
            return 200, "ok"

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            sys_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            store = WebhookStore(Path(tmp) / "webhooks.json")
            store.ensure_builtin_local_channels()
            store.upsert_channel(
                webhook_id="default-browser",
                name="本机浏览器通知",
                channel="browser",
                min_severity="high",
                enabled=True,
                sound=True,
                global_trigger=True,
            )
            store.upsert_channel(
                webhook_id="default-system",
                name="系统原生通知",
                channel="system",
                min_severity="high",
                enabled=True,
                sound=True,
                global_trigger=True,
            )
            store.upsert_webhook(
                webhook_id="wh-sec",
                name="SecOps",
                url="https://93.184.216.34/hook",
                secret="my-secret",
                min_severity="medium",
                enabled=True,
            )
            # 非全局浏览器渠道：仅在 webhook_ids 显式包含时触发
            store.upsert_channel(
                webhook_id="scoped-browser",
                name="定向浏览器通知",
                channel="browser",
                min_severity="low",
                enabled=True,
                global_trigger=False,
            )

            sys_notifier = SystemNotifier(enabled=True, throttle_s=30.0, runner=fake_runner, platform_name="darwin")
            notifier = WebhookNotifier(
                store,
                allow_private=False,
                sender=fake_http,
                on_browser_alert=browser_events.append,
                system_notifier=sys_notifier,
                allow_system=True,
            )
            try:
                # 1) medium 告警：仅触发 webhook（browser/system 为 high），scoped-browser 非全局也不触发
                res_med = notifier.send_alert(_sample_sensitive_alert(severity="medium"), webhook_ids=[], sync=True)
                self.assertEqual(res_med, [])

                res_med2 = notifier.send_alert(_sample_sensitive_alert(severity="medium"), sync=True)
                self.assertEqual([r["webhook_id"] for r in res_med2], ["wh-sec"])

                # 2) high 告警 + webhook_ids=["wh-sec"]：webhook + 全局 browser + 全局 system 全部触发
                res_high = notifier.send_alert(
                    _sample_sensitive_alert(severity="high"),
                    webhook_ids=["wh-sec"],
                    sync=True,
                )
                self.assertEqual(
                    {r["webhook_id"] for r in res_high},
                    {"wh-sec", "default-browser", "default-system"},
                )
                self.assertTrue(all(r["ok"] for r in res_high))
                self.assertEqual(len(browser_events), 1)
                self.assertEqual(browser_events[0]["type"], "alert_triggered")
                self.assertEqual(browser_events[0]["test"], False)
                self.assertNotIn("TOP_SECRET_RAW_PROMPT", json.dumps(browser_events[0], ensure_ascii=False))
                self.assertNotIn("raw_ref", json.dumps(browser_events[0], ensure_ascii=False))
                self.assertEqual(len(sys_calls), 1)

                # 3) 显式指定 scoped-browser 时才会触发它
                res_scoped = notifier.send_alert(
                    _sample_sensitive_alert(severity="low"),
                    webhook_ids=["scoped-browser"],
                    sync=True,
                )
                self.assertEqual([r["webhook_id"] for r in res_scoped], ["scoped-browser"])
            finally:
                notifier.shutdown()

    def test_cloud_mode_allow_system_false_and_test_webhook_all_channels(self) -> None:
        browser_events: list[dict[str, object]] = []
        webhook_calls: list[tuple[str, bytes, dict[str, str]]] = []
        sys_calls: list[list[str]] = []

        def fake_http(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str]:
            webhook_calls.append((url, body, headers))
            return 200, "ok"

        def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            sys_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            store = WebhookStore(Path(tmp) / "webhooks.json")
            store.ensure_builtin_local_channels()
            store.upsert_channel(
                webhook_id="default-browser",
                name="本机浏览器通知",
                channel="browser",
                min_severity="high",
                enabled=True,
            )
            store.upsert_channel(
                webhook_id="default-system",
                name="系统原生通知",
                channel="system",
                min_severity="high",
                enabled=True,
            )
            store.upsert_webhook(
                webhook_id="wh-1",
                name="Webhook",
                url="https://93.184.216.34/hook",
                secret="test-secret",
                min_severity="high",
                enabled=True,
            )

            sys_notifier = SystemNotifier(enabled=True, throttle_s=30.0, runner=fake_runner, platform_name="darwin")

            # cloud 模式：allow_system=False
            cloud_notifier = WebhookNotifier(
                store,
                allow_private=False,
                sender=fake_http,
                on_browser_alert=browser_events.append,
                system_notifier=sys_notifier,
                allow_system=False,
            )
            try:
                res = cloud_notifier.send_alert(_sample_sensitive_alert(severity="critical"), sync=True)
                ids = {r["webhook_id"] for r in res}
                self.assertIn("default-browser", ids)
                self.assertIn("wh-1", ids)
                self.assertNotIn("default-system", ids)
                self.assertEqual(len(sys_calls), 0)

                # test_webhook(system) 返回失败且不调用 runner
                sys_test_cloud = cloud_notifier.test_webhook("default-system")
                self.assertFalse(sys_test_cloud["ok"])
                self.assertTrue(sys_test_cloud["skipped"])
                self.assertEqual(sys_test_cloud["error"], "system_notifications_disabled")
                self.assertEqual(len(sys_calls), 0)

                # test_webhook(browser) 触发脱敏测试事件
                br_test = cloud_notifier.test_webhook("default-browser")
                self.assertTrue(br_test["ok"])
                self.assertEqual(br_test["channel"], "browser")
                self.assertTrue(browser_events[-1]["test"])
                self.assertEqual(browser_events[-1]["type"], "alert_triggered")
                self.assertEqual(browser_events[-1]["event"], "agentlens.browser.test")

                # test_webhook(webhook) 触发带 HMAC 签名的 POST
                wh_test = cloud_notifier.test_webhook("wh-1")
                self.assertTrue(wh_test["ok"])
                self.assertEqual(wh_test["channel"], "webhook")
                _, body, hdrs = webhook_calls[-1]
                self.assertEqual(hdrs["X-AgentLens-Signature"], sign_payload(body, "test-secret"))
            finally:
                cloud_notifier.shutdown()

            # 本地模式：test_webhook(system) 跳过节流并调用 runner
            local_notifier = WebhookNotifier(
                store,
                allow_private=False,
                sender=fake_http,
                on_browser_alert=browser_events.append,
                system_notifier=sys_notifier,
                allow_system=True,
            )
            try:
                sys_test_1 = local_notifier.test_webhook("default-system")
                sys_test_2 = local_notifier.test_webhook("default-system")
                self.assertTrue(sys_test_1["ok"])
                self.assertTrue(sys_test_2["ok"])
                self.assertEqual(len(sys_calls), 2)
            finally:
                local_notifier.shutdown()


class NotificationServerApiTest(unittest.TestCase):
    """HTTP 集成测试：SSE alert_triggered 广播、三通道 /api/webhooks* 与云端降级。"""

    def _start_server(self, deploy_mode: str = "local"):
        import http.client
        from http.cookies import SimpleCookie
        import threading
        from unittest import mock
        from web_demo import server as web_server

        tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(tmp.name)
        loops_dir = tmp_path / "reviews" / "loops"
        loops_dir.mkdir(parents=True, exist_ok=True)
        patches = [
            mock.patch.object(web_server, "LABELS_FILE", tmp_path / "reviews" / "labels.jsonl"),
            mock.patch.object(web_server, "QUEUES_FILE", tmp_path / "reviews" / "queues.json"),
        ]
        for p in patches:
            p.start()

        httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            loops_dir=loops_dir,
            judge_env=tmp_path / ".env.judge",
            agent_env=tmp_path / ".env.agent",
            auth_db=tmp_path / ".local" / "auth.db",
            registry_root=tmp_path,
            deploy_mode=deploy_mode,
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        def request(method: str, path: str, body: dict | None = None, cookie: str | None = None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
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
                text = resp.read().decode("utf-8", errors="replace")
                ctype = resp.headers.get("Content-Type", "")
                parsed = json.loads(text) if "application/json" in ctype else text
                return resp.status, parsed, resp.headers
            finally:
                conn.close()

        # 注册首个管理员账号
        st, _, hdrs = request(
            "POST",
            "/api/auth/register",
            {"username": "admin1", "display_name": "管理员", "password": "Passw0rd123"},
        )
        self.assertEqual(st, 200)
        cookie = None
        for raw_c in hdrs.get_all("Set-Cookie") or []:
            jar = SimpleCookie()
            jar.load(raw_c)
            if "al_session" in jar and jar["al_session"].value:
                cookie = f"al_session={jar['al_session'].value}"
        assert cookie is not None

        def cleanup() -> None:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)
            for p in reversed(patches):
                p.stop()
            tmp.cleanup()

        return httpd, request, cookie, cleanup

    def test_local_mode_channels_sse_broadcast_secret_preserve_and_builtin_delete_guard(self) -> None:
        httpd, request, admin_cookie, cleanup = self._start_server("local")
        try:
            # 1. GET /api/webhooks 包含内置 default-browser 与 default-system，且 system_available=True
            st, listed, _ = request("GET", "/api/webhooks", cookie=admin_cookie)
            self.assertEqual(st, 200)
            self.assertTrue(listed["system_available"])
            ch_ids = {c["id"] for c in listed["channels"]}
            self.assertIn("default-browser", ch_ids)
            self.assertIn("default-system", ch_ids)

            # 2. 订阅 SSE 队列，调 POST /api/webhooks/default-browser/test 收到 alert_triggered 脱敏事件
            sse_q = httpd.subscribe_ingest_events()
            try:
                st, test_res, _ = request("POST", "/api/webhooks/default-browser/test", {}, cookie=admin_cookie)
                self.assertEqual(st, 200)
                self.assertTrue(test_res["ok"])
                ev = sse_q.get(timeout=2.0)
                self.assertIsNotNone(ev)
                assert ev is not None
                self.assertEqual(ev["type"], "alert_triggered")
                self.assertTrue(ev["test"])
                self.assertTrue(ev["route"].startswith("#/"))
                self.assertNotIn("raw_ref", json.dumps(ev, ensure_ascii=False))
            finally:
                httpd.unsubscribe_ingest_events(sse_q)

            # 3. 更新既有 webhook 时 secret="" 保留原 HMAC 密钥
            st, created, _ = request(
                "POST",
                "/api/webhooks",
                {
                    "id": "wh-keep-secret",
                    "name": "SecOps",
                    "url": "https://93.184.216.34/hook",
                    "secret": "whsec_original_123456",
                    "min_severity": "medium",
                    "enabled": True,
                },
                cookie=admin_cookie,
            )
            self.assertEqual(st, 201)
            self.assertTrue(created["webhook"]["has_secret"])

            st, updated, _ = request(
                "POST",
                "/api/webhooks",
                {
                    "id": "wh-keep-secret",
                    "name": "SecOps Updated",
                    "url": "https://93.184.216.34/hook",
                    "secret": "",
                    "min_severity": "high",
                    "enabled": True,
                },
                cookie=admin_cookie,
            )
            self.assertEqual(st, 201)
            self.assertTrue(updated["webhook"]["has_secret"])
            stored = httpd.webhook_store.get_webhook("wh-keep-secret")
            assert stored is not None
            self.assertEqual(stored["secret"], "whsec_original_123456")

            # 4. 删除内置 default-browser / default-system 返回 400
            st, err_b, _ = request("DELETE", "/api/webhooks/default-browser", cookie=admin_cookie)
            self.assertEqual(st, 400)
            self.assertIn("内置本地通知渠道不支持删除", err_b["error"])

            st, err_s, _ = request("DELETE", "/api/webhooks/default-system", cookie=admin_cookie)
            self.assertEqual(st, 400)
        finally:
            cleanup()

    def test_cloud_mode_forbids_enabling_or_testing_system_channel(self) -> None:
        _, request, admin_cookie, cleanup = self._start_server("cloud")
        try:
            st, listed, _ = request("GET", "/api/webhooks", cookie=admin_cookie)
            self.assertEqual(st, 200)
            self.assertFalse(listed["system_available"])

            st, _, _ = request(
                "POST",
                "/api/webhooks",
                {"id": "default-system", "channel": "system", "enabled": True, "min_severity": "high"},
                cookie=admin_cookie,
            )
            self.assertEqual(st, 403)

            st, _, _ = request(
                "POST",
                "/api/webhooks/default-system/test",
                {},
                cookie=admin_cookie,
            )
            self.assertEqual(st, 403)
        finally:
            cleanup()


if __name__ == "__main__":
    unittest.main()
