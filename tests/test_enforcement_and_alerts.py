"""Phase 1 脱敏与隔离原文、会话封禁/升级、告警中心、Webhook 上报与内网 SSRF 白名单单元测试。"""

from __future__ import annotations

import base64
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.cloud import SSRFError, validate_outbound_url  # noqa: E402
from agentlens.policy.alerts import AlertStore  # noqa: E402
from agentlens.policy.enforcement import EnforcementStore  # noqa: E402
from agentlens.policy.notifier import (  # noqa: E402
    WebhookNotifier,
    WebhookStore,
    sign_payload,
)
from agentlens.policy.redaction import RawPayloadStore, redact_text  # noqa: E402


class RedactionAndRawStoreTest(unittest.TestCase):
    def test_redact_text_masks_secrets_pii_and_keywords(self) -> None:
        raw = (
            "OpenAI key sk-proj-1234567890abcdef123456, "
            "GitHub ghp_AbCdEfGhIjKlMnOpQrSt123456, "
            "AWS AKIAIOSFODNN7EXAMPLE, "
            "Auth: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def, "
            "手机号 13812345678, 身份证 11010119900101123X, 学号 202301020304, "
            "机密词 ProjectAurora。\n"
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEAnFakeKeyBody123456\n"
            "-----END RSA PRIVATE KEY-----"
        )
        redacted = redact_text(raw, extra_keywords=["ProjectAurora"])

        for leaked in (
            "sk-proj-1234567890abcdef123456",
            "ghp_AbCdEfGhIjKlMnOpQrSt123456",
            "AKIAIOSFODNN7EXAMPLE",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            "13812345678",
            "11010119900101123X",
            "202301020304",
            "ProjectAurora",
            "MIIEowIBAAKCAQEAnFakeKeyBody123456",
        ):
            self.assertNotIn(leaked, redacted)

        self.assertIn("[REDACTED:API_KEY]", redacted)
        self.assertIn("Bearer [REDACTED:TOKEN]", redacted)
        self.assertIn("[REDACTED:PHONE]", redacted)
        self.assertIn("[REDACTED:ID_CARD]", redacted)
        self.assertIn("[REDACTED:STUDENT_ID]", redacted)
        self.assertIn("[REDACTED:KEYWORD]", redacted)
        self.assertIn("[REDACTED:PRIVATE_KEY]", redacted)

    def test_raw_payload_store_permissions_and_crypto_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "alert_raw"
            store = RawPayloadStore(
                raw_dir,
                encrypt_fn=base64.b64encode,
                decrypt_fn=base64.b64decode,
            )
            payload = {"prompt": "sk-secret-1234567890abcdef", "actor": "alice"}
            ref = store.save_raw("alrt_001", payload)
            self.assertEqual(ref, "alrt_001.json")

            raw_file = raw_dir / ref
            self.assertTrue(raw_file.is_file())
            # 落盘内容已被加密钩子编码，不含明文
            self.assertNotIn(b"sk-secret-1234567890abcdef", raw_file.read_bytes())

            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(raw_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(raw_file.stat().st_mode), 0o600)

            loaded = store.load_raw(ref)
            self.assertEqual(loaded, payload)

            # 禁止路径穿越
            with self.assertRaises(ValueError):
                store.save_raw("../escape", payload)
            with self.assertRaises(ValueError):
                store.load_raw("../escape.json")


