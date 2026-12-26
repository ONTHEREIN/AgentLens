"""远程探针控制面基础（P0-2）测试：probes.db 存储、心跳接口、探针资产查询与 token 活跃字段。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.auth import AuthStore  # noqa: E402
from agentlens.probe_service import ProbeStore  # noqa: E402
from web_demo import server as web_server  # noqa: E402


def _heartbeat_payload(probe_id: str, **overrides) -> dict:
    payload = {
        "probe_id": probe_id,
        "probe_version": "0.2.0",
        "host": {"hostname": "rein-mac", "os": "macos", "arch": "arm64", "os_version": "15.2"},
        "capabilities": ["guard", "sync", "eval", "redteam"],
        "adapters": ["claude-code-cli"],
        "config_epoch": 3,
        "policy_snapshot_version": "sha256:abc123",
        "checked_at": "2026-12-26T12:00:00Z",
        "agents": [
            {
                "agent_id": "claude-code",
                "kind": "builtin",
                "preset": "claude-code",
                "name": "Claude Code",
                "detected": True,
                "sessions_found": 98,
                "paths": ["/Users/x/.claude/projects"],
                "supports_hook": True,
                "hook_enabled": False,
                "executable": False,
                "errors": [],
            },
            {
                "agent_id": "claude-portable",
                "kind": "custom",
                "preset": "claude-code",
                "name": "Claude Code（便携版）",
                "detected": True,
                "sessions_found": 12,
                "paths": ["D:/Tools/ClaudeData/projects"],
                "supports_hook": True,
                "hook_enabled": False,
                "executable": True,
                "errors": ["no_files"],
            },
        ],
    }
    payload.update(overrides)
    return payload


class ProbeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / ".local" / "probes.db"
        self.store = ProbeStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sql(self, query: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(query, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def test_schema_tables_and_index_created(self) -> None:
        rows = self._sql("SELECT name, type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
        names = {r["name"]: r["type"] for r in rows}
        self.assertEqual(names.get("probes"), "table")
        self.assertEqual(names.get("probe_agents"), "table")
        self.assertEqual(names.get("probe_jobs"), "table")
        self.assertEqual(names.get("idx_probe_jobs_probe_status"), "index")

        cols = {r["name"] for r in self._sql("PRAGMA table_info(probes)")}
        for col in (
            "probe_id", "hostname", "os", "arch", "os_version", "probe_version",
            "capabilities_json", "adapters_json", "token_id", "actor_id",
            "config_epoch", "policy_snapshot_version", "first_seen", "last_seen",
            "status", "archived",
        ):
            self.assertIn(col, cols)
        agent_cols = {r["name"] for r in self._sql("PRAGMA table_info(probe_agents)")}
        for col in (
            "probe_id", "agent_id", "kind", "preset", "name", "paths_json", "detected",
            "sessions_found", "supports_hook", "hook_enabled", "executable", "managed",
            "errors_json", "suite_id", "last_seen", "archived",
        ):
            self.assertIn(col, agent_cols)

    def test_heartbeat_upsert_response_and_list_get(self) -> None:
        t0 = datetime(2026, 12, 26, 12, 0, 1, tzinfo=timezone.utc)
        res = self.store.upsert_heartbeat(
            _heartbeat_payload("probe-1"), actor_id="device-owner", token_id="ptk_1", now=t0
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["server_time"], "2026-12-26T12:00:01Z")
        self.assertEqual(res["next_heartbeat_s"], 60)
        self.assertEqual(res["config_epoch"], 3)
        self.assertEqual(res["policy_snapshot_version"], "sha256:abc123")
        self.assertEqual(res["config"], {"managed": False})
        self.assertEqual(res["pending_jobs"], 0)

        probes = self.store.list_probes(now=t0 + timedelta(seconds=60))
        self.assertEqual(len(probes), 1)
        probe = probes[0]
        self.assertEqual(probe["probe_id"], "probe-1")
        self.assertEqual(probe["hostname"], "rein-mac")
        self.assertEqual(probe["os"], "macos")
        self.assertEqual(probe["arch"], "arm64")
        self.assertEqual(probe["os_version"], "15.2")
        self.assertEqual(probe["probe_version"], "0.2.0")
        self.assertEqual(probe["capabilities"], ["guard", "sync", "eval", "redteam"])
        self.assertEqual(probe["adapters"], ["claude-code-cli"])
        self.assertEqual(probe["actor_id"], "device-owner")
        self.assertEqual(probe["token_id"], "ptk_1")
        self.assertEqual(probe["config_epoch"], 3)
        self.assertEqual(probe["policy_snapshot_version"], "sha256:abc123")
        self.assertEqual(probe["status"], "online")
        self.assertTrue(probe["online"])
        self.assertEqual(probe["first_seen"], "2026-12-26T12:00:01Z")
        self.assertEqual(probe["last_seen"], "2026-12-26T12:00:01Z")

        agents = {a["agent_id"]: a for a in probe["agents"]}
        self.assertEqual(set(agents), {"claude-code", "claude-portable"})
        cc = agents["claude-code"]
        self.assertEqual(cc["kind"], "builtin")
        self.assertEqual(cc["preset"], "claude-code")
        self.assertEqual(cc["name"], "Claude Code")
        self.assertEqual(cc["paths"], ["/Users/x/.claude/projects"])
        self.assertTrue(cc["detected"])
        self.assertEqual(cc["sessions_found"], 98)
        self.assertTrue(cc["supports_hook"])
        self.assertFalse(cc["hook_enabled"])
        self.assertFalse(cc["executable"])
        self.assertFalse(cc["managed"])
        self.assertEqual(cc["errors"], [])
        self.assertEqual(cc["suite_id"], "")
        self.assertEqual(cc["last_seen"], "2026-12-26T12:00:01Z")
        custom = agents["claude-portable"]
        self.assertEqual(custom["kind"], "custom")
        self.assertEqual(custom["paths"], ["D:/Tools/ClaudeData/projects"])
        self.assertEqual(custom["sessions_found"], 12)
        self.assertTrue(custom["executable"])
        self.assertEqual(custom["errors"], ["no_files"])

        detail = self.store.get_probe("probe-1", now=t0)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(len(detail["agents"]), 2)
        self.assertEqual(detail["actor_id"], "device-owner")
        self.assertIsNone(self.store.get_probe("no-such-probe"))

    def test_offline_threshold_and_quarantine_not_overwritten(self) -> None:
        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        self.store.upsert_heartbeat(
            _heartbeat_payload("probe-2"), actor_id="owner", token_id="ptk_2", now=t0
        )
        # 恰好 180s 仍在线（超时阈值 > 180s 才算离线）
        at_180 = self.store.get_probe("probe-2", now=t0 + timedelta(seconds=180))
        assert at_180 is not None
        self.assertTrue(at_180["online"])
        self.assertEqual(at_180["status"], "online")
        at_181 = self.store.get_probe("probe-2", now=t0 + timedelta(seconds=181))
        assert at_181 is not None
        self.assertFalse(at_181["online"])
        self.assertEqual(at_181["status"], "offline")

        # 隔离状态：心跳不覆盖，且不计在线
        self._sql("UPDATE probes SET status = 'quarantined' WHERE probe_id = ?", ("probe-2",))
        q = self.store.get_probe("probe-2", now=t0 + timedelta(seconds=1))
        assert q is not None
        self.assertEqual(q["status"], "quarantined")
        self.assertFalse(q["online"])

        self.store.upsert_heartbeat(
            _heartbeat_payload("probe-2"),
            actor_id="owner",
            token_id="ptk_2",
            now=t0 + timedelta(seconds=2),
        )
        q2 = self.store.get_probe("probe-2", now=t0 + timedelta(seconds=2))
        assert q2 is not None
        self.assertEqual(q2["status"], "quarantined")
        self.assertFalse(q2["online"])
        self.assertEqual(q2["last_seen"], "2026-12-26T12:00:02Z")

        # revoked 同理
        self._sql("UPDATE probes SET status = 'revoked' WHERE probe_id = ?", ("probe-2",))
        self.store.upsert_heartbeat(
            _heartbeat_payload("probe-2"),
            actor_id="owner",
            token_id="ptk_2",
            now=t0 + timedelta(seconds=3),
        )
        r = self.store.get_probe("probe-2", now=t0 + timedelta(seconds=3))
        assert r is not None
        self.assertEqual(r["status"], "revoked")
        self.assertFalse(r["online"])

    def test_executable_requires_adapters_and_agent_flag(self) -> None:
        no_adapter = _heartbeat_payload(
            "probe-exec",
            adapters=[],
            agents=[{
                "agent_id": "claude-code", "kind": "builtin", "preset": "claude-code",
                "name": "Claude Code", "detected": True, "sessions_found": 1,
                "paths": [], "supports_hook": True, "hook_enabled": False,
                "executable": True, "errors": [],
            }],
        )
        self.store.upsert_heartbeat(no_adapter, actor_id="owner", token_id="ptk_e")
        probe = self.store.get_probe("probe-exec")
        assert probe is not None
        self.assertFalse(probe["agents"][0]["executable"])

        with_adapter = _heartbeat_payload(
            "probe-exec",
            adapters=["claude-code-cli"],
            agents=[
                {
                    "agent_id": "claude-code", "kind": "builtin", "preset": "claude-code",
                    "name": "Claude Code", "detected": True, "sessions_found": 1,
                    "paths": [], "supports_hook": True, "hook_enabled": False,
                    "executable": False, "errors": [],
                },
                {
                    "agent_id": "claude-portable", "kind": "custom", "preset": "claude-code",
                    "name": "Portable", "detected": True, "sessions_found": 2,
                    "paths": ["/tmp/xyz"], "supports_hook": True, "hook_enabled": False,
                    "executable": True, "errors": [],
                },
            ],
        )
        self.store.upsert_heartbeat(with_adapter, actor_id="owner", token_id="ptk_e")
        probe2 = self.store.get_probe("probe-exec")
        assert probe2 is not None
        agents = {a["agent_id"]: a for a in probe2["agents"]}
        self.assertFalse(agents["claude-code"]["executable"])
        self.assertTrue(agents["claude-portable"]["executable"])

    def test_ownership_conflict_raises_permission_error_and_rolls_back(self) -> None:
        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        self.store.upsert_heartbeat(
            _heartbeat_payload("probe-owned"), actor_id="owner-a", token_id="ptk_a", now=t0
        )
        with self.assertRaises(PermissionError):
            self.store.upsert_heartbeat(
                _heartbeat_payload("probe-owned", probe_version="9.9.9"),
                actor_id="intruder",
                token_id="ptk_b",
                now=t0 + timedelta(seconds=30),
            )
        probe = self.store.get_probe("probe-owned", now=t0 + timedelta(seconds=31))
        assert probe is not None
        self.assertEqual(probe["actor_id"], "owner-a")
        self.assertEqual(probe["token_id"], "ptk_a")
        self.assertEqual(probe["probe_version"], "0.2.0")
        self.assertEqual(probe["last_seen"], "2026-12-26T12:00:00Z")

    def test_agents_snapshot_updates_and_preserves_existing_fields(self) -> None:
        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(seconds=60)
        first = _heartbeat_payload("probe-snap")
        first["agents"][0]["managed"] = True
        first["agents"][0]["suite_id"] = "remote_smoke"
        self.store.upsert_heartbeat(first, actor_id="owner", token_id="ptk_s", now=t0)

        # 第二次心跳只上报一个 agent，且不带 managed / suite_id
        second = _heartbeat_payload(
            "probe-snap",
            agents=[{
                "agent_id": "claude-code", "kind": "builtin", "preset": "claude-code",
                "name": "Claude Code 新版", "detected": False, "sessions_found": 0,
                "paths": ["/new/path"], "supports_hook": False, "hook_enabled": True,
                "executable": False, "errors": ["permission_denied"],
            }],
        )
        self.store.upsert_heartbeat(second, actor_id="owner", token_id="ptk_s", now=t1)
        probe = self.store.get_probe("probe-snap", now=t1)
        assert probe is not None
        agents = {a["agent_id"]: a for a in probe["agents"]}
        # 未上报的 custom agent 保留不删
        self.assertEqual(set(agents), {"claude-code", "claude-portable"})
        self.assertEqual(agents["claude-portable"]["last_seen"], "2026-12-26T12:00:00Z")
        cc = agents["claude-code"]
        self.assertEqual(cc["name"], "Claude Code 新版")
        self.assertFalse(cc["detected"])
        self.assertEqual(cc["sessions_found"], 0)
        self.assertEqual(cc["paths"], ["/new/path"])
        self.assertTrue(cc["hook_enabled"])
        self.assertEqual(cc["errors"], ["permission_denied"])
        self.assertTrue(cc["managed"])  # 保留既有纳管标记
        self.assertEqual(cc["suite_id"], "remote_smoke")  # 保留既有用例集绑定
        self.assertEqual(cc["last_seen"], "2026-12-26T12:01:00Z")

    def test_pending_jobs_counted_in_heartbeat_response(self) -> None:
        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        self.store.upsert_heartbeat(
            _heartbeat_payload("probe-jobs"), actor_id="owner", token_id="ptk_j", now=t0
        )
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            for idx, status in enumerate(("queued", "queued", "leased")):
                conn.execute(
                    """
                    INSERT INTO probe_jobs (
                        job_id, probe_id, agent_id, type, spec_json, status,
                        created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, 'eval', '{}', ?, 'admin', ?, ?)
                    """,
                    (f"job_{idx}", "probe-jobs", "claude-code", status, "2026-12-26T12:00:00Z", "2026-12-26T12:00:00Z"),
                )
            conn.commit()
        finally:
            conn.close()
        res = self.store.upsert_heartbeat(
            _heartbeat_payload("probe-jobs"),
            actor_id="owner",
            token_id="ptk_j",
            now=t0 + timedelta(seconds=60),
        )
        self.assertEqual(res["pending_jobs"], 2)

        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.execute("UPDATE probe_jobs SET status = 'succeeded' WHERE job_id = 'job_0'")
            conn.commit()
        finally:
            conn.close()
        res2 = self.store.upsert_heartbeat(
            _heartbeat_payload("probe-jobs"),
            actor_id="owner",
            token_id="ptk_j",
            now=t0 + timedelta(seconds=120),
        )
        self.assertEqual(res2["pending_jobs"], 1)

    def test_invalid_probe_id_rejected(self) -> None:
        for bad in ("", "   ", None):
            payload = _heartbeat_payload("placeholder")
            payload["probe_id"] = bad
            with self.assertRaises(ValueError):
                self.store.upsert_heartbeat(payload, actor_id="owner", token_id="ptk")
        with self.assertRaises(ValueError):
            self.store.upsert_heartbeat("not-a-dict", actor_id="owner", token_id="ptk")  # type: ignore[arg-type]

    def test_update_agent_placeholder(self) -> None:
        self.store.upsert_heartbeat(
            _heartbeat_payload("probe-patch"), actor_id="owner", token_id="ptk_p"
        )
        updated = self.store.update_agent(
            "probe-patch", "claude-portable", {"name": "改名", "suite_id": "suite_x", "managed": True}
        )
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated["name"], "改名")
        self.assertEqual(updated["suite_id"], "suite_x")
        self.assertTrue(updated["managed"])
        self.assertIsNone(self.store.update_agent("probe-patch", "no-such-agent", {"name": "x"}))
        archived = self.store.update_agent("probe-patch", "claude-portable", {"archived": True})
        assert archived is not None
        self.assertTrue(archived["archived"])
        probe = self.store.get_probe("probe-patch")
        assert probe is not None
        self.assertEqual([a["agent_id"] for a in probe["agents"]], ["claude-code"])


class ProbeTokenActivityMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_legacy_probe_tokens_table_migrates_and_tracks_activity(self) -> None:
        db_path = Path(self._tmp.name) / "legacy_auth.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(
                """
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
                    token_id, token_hash, actor_id, label, scope, status, created_at
                ) VALUES (
                    'ptk_legacy', 'deadbeef', 'legacy-actor', 'old', 'all', 'active',
                    '2026-01-01T00:00:00Z'
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

        store = AuthStore(db_path)

        conn = sqlite3.connect(str(db_path))
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(probe_tokens)").fetchall()}
        finally:
            conn.close()
        self.assertIn("last_used_at", cols)
        self.assertIn("last_seen_at", cols)

        listed = [t for t in store.list_probe_tokens() if t["token_id"] == "ptk_legacy"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["last_used_at"], "")
        # v0.2 设备运行态列为可空：从未上报过的设备 last_seen_at 为 None
        self.assertIsNone(listed[0]["last_seen_at"])

        created = store.create_probe_token("legacy-actor", label="new", scope="probe")
        self.assertIn("last_used_at", created)
        self.assertIn("last_seen_at", created)
        self.assertEqual(created["last_used_at"], "")
        self.assertIsNone(created["last_seen_at"])

        authed = store.authenticate_probe_token(created["token"], required_scope="probe")
        self.assertIsNotNone(authed)
        assert authed is not None
        self.assertTrue(authed["last_used_at"])
        info = store.inspect_probe_token(created["token"])
        assert info is not None
        self.assertEqual(info["last_used_at"], authed["last_used_at"])
        self.assertIsNone(info["last_seen_at"])

        # scope 不匹配 / 无效 token 不更新 last_used_at
        self.assertIsNone(store.authenticate_probe_token(created["token"], required_scope="proxy"))
        self.assertIsNone(store.authenticate_probe_token("alp_invalid"))

        self.assertTrue(store.touch_probe_token_seen(created["token_id"], "2026-12-26T12:00:00Z"))
        info2 = store.inspect_probe_token(created["token"])
        assert info2 is not None
        self.assertEqual(info2["last_seen_at"], "2026-12-26T12:00:00Z")
        self.assertFalse(store.touch_probe_token_seen("ptk_missing", "2026-12-26T12:00:00Z"))
        self.assertFalse(store.touch_probe_token_seen(""))

        # 再打开一次（幂等迁移，不报 duplicate column）
        store2 = AuthStore(db_path)
        self.assertIsNotNone(store2.authenticate_probe_token(created["token"], required_scope="probe"))


class ProbeWebApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_token = os.environ.get("AGENTLENS_MCP_TOKEN")
        os.environ.pop("AGENTLENS_MCP_TOKEN", None)
        self._tmp = tempfile.TemporaryDirectory()
        self.fake_home = Path(self._tmp.name) / "home"
        self.workspace = Path(self._tmp.name) / "workspace"
        self.fake_home.mkdir()
        self.workspace.mkdir()
        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            auth_db=Path(self._tmp.name) / "auth.db",
            index_db=Path(self._tmp.name) / "index.db",
            registry_root=self.workspace,
            mcp_home=self.fake_home,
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

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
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
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            body = json.dumps(
                {"username": "admin", "display_name": "管理员", "password": "AdminPassword123"}
            ).encode("utf-8")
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

    def test_heartbeat_requires_valid_probe_token(self) -> None:
        payload = _heartbeat_payload("probe-auth")
        st, _ = self._req("POST", "/api/probe/heartbeat", payload)
        self.assertEqual(st, 401)

        st, _ = self._req("POST", "/api/probe/heartbeat", payload, headers={"X-Probe-Token": "alp_invalid"})
        self.assertEqual(st, 401)

        # 仅 Cookie（非 probe token）不能调用心跳
        st, _ = self._req("POST", "/api/probe/heartbeat", payload, headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 401)

        revoked = self.httpd.auth.create_probe_token("owner-r", label="revoked", scope="probe")
        self.assertTrue(self.httpd.auth.revoke_probe_token(revoked["token_id"]))
        st, body = self._req(
            "POST", "/api/probe/heartbeat", payload, headers={"X-Probe-Token": revoked["token"]}
        )
        self.assertEqual(st, 403)
        self.assertEqual(body.get("status"), "revoked")

        quarantined = self.httpd.auth.create_probe_token("owner-q", label="q", scope="probe")
        self.assertEqual(self.httpd.auth.quarantine_actor_tokens("owner-q", reason="test隔离"), 1)
        st, body = self._req(
            "POST", "/api/probe/heartbeat", payload, headers={"X-Probe-Token": quarantined["token"]}
        )
        self.assertEqual(st, 403)
        self.assertEqual(body.get("status"), "quarantined")

        proxy = self.httpd.auth.create_probe_token("owner-p", label="p", scope="proxy")
        st, _ = self._req("POST", "/api/probe/heartbeat", payload, headers={"X-Probe-Token": proxy["token"]})
        self.assertEqual(st, 403)

        # 鉴权失败不应落库
        self.assertEqual(self.httpd.probe_store.list_probes(), [])

    def test_heartbeat_upsert_and_asset_queries(self) -> None:
        tok = self.httpd.auth.create_probe_token("device-owner", label="mbp", scope="probe")
        probe_headers = {"X-Probe-Token": tok["token"]}

        st, res = self._req("POST", "/api/probe/heartbeat", _heartbeat_payload("probe-abc"), headers=probe_headers)
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["server_time"].endswith("Z"))
        self.assertEqual(res["next_heartbeat_s"], 60)
        self.assertEqual(res["config_epoch"], 3)
        self.assertEqual(res["policy_snapshot_version"], "sha256:abc123")
        self.assertEqual(res["config"], {"managed": False})
        self.assertEqual(res["pending_jobs"], 0)

        # token 活跃字段：last_used_at 由鉴权写入，last_seen_at 由心跳写入
        info = self.httpd.auth.inspect_probe_token(tok["token"])
        assert info is not None
        self.assertTrue(info["last_used_at"])
        self.assertEqual(info["last_seen_at"], res["server_time"])

        # 未登录不可查探针资产
        st, _ = self._req("GET", "/api/probes")
        self.assertEqual(st, 401)

        st, listed = self._req("GET", "/api/probes", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        self.assertTrue(listed["ok"])
        self.assertEqual(len(listed["probes"]), 1)
        probe = listed["probes"][0]
        self.assertEqual(probe["probe_id"], "probe-abc")
        self.assertEqual(probe["hostname"], "rein-mac")
        self.assertEqual(probe["os"], "macos")
        self.assertEqual(probe["arch"], "arm64")
        self.assertEqual(probe["os_version"], "15.2")
        self.assertEqual(probe["probe_version"], "0.2.0")
        self.assertEqual(probe["capabilities"], ["guard", "sync", "eval", "redteam"])
        self.assertEqual(probe["adapters"], ["claude-code-cli"])
        self.assertEqual(probe["actor_id"], "device-owner")
        self.assertEqual(probe["token_id"], tok["token_id"])
        self.assertEqual(probe["status"], "online")
        self.assertTrue(probe["online"])
        agents = {a["agent_id"]: a for a in probe["agents"]}
        self.assertEqual(set(agents), {"claude-code", "claude-portable"})
        self.assertEqual(agents["claude-code"]["kind"], "builtin")
        self.assertTrue(agents["claude-code"]["detected"])
        self.assertEqual(agents["claude-code"]["sessions_found"], 98)
        self.assertTrue(agents["claude-code"]["supports_hook"])
        self.assertFalse(agents["claude-code"]["hook_enabled"])
        self.assertFalse(agents["claude-code"]["executable"])
        self.assertEqual(agents["claude-code"]["paths"], ["/Users/x/.claude/projects"])
        self.assertEqual(agents["claude-portable"]["kind"], "custom")
        self.assertEqual(agents["claude-portable"]["sessions_found"], 12)
        self.assertTrue(agents["claude-portable"]["executable"])
        self.assertEqual(agents["claude-portable"]["paths"], ["D:/Tools/ClaudeData/projects"])
        self.assertEqual(agents["claude-portable"]["errors"], ["no_files"])

        st, detail = self._req("GET", "/api/probes/probe-abc/agents", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200)
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["probe"]["probe_id"], "probe-abc")
        self.assertEqual(len(detail["probe"]["agents"]), 2)

        st, _ = self._req("GET", "/api/probes/no-such-probe/agents", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 404)

        # 未登录访问详情同样 401
        st, _ = self._req("GET", "/api/probes/probe-abc/agents")
        self.assertEqual(st, 401)

    def test_heartbeat_ownership_conflict_and_validation(self) -> None:
        owner_tok = self.httpd.auth.create_probe_token("owner-a", label="a", scope="probe")
        other_tok = self.httpd.auth.create_probe_token("intruder", label="b", scope="probe")

        # adapters 为空时即使 agent 上报 executable=true 也不可执行
        first = _heartbeat_payload("probe-x", adapters=[])
        first["agents"][1]["executable"] = True
        st, _ = self._req("POST", "/api/probe/heartbeat", first, headers={"X-Probe-Token": owner_tok["token"]})
        self.assertEqual(st, 200)
        probe = self.httpd.probe_store.get_probe("probe-x")
        assert probe is not None
        self.assertEqual(probe["adapters"], [])
        self.assertFalse({a["agent_id"]: a for a in probe["agents"]}["claude-portable"]["executable"])

        # 上报 adapters 后，executable=true 的 agent 变为可执行
        st, _ = self._req(
            "POST", "/api/probe/heartbeat", _heartbeat_payload("probe-x"),
            headers={"X-Probe-Token": owner_tok["token"]},
        )
        self.assertEqual(st, 200)
        probe2 = self.httpd.probe_store.get_probe("probe-x")
        assert probe2 is not None
        self.assertTrue({a["agent_id"]: a for a in probe2["agents"]}["claude-portable"]["executable"])

        # 同一 probe_id 换其他主体 token → 403，归属不变
        st, body = self._req(
            "POST", "/api/probe/heartbeat", _heartbeat_payload("probe-x", probe_version="9.9.9"),
            headers={"X-Probe-Token": other_tok["token"]},
        )
        self.assertEqual(st, 403)
        self.assertIn("不属于", body.get("error", ""))
        probe3 = self.httpd.probe_store.get_probe("probe-x")
        assert probe3 is not None
        self.assertEqual(probe3["actor_id"], "owner-a")
        self.assertEqual(probe3["probe_version"], "0.2.0")

        # 缺 probe_id → 400
        st, body = self._req(
            "POST", "/api/probe/heartbeat", _heartbeat_payload(""),
            headers={"X-Probe-Token": owner_tok["token"]},
        )
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
