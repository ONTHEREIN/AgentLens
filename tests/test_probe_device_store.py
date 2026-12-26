"""Phase 1 单元测试：AuthStore 设备表迁移与单设备操作、EnforcementStore 纯单 Token 隔离、AlertStore 设备归属。"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.auth import AuthError, AuthStore  # noqa: E402
from agentlens.policy.alerts import AlertStore  # noqa: E402
from agentlens.policy.enforcement import EnforcementStore  # noqa: E402


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class AuthStoreDeviceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "auth.db"
        self.store = AuthStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_idempotent_migration_from_legacy_probe_tokens_table(self) -> None:
        legacy_db = Path(self._tmp.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    display_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL,
                    status TEXT NOT NULL,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    approved_by INTEGER,
                    approved_at TEXT
                );
                CREATE TABLE probe_tokens (
                    token_id TEXT PRIMARY KEY,
                    token_hash TEXT UNIQUE NOT NULL,
                    actor_id TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'all',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_by TEXT,
                    created_at TEXT NOT NULL,
                    revoked_at TEXT,
                    quarantine_reason TEXT
                );
                INSERT INTO probe_tokens (
                    token_id, token_hash, actor_id, label, scope, status, created_by, created_at
                ) VALUES (
                    'ptk_legacy01', 'hash_legacy_01', 'alice', 'legacy-cli', 'probe', 'active', 'admin', '2026-12-01T00:00:00Z'
                );
                """
            )
        finally:
            conn.close()

        # 连续两次打开均应幂等成功
        s1 = AuthStore(legacy_db)
        s2 = AuthStore(legacy_db)
        listed = s2.list_probe_tokens(actor_id="alice")
        self.assertEqual(len(listed), 1)
        row = listed[0]
        self.assertEqual(row["token_id"], "ptk_legacy01")
        self.assertEqual(row["device_id"], "")
        self.assertEqual(row["hostname"], "")
        self.assertEqual(row["os_platform"], "")
        self.assertEqual(row["app_version"], "")
        self.assertIsNone(row["last_seen_at"])
        self.assertIs(row["hook_installed"], False)
        self.assertIs(row["watch_running"], False)
        self.assertEqual(row["active_sources"], [])
        self.assertEqual(row["detected_agents"], [])
        self.assertIsNone(row["snapshot_synced_at"])
        self.assertEqual(row["fail_mode"], "local-cache")
        self.assertIs(row["online"], False)
        self.assertEqual(len(s1.list_probe_tokens()), 1)

    def test_create_probe_token_optional_device_fields(self) -> None:
        tok = self.store.create_probe_token(
            "alice",
            label="Mac",
            scope="probe",
            created_by="admin",
            device_id="dev-1",
            hostname="MBP-Alice",
            os_platform="macOS arm64",
            app_version="0.1.0",
        )
        self.assertEqual(tok["device_id"], "dev-1")
        self.assertEqual(tok["hostname"], "MBP-Alice")
        self.assertEqual(tok["os_platform"], "macOS arm64")
        self.assertEqual(tok["app_version"], "0.1.0")
        self.assertIsNone(tok["last_seen_at"])
        self.assertIs(tok["online"], False)
        self.assertIs(tok["hook_installed"], False)
        self.assertIs(tok["watch_running"], False)
        self.assertEqual(tok["active_sources"], [])
        self.assertEqual(tok["detected_agents"], [])
        self.assertEqual(tok["fail_mode"], "local-cache")

    def test_enroll_probe_device_rotation_and_quarantine_guard(self) -> None:
        e1 = self.store.enroll_probe_device(
            "alice",
            device_id="dev-mac",
            hostname="MBP-Alice",
            label="Alice Mac",
            os_platform="macOS arm64",
            app_version="0.1.0",
            created_by="alice",
        )
        self.assertEqual(e1["scope"], "probe")
        self.assertEqual(e1["status"], "active")
        self.assertTrue(e1["token"].startswith("alp_"))
        self.assertNotIn("token_hash", e1)

        # 同 (device_id, actor_id) 重登应自动吊销旧 active token
        e2 = self.store.enroll_probe_device(
            "alice",
            device_id="dev-mac",
            hostname="MBP-Alice-2",
            label="Alice Mac",
            os_platform="macOS arm64",
            app_version="0.1.1",
            created_by="alice",
        )
        self.assertNotEqual(e1["token_id"], e2["token_id"])
        self.assertIsNone(self.store.authenticate_probe_token(e1["token"]))
        self.assertEqual(self.store.inspect_probe_token(e1["token"])["status"], "revoked")
        self.assertIsNotNone(self.store.authenticate_probe_token(e2["token"], required_scope="probe"))

        # 不同 actor 使用相同 device_id 不受影响
        e_bob = self.store.enroll_probe_device("bob", device_id="dev-mac", hostname="Shared-Mac")
        self.assertEqual(e_bob["status"], "active")
        self.assertIsNotNone(self.store.authenticate_probe_token(e2["token"]))

        # 隔离 alice 的 dev-mac 后，同 (dev-mac, alice) 重登必须抛 AuthError(403)
        q = self.store.quarantine_probe_token(e2["token_id"], reason="疑似泄露")
        self.assertIsNotNone(q)
        with self.assertRaises(AuthError) as ctx:
            self.store.enroll_probe_device("alice", device_id="dev-mac", hostname="MBP-Alice")
        self.assertEqual(ctx.exception.status_code, 403)

        # 但 alice 的另一台设备 dev-win 与 bob 的 dev-mac 均不受影响
        e_win = self.store.enroll_probe_device("alice", device_id="dev-win", hostname="Win-Alice")
        self.assertEqual(e_win["status"], "active")
        self.assertIsNotNone(self.store.authenticate_probe_token(e_bob["token"]))

        # 空 device_id 不触发同设备吊销
        e_empty_1 = self.store.enroll_probe_device("carol", device_id="")
        e_empty_2 = self.store.enroll_probe_device("carol", device_id="")
        self.assertIsNotNone(self.store.authenticate_probe_token(e_empty_1["token"]))
        self.assertIsNotNone(self.store.authenticate_probe_token(e_empty_2["token"]))

    def test_heartbeat_updates_fields_and_online_status(self) -> None:
        self.assertIsNone(self.store.update_probe_heartbeat("ptk_missing"))
        self.assertIsNone(self.store.update_probe_heartbeat("  "))

        tok = self.store.create_probe_token("alice", device_id="dev-1", scope="probe")
        self.assertIs(tok["online"], False)

        hb = self.store.update_probe_heartbeat(
            tok["token_id"],
            hostname="Alice-MBP",
            os_platform="macOS arm64",
            app_version="0.2.0",
            hook_installed=True,
            watch_running=True,
            active_sources=["claude-code", "codex"],
            detected_agents=["claude-code", "codex", "cursor"],
            snapshot_synced_at="2026-12-26T00:00:00Z",
            fail_mode="fail-closed",
        )
        assert hb is not None
        self.assertIsNotNone(hb["last_seen_at"])
        self.assertIs(hb["online"], True)
        self.assertEqual(hb["hostname"], "Alice-MBP")
        self.assertIs(hb["hook_installed"], True)
        self.assertIs(hb["watch_running"], True)
        self.assertEqual(hb["active_sources"], ["claude-code", "codex"])
        self.assertEqual(hb["detected_agents"], ["claude-code", "codex", "cursor"])
        self.assertEqual(hb["snapshot_synced_at"], "2026-12-26T00:00:00Z")
        self.assertEqual(hb["fail_mode"], "fail-closed")
        self.assertNotIn("token_hash", hb)
        self.assertNotIn("token", hb)

        # 部分更新应保留其他字段
        hb2 = self.store.update_probe_heartbeat(tok["token_id"], watch_running=False)
        assert hb2 is not None
        self.assertIs(hb2["hook_installed"], True)
        self.assertIs(hb2["watch_running"], False)
        self.assertEqual(hb2["active_sources"], ["claude-code", "codex"])

        # last_seen_at 超过 90 秒后 online=False
        stale_ts = _iso_utc(datetime.now(timezone.utc) - timedelta(seconds=95))
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("UPDATE probe_tokens SET last_seen_at = ? WHERE token_id = ?", (stale_ts, tok["token_id"]))
            conn.commit()
        finally:
            conn.close()
        stale_row = self.store.inspect_probe_token(tok["token"])
        assert stale_row is not None
        self.assertIs(stale_row["online"], False)

        # 即使 last_seen_at 很新，quarantined / revoked 的 online 仍为 False
        self.store.update_probe_heartbeat(tok["token_id"])
        q_row = self.store.quarantine_probe_token(tok["token_id"], reason="check")
        assert q_row is not None
        self.assertIs(q_row["online"], False)

        self.store.revoke_probe_token(tok["token_id"])
        rev_row = self.store.inspect_probe_token(tok["token"])
        assert rev_row is not None
        self.assertIs(rev_row["online"], False)

    def test_single_token_quarantine_and_unquarantine_isolated(self) -> None:
        t1 = self.store.create_probe_token("alice", label="laptop", scope="probe", device_id="d1")
        t2 = self.store.create_probe_token("alice", label="desktop", scope="probe", device_id="d2")
        t_rev = self.store.create_probe_token("alice", label="old", scope="probe", device_id="d3")
        self.assertTrue(self.store.revoke_probe_token(t_rev["token_id"]))

        self.assertIsNone(self.store.quarantine_probe_token("ptk_nonexistent", reason="x"))
        self.assertIsNone(self.store.quarantine_probe_token(t_rev["token_id"], reason="x"))

        q = self.store.quarantine_probe_token(t1["token_id"], reason="单设备异常")
        assert q is not None
        self.assertEqual(q["status"], "quarantined")
        self.assertEqual(q["quarantine_reason"], "单设备异常")

        # t2 完全不受影响
        self.assertIsNone(self.store.authenticate_probe_token(t1["token"]))
        self.assertIsNotNone(self.store.authenticate_probe_token(t2["token"]))
        self.assertEqual(self.store.inspect_probe_token(t_rev["token"])["status"], "revoked")

        # unquarantine 仅恢复 t1，不恢复 revoked，不影响已 active 的 t2
        self.assertIsNone(self.store.unquarantine_probe_token(t2["token_id"]))
        self.assertIsNone(self.store.unquarantine_probe_token(t_rev["token_id"]))
        self.assertIsNone(self.store.unquarantine_probe_token("ptk_nonexistent"))

        uq = self.store.unquarantine_probe_token(t1["token_id"])
        assert uq is not None
        self.assertEqual(uq["status"], "active")
        self.assertEqual(uq["quarantine_reason"], "")
        self.assertIsNotNone(self.store.authenticate_probe_token(t1["token"]))
        self.assertEqual(self.store.inspect_probe_token(t_rev["token"])["status"], "revoked")