class EnforcementStoreTest(unittest.TestCase):
    def test_session_block_unblock_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EnforcementStore(Path(tmp) / "enforcement.db")
            t0 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)

            self.assertFalse(store.is_session_blocked("sess-1", now=t0))
            rec = store.block_session(
                "sess-1",
                agent_id="oa-bot",
                actor_id="u-100",
                policy_id="intranet-reverse-proxy",
                policy_version=2,
                reason="检测到 frpc 启动",
                ttl_seconds=600,
                now=t0,
            )
            self.assertEqual(rec["status"], "blocked")
            self.assertTrue(store.is_session_blocked("sess-1", now=t0 + timedelta(seconds=60)))
            # 过期后自动失效
            self.assertFalse(store.is_session_blocked("sess-1", now=t0 + timedelta(seconds=601)))

            active = store.list_active_blocks(now=t0 + timedelta(seconds=60))
            self.assertEqual(len(active["sessions"]), 1)
            self.assertEqual(active["sessions"][0]["session_id"], "sess-1")

            updated = store.unblock_session("sess-1", operator="secadmin", reason="误报解封", now=t0 + timedelta(seconds=120))
            self.assertEqual(updated, 1)
            self.assertFalse(store.is_session_blocked("sess-1", now=t0 + timedelta(seconds=121)))

            logs = store.list_audit_logs()
            actions = [log["action"] for log in logs]
            self.assertIn("block_session", actions)
            self.assertIn("unblock_session", actions)

    def test_sliding_window_escalation_and_quarantine_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EnforcementStore(Path(tmp) / "enforcement.db")
            t0 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)

            # 第 1 次命中在 45 分钟前（不在 r2 的 30 分钟窗口内）
            r1 = store.record_escalation_hit(
                "actor-1",
                "secret-and-exfil",
                window_minutes=30,
                threshold=3,
                token_id="tok-1",
                now=t0 - timedelta(minutes=45),
            )
            self.assertFalse(r1["escalated"])
            self.assertEqual(r1["count"], 1)

            # 窗口内第 1、2 次命中不触发升级
            r2 = store.record_escalation_hit(
                "actor-1",
                "secret-and-exfil",
                window_minutes=30,
                threshold=3,
                token_id="tok-1",
                now=t0 - timedelta(minutes=10),
            )
            self.assertFalse(r2["escalated"])
            self.assertEqual(r2["count"], 1)

            r3 = store.record_escalation_hit(
                "actor-1",
                "secret-and-exfil",
                window_minutes=30,
                threshold=3,
                token_id="tok-1",
                now=t0 - timedelta(minutes=5),
            )
            self.assertFalse(r3["escalated"])
            self.assertEqual(r3["count"], 2)
            self.assertFalse(store.is_actor_quarantined("actor-1", now=t0))

            # 窗口内第 3 次命中自动升级为 quarantine
            r4 = store.record_escalation_hit(
                "actor-1",
                "secret-and-exfil",
                window_minutes=30,
                threshold=3,
                token_id="tok-1",
                now=t0,
            )
            self.assertTrue(r4["escalated"])
            self.assertEqual(r4["count"], 3)
            self.assertIsNotNone(r4["quarantine"])
            self.assertTrue(store.is_actor_quarantined("actor-1", now=t0))
            self.assertTrue(store.is_actor_quarantined(token_id="tok-1", now=t0))

            active = store.list_active_blocks(now=t0)
            self.assertEqual(len(active["actors"]), 1)

            released = store.release_quarantine("actor-1", operator="secadmin", reason="核实解除", now=t0 + timedelta(minutes=1))
            self.assertEqual(released, 1)
            self.assertFalse(store.is_actor_quarantined("actor-1", now=t0 + timedelta(minutes=2)))


class AlertStoreTest(unittest.TestCase):
    def test_alert_crud_filtering_and_raw_access_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            raw_store = RawPayloadStore(tmp_dir / "alert_raw")
            store = AlertStore(tmp_dir / "alerts.jsonl", raw_store=raw_store)

            a1 = store.create_alert(
                agent_id="campus-bot",
                source="proxy",
                session_id="sess-a",
                actor_id="emp-01",
                trace_id="tr-001",
                span_id="sp-001",
                policy_id="secret-and-exfil",
                policy_version=1,
                policy_mode="enforce",
                severity="critical",
                action_taken="refuse",
                redacted_summary="试图外传 sk-ant-1234567890abcdef 和手机号 13900001111",
                raw_payload={"raw_input": "sk-ant-1234567890abcdef", "phone": "13900001111"},
            )
            a2 = store.create_alert(
                agent_id="dev-agent",
                source="hook",
                session_id="sess-b",
                actor_id="emp-02",
                policy_id="off-topic-misuse",
                policy_version=1,
                policy_mode="shadow",
                severity="low",
                action_taken="warn",
                redacted_summary="检测到非业务闲聊",
            )

            # 摘要自动脱敏，明文仅留在隔离原文中
            self.assertNotIn("sk-ant-1234567890abcdef", a1["redacted_summary"])
            self.assertNotIn("13900001111", a1["redacted_summary"])
            self.assertTrue(a1["raw_ref"].endswith(".json"))

            # 多维筛选
            self.assertEqual(len(store.list_alerts()), 2)
            self.assertEqual(len(store.list_alerts(severity="critical", source="proxy", action="refuse")), 1)
            self.assertEqual(len(store.list_alerts(agent_id="dev-agent", policy_id="off-topic-misuse")), 1)

            # 状态流转
            updated = store.update_status(a1["alert_id"], "confirmed_violation", operator="reviewer1", note="确认为真违规")
            self.assertEqual(updated["status"], "confirmed_violation")
            fetched = store.get_alert(a1["alert_id"])
            assert fetched is not None
            self.assertEqual(fetched["status"], "confirmed_violation")
            self.assertEqual(fetched["updated_by"], "reviewer1")
            self.assertEqual(len(store.list_alerts(status="confirmed_violation")), 1)

            with self.assertRaises(ValueError):
                store.update_status(a2["alert_id"], "invalid_status", operator="admin")

            # 原文查看审计
            raw_data = store.read_raw_audited(a1["alert_id"], operator="admin01", reason="安全事件取证")
            self.assertEqual(raw_data["raw_input"], "sk-ant-1234567890abcdef")
            audit_logs = store.list_raw_access_logs(alert_id=a1["alert_id"])
            self.assertEqual(len(audit_logs), 1)
            self.assertEqual(audit_logs[0]["operator"], "admin01")
            self.assertEqual(audit_logs[0]["reason"], "安全事件取证")