class EnforcementStoreTokenQuarantineTest(unittest.TestCase):
    def test_token_quarantine_does_not_match_other_devices_of_same_actor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EnforcementStore(Path(tmp) / "enforcement.db")
            t0 = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)

            rec = store.quarantine_token(
                "ptk_dev1",
                reason="设备 1 疑似失窃",
                operator="secadmin",
                expires_in_s=600,
                now=t0,
            )
            self.assertEqual(rec["actor_id"], "")
            self.assertEqual(rec["token_id"], "ptk_dev1")
            self.assertEqual(rec["policy_id"], "manual")
            self.assertEqual(rec["policy_version"], 1)

            # 精准命中 ptk_dev1
            self.assertTrue(store.is_actor_quarantined(token_id="ptk_dev1", now=t0 + timedelta(seconds=10)))
            self.assertTrue(store.is_actor_quarantined("alice", token_id="ptk_dev1", now=t0 + timedelta(seconds=10)))
            # 绝不误伤同用户的其他设备或空参数
            self.assertFalse(store.is_actor_quarantined("alice", token_id="ptk_dev2", now=t0 + timedelta(seconds=10)))
            self.assertFalse(store.is_actor_quarantined("alice", now=t0 + timedelta(seconds=10)))
            self.assertFalse(store.is_actor_quarantined("", token_id="", now=t0 + timedelta(seconds=10)))
            # 过期后自动失效
            self.assertFalse(store.is_actor_quarantined(token_id="ptk_dev1", now=t0 + timedelta(seconds=601)))

            # actor 级解封不影响纯 token 隔离行
            self.assertEqual(store.release_quarantine("alice", operator="secadmin", now=t0 + timedelta(seconds=20)), 0)
            self.assertTrue(store.is_actor_quarantined(token_id="ptk_dev1", now=t0 + timedelta(seconds=21)))

            # 审计日志含 target_type='token'
            released = store.release_token_quarantine(
                "ptk_dev1",
                operator="secadmin",
                reason="已找回",
                now=t0 + timedelta(seconds=30),
            )
            self.assertEqual(released, 1)
            self.assertFalse(store.is_actor_quarantined(token_id="ptk_dev1", now=t0 + timedelta(seconds=31)))

            logs = store.list_audit_logs()
            token_logs = [entry for entry in logs if entry["target_type"] == "token" and entry["target_id"] == "ptk_dev1"]
            self.assertEqual(len(token_logs), 2)
            self.assertEqual({entry["action"] for entry in token_logs}, {"quarantine_token", "release_token_quarantine"})

    def test_actor_quarantine_still_matches_all_tokens_of_actor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = EnforcementStore(Path(tmp) / "enforcement.db")
            t0 = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
            store.quarantine_actor("alice", token_id="", reason="主体风险升级", now=t0)
            self.assertTrue(store.is_actor_quarantined("alice", token_id="ptk_any", now=t0))
            self.assertFalse(store.is_actor_quarantined("bob", token_id="ptk_any", now=t0))


class AlertStoreDeviceAttributionTest(unittest.TestCase):
    def test_create_list_and_legacy_jsonl_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            alerts_path = Path(tmp) / "alerts.jsonl"
            # 先写入一条不含 token_id/device_id 的历史记录
            legacy_entry = {
                "alert_id": "alrt_legacy",
                "created_at": "2026-12-20T08:00:00Z",
                "agent_id": "claude-code",
                "source": "hook",
                "session_id": "s-old",
                "actor_id": "alice",
                "trace_id": "",
                "span_id": "",
                "policy_id": "secret-and-exfil",
                "policy_version": 1,
                "policy_mode": "enforce",
                "severity": "high",
                "action_taken": "refuse",
                "matched_rules": [],
                "redacted_summary": "legacy alert",
                "raw_ref": "",
                "status": "open",
            }
            alerts_path.write_text(json.dumps(legacy_entry, ensure_ascii=False) + "\n", encoding="utf-8")

            store = AlertStore(alerts_path)
            a1 = store.create_alert(
                agent_id="claude-code",
                source="hook",
                policy_id="secret-and-exfil",
                severity="critical",
                action_taken="refuse",
                actor_id="alice",
                token_id="ptk_1",
                device_id="dev-1",
                created_at="2026-12-26T09:00:00Z",
            )
            store.create_alert(
                agent_id="codex",
                source="probe",
                policy_id="intranet-reverse-proxy",
                severity="high",
                action_taken="warn",
                actor_id="alice",
                token_id="ptk_2",
                device_id="dev-2",
                created_at="2026-12-26T10:00:00Z",
            )

            self.assertEqual(a1["token_id"], "ptk_1")
            self.assertEqual(a1["device_id"], "dev-1")

            # 历史记录兼容：默认空字符串
            legacy = store.get_alert("alrt_legacy")
            assert legacy is not None
            self.assertEqual(legacy["token_id"], "")
            self.assertEqual(legacy["device_id"], "")

            # 按 token_id 与 device_id 筛选
            self.assertEqual(len(store.list_alerts()), 3)
            by_tok = store.list_alerts(token_id="ptk_1")
            self.assertEqual([x["alert_id"] for x in by_tok], [a1["alert_id"]])
            by_dev = store.list_alerts(device_id="dev-2")
            self.assertEqual(len(by_dev), 1)
            self.assertEqual(by_dev[0]["token_id"], "ptk_2")
            self.assertEqual(len(store.list_alerts(token_id="ptk_1", device_id="dev-2")), 0)


if __name__ == "__main__":
    unittest.main()