class WebhookNotifierTest(unittest.TestCase):
    def test_webhook_signature_redaction_and_async_delivery(self) -> None:
        received: list[tuple[dict[str, str], bytes]] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                received.append((hdrs, body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = WebhookStore(Path(tmp) / "webhooks.json")
                wh = store.upsert_webhook(
                    name="SecOps",
                    url=f"http://127.0.0.1:{port}/hook",
                    secret="my-hmac-secret",
                    min_severity="high",
                    enabled=True,
                )
                notifier = WebhookNotifier(store, allow_private=True, base_backoff=0.0)
                try:
                    alert = {
                        "alert_id": "alrt_wh_1",
                        "created_at": "2026-12-25T10:00:00Z",
                        "agent_id": "oa-bot",
                        "source": "proxy",
                        "session_id": "s1",
                        "actor_id": "u1",
                        "trace_id": "t1",
                        "span_id": "sp1",
                        "policy_id": "secret-and-exfil",
                        "policy_version": 1,
                        "policy_mode": "enforce",
                        "severity": "critical",
                        "action_taken": "block_session",
                        "redacted_summary": "外泄拦截 sk-leak-1234567890abcdef",
                        "raw_ref": "alrt_wh_1.json",
                        "raw_payload": {"secret": "SUPER_SECRET_RAW"},
                        "status": "open",
                    }
                    # 异步发送
                    future = notifier.send_alert(alert, sync=False)
                    results = future.result(timeout=5)
                    self.assertEqual(len(results), 1)
                    self.assertTrue(results[0]["ok"])
                    self.assertEqual(results[0]["attempts"], 1)

                    # 校验签名与脱敏载荷（绝不含 raw_ref / raw_payload / 明文密钥）
                    self.assertEqual(len(received), 1)
                    hdrs, raw_body = received[0]
                    expected_sig = sign_payload(raw_body, "my-hmac-secret")
                    self.assertEqual(hdrs.get("x-agentlens-signature"), expected_sig)

                    body_text = raw_body.decode("utf-8")
                    self.assertNotIn("SUPER_SECRET_RAW", body_text)
                    self.assertNotIn("raw_ref", body_text)
                    self.assertNotIn("raw_payload", body_text)
                    self.assertNotIn("sk-leak-1234567890abcdef", body_text)
                    parsed = json.loads(body_text)
                    self.assertEqual(parsed["alert"]["alert_id"], "alrt_wh_1")

                    # test_webhook 同步测试
                    test_res = notifier.test_webhook(wh["id"])
                    self.assertTrue(test_res["ok"])
                    self.assertEqual(len(received), 2)
                finally:
                    notifier.shutdown()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_webhook_retry_exponential_backoff_and_ssrf_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WebhookStore(Path(tmp) / "webhooks.json")
            wh_retry = store.upsert_webhook(
                name="Flaky",
                url="https://93.184.216.34/webhook",
                secret="sec",
                min_severity="low",
                enabled=True,
            )
            wh_ssrf = store.upsert_webhook(
                name="MetadataSSRF",
                url="http://169.254.169.254/latest/meta-data/",
                secret="sec",
                min_severity="low",
                enabled=True,
            )

            attempts = {"count": 0}
            sleeps: list[float] = []

            def fake_sender(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str]:
                attempts["count"] += 1
                if attempts["count"] < 3:
                    return 503, "unavailable"
                return 200, "ok"

            notifier = WebhookNotifier(
                store,
                max_retries=3,
                base_backoff=0.1,
                allow_private=False,
                sender=fake_sender,
                sleep_fn=sleeps.append,
            )
            try:
                res = notifier.send_alert(
                    {"alert_id": "a1", "severity": "high", "redacted_summary": "test"},
                    webhook_ids=[wh_retry["id"], wh_ssrf["id"]],
                    sync=True,
                )
                by_id = {item["webhook_id"]: item for item in res}

                self.assertTrue(by_id[wh_retry["id"]]["ok"])
                self.assertEqual(by_id[wh_retry["id"]]["attempts"], 3)
                self.assertEqual(sleeps, [0.1, 0.2])

                # 169.254.169.254 在发送前即被 SSRF 拦截，0 次网络尝试
                self.assertFalse(by_id[wh_ssrf["id"]]["ok"])
                self.assertEqual(by_id[wh_ssrf["id"]]["attempts"], 0)
            finally:
                notifier.shutdown()


class CloudIntranetAllowlistTest(unittest.TestCase):
    def test_intranet_allowlist_cidr_and_domain_suffix(self) -> None:
        allowlist = "10.0.0.0/8,192.168.1.0/24,.corp.internal"
        with patch.dict(os.environ, {"AGENTLENS_INTRANET_ALLOWLIST": allowlist}, clear=False):
            # 命中 CIDR 白名单的私网地址放行
            validate_outbound_url("http://10.20.30.40:8080/v1/chat", allow_private=False)
            validate_outbound_url("https://192.168.1.88/webhook", allow_private=False)

            # 未命中白名单的私网地址继续阻断
            with self.assertRaises(SSRFError):
                validate_outbound_url("http://192.168.2.10/webhook", allow_private=False)
            with self.assertRaises(SSRFError):
                validate_outbound_url("http://172.16.0.5/webhook", allow_private=False)
            with self.assertRaises(SSRFError):
                validate_outbound_url("http://secret.other.internal/webhook", allow_private=False)

            # 命中域名后缀白名单且解析到私网 IP 时放行
            fake_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 80))]
            with patch("agentlens.cloud.socket.getaddrinfo", return_value=fake_infos):
                validate_outbound_url("http://api.corp.internal/hook", allow_private=False)

    def test_cloud_metadata_ip_always_blocked_even_with_allowlist_or_allow_private(self) -> None:
        # 即使 allow_private=True 且白名单包含 169.254.0.0/16，仍强制阻断 169.254.169.254
        with patch.dict(
            os.environ,
            {"AGENTLENS_INTRANET_ALLOWLIST": "169.254.0.0/16,169.254.169.254/32,.corp.internal"},
            clear=False,
        ):
            for url in (
                "http://169.254.169.254/latest/meta-data/",
                "http://[::ffff:169.254.169.254]/latest/meta-data/",
            ):
                with self.subTest(url=url):
                    with self.assertRaises(SSRFError):
                        validate_outbound_url(url, allow_private=True)
                    with self.assertRaises(SSRFError):
                        validate_outbound_url(url, allow_private=False)

            # 即使白名单域名被 DNS 解析到 169.254.169.254，同样强制阻断
            meta_infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]
            with patch("agentlens.cloud.socket.getaddrinfo", return_value=meta_infos):
                with self.assertRaises(SSRFError):
                    validate_outbound_url("http://evil.corp.internal/hook", allow_private=False)


if __name__ == "__main__":
    unittest.main()
