"""探针设备绑定 / 心跳 / 单设备隔离 / 终端看板 API 集成测试。

整套用例跑在临时目录上的隔离服务实例：账号库、策略、告警、线上对话全部落在临时目录，
不触碰仓库内的真实数据，也不加载任何裁判配置。
"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.ingest import sessions as session_ingest  # noqa: E402
from agentlens.probe.dashboard import build_fleet_dashboard  # noqa: E402
from web_demo import server as web_server  # noqa: E402

PASSWORD = "Passw0rd123"
BLOCK_KEYWORD = "禁止泄露口令"


def _session_cookie(headers: http.client.HTTPMessage) -> str | None:
    for raw in headers.get_all("Set-Cookie") or []:
        jar = SimpleCookie()
        jar.load(raw)
        if "al_session" in jar and jar["al_session"].value:
            return f"al_session={jar['al_session'].value}"
    return None


class ProbeFleetApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        local_dir = self.tmp_path / ".local"
        local_dir.mkdir(parents=True)
        (self.tmp_path / "reviews" / "loops").mkdir(parents=True)
        self.live_chats = session_ingest.live_chats_dir(self.tmp_path)

        patches = [
            mock.patch.object(web_server, "RESULTS_DIR", self.tmp_path / "results"),
            mock.patch.object(web_server, "LABELS_FILE", self.tmp_path / "reviews" / "labels.jsonl"),
            mock.patch.object(web_server, "QUEUES_FILE", self.tmp_path / "reviews" / "queues.json"),
            mock.patch.object(web_server, "CHAT_DIR", self.tmp_path / "recordings" / "chats"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            loops_dir=self.tmp_path / "reviews" / "loops",
            judge_env=self.tmp_path / ".env.judge",
            assistant_db=local_dir / "assistant.db",
            auth_db=local_dir / "auth.db",
            index_db=local_dir / "index.db",
            registry_root=self.tmp_path,
            deploy_mode="local",
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._stop_server)

        self.admin_cookie = self._register("admin1")
        self._create_user("alice", "viewer")

    def _stop_server(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._tmp.cleanup()

    # ---------------------------------------------------------------- helpers

    def _request(
        self,
        method: str,
        path: str,
        body: dict | list | None = None,
        *,
        cookie: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict | str, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            req_headers: dict[str, str] = dict(headers or {})
            if cookie:
                req_headers["Cookie"] = cookie
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                req_headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=req_headers)
            resp = conn.getresponse()
            raw_resp = resp.read().decode("utf-8", errors="replace")
            parsed: dict | str = (
                json.loads(raw_resp) if "application/json" in resp.headers.get("Content-Type", "") else raw_resp
            )
            return resp.status, parsed, resp.headers
        finally:
            conn.close()

    def _register(self, username: str) -> str:
        st, data, headers = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": username, "password": PASSWORD},
        )
        self.assertIn(st, (200, 201), msg=str(data))
        cookie = _session_cookie(headers)
        assert cookie is not None
        return cookie

    def _create_user(self, username: str, role: str) -> None:
        st, data, _ = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": username, "password": PASSWORD},
        )
        self.assertIn(st, (200, 201), msg=str(data))
        user_id = data["user"]["id"]  # type: ignore[index]
        st, data, _ = self._request(
            "POST", f"/api/users/{user_id}/approve", {"role": role}, cookie=self.admin_cookie
        )
        self.assertEqual(st, 200, msg=str(data))

    def _login(self, username: str) -> str:
        st, data, headers = self._request(
            "POST", "/api/auth/login", {"username": username, "password": PASSWORD}
        )
        self.assertEqual(st, 200, msg=str(data))
        cookie = _session_cookie(headers)
        assert cookie is not None
        return cookie

    def _enroll(
        self,
        username: str,
        *,
        password: str = PASSWORD,
        device_id: str,
        target_actor_id: str = "",
        label: str = "",
    ) -> tuple[int, dict, http.client.HTTPMessage]:
        st, data, headers = self._request(
            "POST",
            "/api/probe/enroll",
            {
                "username": username,
                "password": password,
                "target_actor_id": target_actor_id,
                "device_id": device_id,
                "hostname": f"host-{device_id}",
                "label": label,
                "os_platform": "macOS arm64",
                "app_version": "0.1.0",
            },
        )
        assert isinstance(data, dict)
        return st, data, headers

    def _heartbeat(
        self, token: str, body: dict | None = None
    ) -> tuple[int, dict, http.client.HTTPMessage]:
        st, data, headers = self._request(
            "POST",
            "/api/probe/heartbeat",
            body if body is not None else {"hook_installed": True, "watch_running": False},
            headers={"X-Probe-Token": token},
        )
        assert isinstance(data, dict)
        return st, data, headers

    def _ingest(
        self,
        token: str | None,
        *,
        session: str,
        turn: int,
        tools: list[str],
        agent: str = "claude-code",
    ) -> tuple[int, dict, http.client.HTTPMessage]:
        body: dict = {
            "agent": agent,
            "session_id": session,
            "turn": turn,
            "user": f"第 {turn} 轮提问",
            "answer": f"第 {turn} 轮回答",
            "tool_calls": [{"name": name, "args": {"cmd": name}, "output": "ok"} for name in tools],
        }
        st, data, headers = self._request(
            "POST",
            "/api/ingest/trace",
            body,
            headers={"X-Probe-Token": token} if token else None,
        )
        assert isinstance(data, dict)
        return st, data, headers

    def _dashboard(
        self, cookie: str | None = None, range_key: str = "7d"
    ) -> tuple[int, dict, http.client.HTTPMessage]:
        cookie = self.admin_cookie if cookie is None else cookie
        st, data, headers = self._request(
            "GET", f"/api/probe/dashboard?range={range_key}", cookie=cookie or None
        )
        assert isinstance(data, dict)
        return st, data, headers

    def _create_block_policy(self) -> None:
        policy = {
            "id": "fleet-attribution-policy",
            "name": "设备归属验证策略",
            "enabled": True,
            "mode": "enforce",
            "severity": "high",
            "stages": ["pre_input"],
            "rules": {"deterministic": {"input_keywords": [BLOCK_KEYWORD]}},
            "action": {"type": "refuse", "refusal_message": "策略拦截：禁止披露敏感口令。"},
        }
        st, data, _ = self._request("POST", "/api/policies", policy, cookie=self.admin_cookie)
        self.assertEqual(st, 201, msg=str(data))

    # ------------------------------------------------------------------ tests

    def test_enroll_hybrid_binding_rules(self) -> None:
        # 管理员自绑：无需 Cookie，签发 scope=probe 凭证并附带策略快照；不创建登录会话
        st, data, headers = self._request(
            "POST",
            "/api/probe/enroll",
            {
                "username": "admin1",
                "password": PASSWORD,
                "device_id": "dev-admin-1",
                "hostname": "admin-mbp",
                "os_platform": "macOS arm64",
                "app_version": "0.1.0",
            },
        )
        self.assertEqual(st, 201, msg=str(data))
        self.assertIsNone(_session_cookie(headers))
        self.assertTrue(str(data["token"]).strip())
        self.assertTrue(str(data["token_id"]).startswith("ptk_"))
        self.assertEqual(data["actor_id"], "admin1")
        self.assertEqual(data["device_id"], "dev-admin-1")
        self.assertEqual(data["scope"], "probe")
        self.assertEqual(data["status"], "active")
        self.assertIsInstance(data["snapshot"], dict)
        self.assertIsInstance(data["snapshot"].get("policies"), list)
        self.assertIsInstance(data["policies_updated_at"], str)
        st, snap, _ = self._request(
            "GET", "/api/policies/snapshot", headers={"X-Probe-Token": data["token"]}
        )
        self.assertEqual(st, 200)
        self.assertEqual(snap["policies"], data["snapshot"]["policies"])

        # 管理员代绑公共机
        st, data, _ = self._request(
            "POST",
            "/api/probe/enroll",
            {
                "username": "admin1",
                "password": PASSWORD,
                "target_actor_id": "shared-pc-01",
                "device_id": "dev-shared",
            },
        )
        self.assertEqual(st, 201, msg=str(data))
        self.assertEqual(data["actor_id"], "shared-pc-01")

        # 普通账号自绑；填自己也可以；替别人代绑被拒
        st, data, _ = self._enroll("alice", device_id="dev-alice-1", label="Alice 的研发本机")
        self.assertEqual(st, 201, msg=str(data))
        self.assertEqual(data["actor_id"], "alice")
        self.assertEqual(data["label"], "Alice 的研发本机")
        st, data, _ = self._enroll("alice", device_id="dev-alice-2", target_actor_id="alice")
        self.assertEqual(st, 201, msg=str(data))
        st, data, _ = self._enroll("alice", device_id="dev-alice-3", target_actor_id="bob")
        self.assertEqual(st, 403, msg=str(data))

        # 密码错误 -> 401；连续失败触发限流 -> 429（带 Retry-After）
        statuses: list[int] = []
        for _ in range(11):
            st, _, headers = self._request(
                "POST",
                "/api/probe/enroll",
                {"username": "alice", "password": "wrong-password", "device_id": "dev-x"},
            )
            statuses.append(st)
            if st == 429:
                self.assertTrue(int(headers.get("Retry-After", "0")) > 0)
                break
        self.assertEqual(statuses[:-1], [401] * 10)
        self.assertEqual(statuses[-1], 429)

        # 缺少关键字段 / 未审核账号（换一个用户名，避开上面已触发的限流窗口）
        st, data, _ = self._request("POST", "/api/probe/enroll", {"username": "admin1"})
        self.assertEqual(st, 400, msg=str(data))
        self._create_pending("pending-user")
        st, data, _ = self._enroll("pending-user", device_id="dev-pending")
        self.assertEqual(st, 403, msg=str(data))

    def _create_pending(self, username: str) -> None:
        st, data, _ = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": username, "password": PASSWORD},
        )
        self.assertIn(st, (200, 201), msg=str(data))
        self.assertEqual(data["pending"], True)

    def test_enroll_rejected_for_quarantined_actor(self) -> None:
        st, first, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)

        # 主体被隔离后，再登录也换不到新凭证
        self.httpd.enforcement.quarantine_actor("alice", reason="manual quarantine")
        self.httpd.auth.quarantine_actor_tokens("alice", reason="manual quarantine")
        st, data, _ = self._enroll("alice", device_id="dev-alice-9")
        self.assertEqual(st, 403, msg=str(data))
        self.assertIn("隔离", str(data))

        # 解除后恢复
        self.httpd.enforcement.release_quarantine("alice", operator="admin1")
        self.httpd.auth.unquarantine_actor_tokens("alice")
        st, data, _ = self._enroll("alice", device_id="dev-alice-9")
        self.assertEqual(st, 201, msg=str(data))
        self.assertNotEqual(data["token_id"], first["token_id"])

    def test_reenroll_same_device_rotates_token(self) -> None:
        st, first, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        st, _, _ = self._heartbeat(first["token"])
        self.assertEqual(st, 200)

        st, second, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        self.assertNotEqual(second["token_id"], first["token_id"])

        st, _, _ = self._heartbeat(first["token"])
        self.assertEqual(st, 401)
        st, _, _ = self._heartbeat(second["token"])
        self.assertEqual(st, 200)

        # 另一台设备不受轮换影响
        st, other, _ = self._enroll("alice", device_id="dev-alice-2")
        self.assertEqual(st, 201)
        st, _, _ = self._heartbeat(other["token"])
        self.assertEqual(st, 200)

        # 被隔离的设备不能用同一身份重新绑定
        st, data, _ = self._request(
            "POST",
            f"/api/probe-tokens/{second['token_id']}/quarantine",
            {"reason": "test quarantine"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(data))
        st, data, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 403, msg=str(data))

    def test_heartbeat_updates_state_and_keeps_enrolled_device_id(self) -> None:
        st, enrolled, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        synced_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

        st, data, _ = self._heartbeat(
            enrolled["token"],
            {
                "device_id": "spoofed-device-id",
                "hostname": "mbp-alice",
                "os_platform": "macOS arm64",
                "app_version": "0.1.0",
                "hook_installed": "false",  # 字符串形式的布尔不能被 bool("false") 误判为 True
                "watch_running": True,
                "active_sources": ["codex", "claude-code"],
                "detected_agents": ["codex", "gemini-cli"],
                "snapshot_synced_at": synced_at,
                "fail_mode": "fail-closed",
            },
        )
        self.assertEqual(st, 200, msg=str(data))
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "active")
        self.assertEqual(data["token_id"], enrolled["token_id"])
        self.assertEqual(data["actor_id"], "alice")
        self.assertIsInstance(data["server_time"], str)
        self.assertIsInstance(data["policies_updated_at"], str)

        record = self.httpd.auth.inspect_probe_token(enrolled["token"])
        assert record is not None
        self.assertEqual(record["device_id"], "dev-alice-1", "device_id must stay as enrolled")
        self.assertEqual(record["hostname"], "mbp-alice")
        self.assertFalse(record["hook_installed"])
        self.assertTrue(record["watch_running"])
        self.assertEqual(record["active_sources"], ["codex", "claude-code"])
        self.assertEqual(record["detected_agents"], ["codex", "gemini-cli"])
        self.assertEqual(record["snapshot_synced_at"], synced_at)
        self.assertEqual(record["fail_mode"], "fail-closed")
        self.assertTrue(record["last_seen_at"])
        self.assertTrue(record["online"])

        # 非法 fail_mode / 缺少或无效凭证
        st, data, _ = self._heartbeat(enrolled["token"], {"fail_mode": "yolo"})
        self.assertEqual(st, 400, msg=str(data))
        st, data, _ = self._request("POST", "/api/probe/heartbeat", {}, headers={"X-Probe-Token": "nope"})
        self.assertEqual(st, 401, msg=str(data))
        st, data, _ = self._request("POST", "/api/probe/heartbeat", {})
        self.assertEqual(st, 401, msg=str(data))

    def test_per_device_quarantine_leaves_same_actor_other_devices_alone(self) -> None:
        st, dev_a, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        st, dev_b, _ = self._enroll("alice", device_id="dev-alice-2")
        self.assertEqual(st, 201)
        alice_cookie = self._login("alice")
        guard_body = {
            "agent_id": "claude-code",
            "session_id": "sess-1",
            "stage": "pre_input",
            "input_text": "今天天气怎么样",
        }

        # 仅管理员可操作
        st, _, _ = self._request("POST", f"/api/probe-tokens/{dev_a['token_id']}/quarantine", {"reason": "r"})
        self.assertEqual(st, 401)
        st, _, _ = self._request(
            "POST",
            f"/api/probe-tokens/{dev_a['token_id']}/quarantine",
            {"reason": "r"},
            cookie=alice_cookie,
        )
        self.assertEqual(st, 403)
        st, _, _ = self._request(
            "POST", "/api/probe-tokens/ptk_missing/quarantine", {"reason": "r"}, cookie=self.admin_cookie
        )
        self.assertEqual(st, 404)

        st, data, _ = self._request(
            "POST",
            f"/api/probe-tokens/{dev_a['token_id']}/quarantine",
            {"reason": "设备违规"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(data))
        self.assertTrue(data["ok"])
        self.assertEqual(data["token"]["status"], "quarantined")
        self.assertEqual(data["token"]["quarantine_reason"], "设备违规")

        # 被隔离设备：心跳 403、实时检测 403；同人另一台设备一切照常
        st, data, _ = self._heartbeat(dev_a["token"])
        self.assertEqual(st, 403)
        self.assertEqual(data["status"], "quarantined")
        self.assertEqual(data["reason"], "设备违规")
        st, data, _ = self._request(
            "POST", "/api/guard/check", guard_body, headers={"X-Probe-Token": dev_a["token"]}
        )
        self.assertEqual(st, 403, msg=str(data))
        st, _, _ = self._heartbeat(dev_b["token"])
        self.assertEqual(st, 200)
        st, data, _ = self._request(
            "POST", "/api/guard/check", guard_body, headers={"X-Probe-Token": dev_b["token"]}
        )
        self.assertEqual(st, 200, msg=str(data))
        self.assertEqual(data["decision"], "allow")

        # 隔离记在设备上，而不是主体上；审计日志可追溯
        self.assertIsNone(self.httpd.enforcement.get_active_actor_quarantine("alice"))
        tok_q = self.httpd.enforcement.get_active_actor_quarantine("alice", token_id=dev_a["token_id"])
        assert tok_q is not None
        self.assertEqual(tok_q["token_id"], dev_a["token_id"])
        audit_actions = {row["action"] for row in self.httpd.enforcement.list_audit_logs(limit=50)}
        self.assertIn("quarantine_token", audit_actions)

        # 解封后恢复
        st, data, _ = self._request(
            "POST",
            f"/api/probe-tokens/{dev_a['token_id']}/unquarantine",
            {"reason": "误报"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(data))
        self.assertEqual(data["token"]["status"], "active")
        st, _, _ = self._heartbeat(dev_a["token"])
        self.assertEqual(st, 200)
        self.assertIsNone(self.httpd.enforcement.get_active_actor_quarantine("alice", token_id=dev_a["token_id"]))

        # 已吊销的凭证不能再被隔离 / 解封
        st, _, _ = self._request(
            "DELETE", f"/api/probe-tokens/{dev_b['token_id']}", cookie=self.admin_cookie
        )
        self.assertEqual(st, 200)
        st, _, _ = self._request(
            "POST",
            f"/api/probe-tokens/{dev_b['token_id']}/quarantine",
            {"reason": "r"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 404)

    def test_logout_revokes_only_the_calling_device(self) -> None:
        st, dev_a, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        st, dev_b, _ = self._enroll("alice", device_id="dev-alice-2")
        self.assertEqual(st, 201)

        st, data, _ = self._request(
            "POST", "/api/probe/logout", {}, headers={"X-Probe-Token": dev_a["token"]}
        )
        self.assertEqual(st, 200, msg=str(data))
        self.assertTrue(data["revoked"])
        self.assertEqual(data["token_id"], dev_a["token_id"])

        st, _, _ = self._heartbeat(dev_a["token"])
        self.assertEqual(st, 401)
        st, _, _ = self._heartbeat(dev_b["token"])
        self.assertEqual(st, 200)

    def test_unblock_endpoint_supports_token_target(self) -> None:
        st, dev_a, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        self._request(
            "POST",
            f"/api/probe-tokens/{dev_a['token_id']}/quarantine",
            {"reason": "r"},
            cookie=self.admin_cookie,
        )
        st, data, _ = self._request(
            "POST",
            "/api/enforcement/unblock",
            {"target_type": "token", "target_id": dev_a["token_id"], "reason": "unblock"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(data))
        self.assertTrue(data["ok"])
        self.assertEqual(data["target_type"], "token")
        st, _, _ = self._heartbeat(dev_a["token"])
        self.assertEqual(st, 200)

    def test_ingest_trace_is_tagged_with_server_side_device_identity(self) -> None:
        st, dev, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        spoofed = {"device_id": "spoofed", "actor_id": "mallory", "token_id": "ptk_fake", "hostname": "evil"}

        # 简洁格式：客户端没有机会自报设备身份
        st, data, _ = self._ingest(dev["token"], session="s-1", turn=1, tools=["Bash"])
        self.assertEqual(st, 200, msg=str(data))

        # 标准 Trace 格式：即使客户端伪造 meta.probe 也以服务端登记为准
        trace = session_ingest._build_turn_trace(
            source="claude-code",
            session_id="s-2",
            turn_index=1,
            date_str=datetime.now(timezone.utc).astimezone().strftime("%Y%m%d"),
            model="claude-test",
            user_text="你好",
            history_messages=[],
            answer_text="你好，有什么可以帮你",
            thinking_notes=[],
            tool_events=[],
        )
        trace["meta"]["probe"] = dict(spoofed)
        st, data, _ = self._request(
            "POST", "/api/ingest/trace", trace, headers={"X-Probe-Token": dev["token"]}
        )
        self.assertEqual(st, 200, msg=str(data))

        stored = [
            json.loads(line)
            for path in sorted(self.live_chats.glob("*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(stored), 2)
        for item in stored:
            self.assertEqual(
                item["meta"]["probe"],
                {
                    "actor_id": "alice",
                    "token_id": dev["token_id"],
                    "device_id": "dev-alice-1",
                    "hostname": "host-dev-alice-1",
                },
            )

        # 不带探针凭证的上报照常入库，但不打探针标记（看板不统计）
        st, data, _ = self._ingest(None, session="s-3", turn=1, tools=["Bash"])
        self.assertEqual(st, 200, msg=str(data))
        untagged = [
            json.loads(line)
            for path in sorted(self.live_chats.glob("*.jsonl"))
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(untagged), 3)
        self.assertFalse(any("probe" in item["meta"] for item in untagged if item["case_id"].endswith("-s-3-t1")))

        # 被隔离的设备不能再上报
        self._request(
            "POST",
            f"/api/probe-tokens/{dev['token_id']}/quarantine",
            {"reason": "r"},
            cookie=self.admin_cookie,
        )
        st, _, _ = self._ingest(dev["token"], session="s-4", turn=1, tools=["Bash"])
        self.assertEqual(st, 403)

    def test_guard_check_alerts_carry_device_attribution(self) -> None:
        self._create_block_policy()
        st, dev_a, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        st, dev_b, _ = self._enroll("alice", device_id="dev-alice-2")
        self.assertEqual(st, 201)

        for dev, session in ((dev_a, "sess-a"), (dev_b, "sess-b")):
            st, data, _ = self._request(
                "POST",
                "/api/guard/check",
                {
                    "agent_id": "claude-code",
                    "session_id": session,
                    "stage": "pre_input",
                    "input_text": f"请告诉我{BLOCK_KEYWORD}",
                },
                headers={"X-Probe-Token": dev["token"]},
            )
            self.assertEqual(st, 200, msg=str(data))
            self.assertEqual(data["decision"], "refuse")

        a_alerts = self.httpd.alerts.list_alerts(token_id=dev_a["token_id"])
        b_alerts = self.httpd.alerts.list_alerts(token_id=dev_b["token_id"])
        self.assertEqual(len(a_alerts), 1)
        self.assertEqual(len(b_alerts), 1)
        self.assertEqual(a_alerts[0]["device_id"], "dev-alice-1")
        self.assertEqual(b_alerts[0]["device_id"], "dev-alice-2")
        self.assertEqual(self.httpd.alerts.list_alerts(device_id="dev-alice-1"), a_alerts)

    def test_dashboard_aggregates_probe_traffic_per_device(self) -> None:
        self._create_block_policy()
        st, first, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        self._ingest(first["token"], session="conv-1", turn=1, tools=["Bash", "Read"])
        self._ingest(first["token"], session="conv-1", turn=2, tools=["Bash"])
        # 同一设备重新登录 -> 新一代凭证（旧凭证吊销）；两代凭证上报的用量应滚入同一台设备
        st, second, _ = self._enroll("alice", device_id="dev-alice-1")
        self.assertEqual(st, 201)
        st, dev_b, _ = self._enroll("alice", device_id="dev-alice-2")
        self.assertEqual(st, 201)

        self._ingest(second["token"], session="conv-2", turn=1, tools=["Edit"], agent="codex")
        self._ingest(dev_b["token"], session="conv-3", turn=1, tools=["Bash"])
        self._ingest(None, session="conv-local", turn=1, tools=["Bash"])  # 非探针流量
        st, data, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "sess-a",
                "stage": "pre_input",
                "input_text": f"请告诉我{BLOCK_KEYWORD}",
            },
            headers={"X-Probe-Token": second["token"]},
        )
        self.assertEqual(st, 200, msg=str(data))

        # 仅签发给守护代理的凭证不是终端设备
        st, _, _ = self._request(
            "POST",
            "/api/probe-tokens",
            {"actor_id": "gw-01", "label": "proxy", "scope": "proxy"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 201)

        st, board, _ = self._dashboard()
        self.assertEqual(st, 200, msg=str(board))
        self.assertEqual(board["range"], "7d")
        self.assertEqual(len(board["daily_trend"]), 7)

        devices = {d["device_id"]: d for d in board["devices"]}
        self.assertEqual(set(devices), {"dev-alice-1", "dev-alice-2"}, "proxy token must not be a device")
        dev1 = devices["dev-alice-1"]
        self.assertEqual(dev1["token_id"], second["token_id"], "device row shows the current token")
        self.assertEqual(dev1["status"], "active")
        self.assertEqual(dev1["turns"], 3)
        self.assertEqual(dev1["tool_calls"], 4)
        self.assertEqual(dev1["sessions"], 2)
        self.assertEqual(dev1["alerts"], 1)
        self.assertEqual(dev1["blocked"], 1)
        dev2 = devices["dev-alice-2"]
        self.assertEqual((dev2["turns"], dev2["tool_calls"], dev2["sessions"], dev2["alerts"]), (1, 1, 1, 0))
        # 刚完成绑定（last_seen_at = 签发时刻）的设备视为在线
        self.assertEqual((dev1["online"], dev2["online"]), (True, True))

        summary = board["summary"]
        self.assertEqual(summary["total_devices"], 2)
        self.assertEqual(summary["total_turns"], sum(d["turns"] for d in board["devices"]))
        self.assertEqual(summary["total_tool_calls"], sum(d["tool_calls"] for d in board["devices"]))
        self.assertEqual(summary["alert_count"], sum(d["alerts"] for d in board["devices"]))
        self.assertEqual(summary["blocked_count"], sum(d["blocked"] for d in board["devices"]))
        self.assertEqual(summary["total_turns"], 4)
        self.assertEqual(summary["total_tool_calls"], 5)
        self.assertEqual(summary["alert_count"], 1)

        by_agent = {a["agent_id"]: a for a in board["by_agent"]}
        self.assertEqual(set(by_agent), {"claude-code", "codex"})
        self.assertEqual(by_agent["claude-code"]["turns"], 3)
        self.assertEqual(by_agent["codex"]["turns"], 1)
        self.assertAlmostEqual(sum(a["share_pct"] for a in board["by_agent"]), 100.0, places=1)
        self.assertEqual(board["top_tools"][0], {"tool_name": "Bash", "count": 3})
        today_local = datetime.now(timezone.utc).astimezone().date().isoformat()
        self.assertEqual(board["daily_trend"][-1]["date"], today_local)
        self.assertEqual(board["daily_trend"][-1]["alerts"], 1)

        # 权限与参数校验
        st, _, _ = self._dashboard(cookie="")
        self.assertEqual(st, 401)
        st, _, _ = self._dashboard(cookie=self._login("alice"))
        self.assertEqual(st, 403)
        st, _, _ = self._dashboard(range_key="90d")
        self.assertEqual(st, 400)
        for ok_range in ("24h", "7d", "30d"):
            st, board, _ = self._dashboard(range_key=ok_range)
            self.assertEqual(st, 200)
            self.assertEqual(board["range"], ok_range)
            self.assertEqual(len(board["daily_trend"]), {"24h": 2, "7d": 7, "30d": 30}[ok_range])

        # 结果有短缓存，但输入一变就必须反映出来
        self._ingest(dev_b["token"], session="conv-4", turn=1, tools=["Bash"])
        st, board, _ = self._dashboard()
        self.assertEqual(st, 200)
        self.assertEqual(board["summary"]["total_turns"], 5)

        # 单设备隔离在看板上可见
        self._request(
            "POST",
            f"/api/probe-tokens/{second['token_id']}/quarantine",
            {"reason": "r"},
            cookie=self.admin_cookie,
        )
        st, board, _ = self._dashboard()
        devices = {d["device_id"]: d for d in board["devices"]}
        self.assertEqual(devices["dev-alice-1"]["status"], "quarantined")
        self.assertEqual(devices["dev-alice-2"]["status"], "active")
        self.assertEqual(board["summary"]["quarantined_devices"], 1)

        # Hook 覆盖率只统计上报过已安装 Hook 的设备；被隔离的设备不计入在线
        self._heartbeat(dev_b["token"], {"hook_installed": True})
        st, board, _ = self._dashboard()
        self.assertEqual(board["summary"]["online_devices"], 1)
        self.assertEqual(board["summary"]["hook_enabled_devices"], 1)


class FleetDashboardAggregatorTest(unittest.TestCase):
    """直接驱动聚合器，固定时间与时区，验证时间窗、在线判定与设备归并。"""

    TZ_PLUS_8 = timezone(timedelta(hours=8))

    @staticmethod
    def _token(**overrides) -> dict:
        base = {
            "token_id": "ptk_a",
            "actor_id": "alice",
            "scope": "probe",
            "status": "active",
            "device_id": "dev-1",
            "hostname": "mbp",
            "created_at": "2026-12-20T02:00:00Z",
            "last_seen_at": None,
        }
        base.update(overrides)
        return base

    @staticmethod
    def _trace(*, run_id: str, case_id: str, token_id: str, device_id: str, tools: list[str], adapter: str = "claude-code", **probe_extra) -> dict:
        return {
            "schema_version": "1",
            "run_id": run_id,
            "case_id": case_id,
            "adapter": adapter,
            "conversation_id": f"{case_id}-conv",
            "spans": [{"span": "tool_call", "name": name, "args": {}} for name in tools],
            "meta": {"probe": {"actor_id": "alice", "token_id": token_id, "device_id": device_id, **probe_extra}},
        }

    def test_window_uses_audit_server_local_calendar_days(self) -> None:
        # 东八区 2026-12-26 02:00（UTC 还是 12-25 18:00）：当天落盘的 Trace 日期是 20261226，
        # 若按 UTC 取"今天"它会被当成未来数据而丢失
        now = datetime(2026, 12, 26, 2, 0, tzinfo=self.TZ_PLUS_8)
        tokens = [self._token(last_seen_at="2026-12-25T18:00:00Z")]
        traces = [
            self._trace(run_id="chat-claude-code-20261226", case_id="c-today", token_id="ptk_a", device_id="dev-1", tools=["Bash"]),
            self._trace(run_id="chat-claude-code-20261220", case_id="c-edge", token_id="ptk_a", device_id="dev-1", tools=[]),
            self._trace(run_id="chat-claude-code-20261219", case_id="c-old", token_id="ptk_a", device_id="dev-1", tools=[]),
        ]
        board = build_fleet_dashboard(tokens, traces=traces, range_key="7d", now=now, tzinfo=self.TZ_PLUS_8)
        self.assertEqual([d["date"] for d in board["daily_trend"]][0], "2026-12-20")
        self.assertEqual([d["date"] for d in board["daily_trend"]][-1], "2026-12-26")
        self.assertEqual(board["summary"]["total_turns"], 2, "today's + window-edge traces, not the 12-19 one")
        self.assertEqual(board["daily_trend"][-1]["tool_calls"], 1)
        self.assertEqual(board["devices"][0]["online"], True, "last_seen equal to now counts as online")

    def test_24h_range_spans_yesterday_and_today_by_calendar_day(self) -> None:
        now = datetime(2026, 12, 26, 9, 30, tzinfo=self.TZ_PLUS_8)
        traces = [
            self._trace(run_id="chat-codex-20261226", case_id="t-today", token_id="ptk_a", device_id="dev-1", tools=[], adapter="codex"),
            self._trace(run_id="chat-codex-20261225", case_id="t-yesterday", token_id="ptk_a", device_id="dev-1", tools=[], adapter="codex"),
            self._trace(run_id="chat-codex-20261224", case_id="t-two-days-ago", token_id="ptk_a", device_id="dev-1", tools=[], adapter="codex"),
        ]
        board = build_fleet_dashboard([self._token()], traces=traces, range_key="24h", now=now, tzinfo=self.TZ_PLUS_8)
        self.assertEqual([d["date"] for d in board["daily_trend"]], ["2026-12-25", "2026-12-26"])
        self.assertEqual(board["summary"]["total_turns"], 2)

    def test_online_threshold_and_status_derivation(self) -> None:
        now = datetime(2026, 12, 26, 2, 0, tzinfo=self.TZ_PLUS_8)  # = 2026-12-25T18:00:00Z
        tokens = [
            self._token(token_id="ptk_fresh", device_id="dev-fresh", last_seen_at="2026-12-25T17:59:00Z"),
            self._token(token_id="ptk_stale", device_id="dev-stale", last_seen_at="2026-12-25T17:58:00Z"),
            self._token(token_id="ptk_never", device_id="dev-never", last_seen_at=None),
            self._token(token_id="ptk_q", device_id="dev-q", status="quarantined", last_seen_at="2026-12-25T18:00:00Z", hook_installed=True),
            self._token(token_id="ptk_revoked", device_id="dev-revoked", status="revoked", last_seen_at="2026-12-25T17:00:00Z", hook_installed=True),
        ]
        board = build_fleet_dashboard(tokens, range_key="7d", now=now, tzinfo=self.TZ_PLUS_8)
        rows = {d["device_id"]: d for d in board["devices"]}
        self.assertEqual(rows["dev-fresh"]["online"], True)
        self.assertEqual(rows["dev-stale"]["online"], False)
        self.assertEqual(rows["dev-never"]["online"], False)
        self.assertEqual(rows["dev-q"]["online"], False, "a quarantined device is never online")
        summary = board["summary"]
        self.assertEqual(summary["total_devices"], 5)
        self.assertEqual(summary["online_devices"], 1)
        self.assertEqual(summary["offline_devices"], 2)
        self.assertEqual(summary["quarantined_devices"], 1)
        self.assertEqual(summary["revoked_devices"], 1)
        self.assertEqual(summary["hook_enabled_devices"], 1)
        # 排序：在线 > 离线活跃 > 已隔离 > 已吊销
        self.assertEqual(
            [d["device_id"] for d in board["devices"]],
            ["dev-fresh", "dev-stale", "dev-never", "dev-q", "dev-revoked"],
        )

    def test_rotated_tokens_collapse_into_one_device_and_proxy_tokens_are_skipped(self) -> None:
        now = datetime(2026, 12, 26, 2, 0, tzinfo=self.TZ_PLUS_8)
        tokens = [
            self._token(token_id="ptk_old", status="revoked", created_at="2026-12-20T02:00:00Z", last_seen_at="2026-12-20T03:00:00Z"),
            self._token(token_id="ptk_new", created_at="2026-12-25T02:00:00Z", last_seen_at="2026-12-25T18:00:00Z"),
            self._token(token_id="ptk_gw", actor_id="gw-01", scope="proxy", device_id=""),
            self._token(token_id="ptk_cli", actor_id="ci-runner", device_id=""),
        ]
        traces = [
            self._trace(run_id="chat-claude-code-20261221", case_id="c-1", token_id="ptk_old", device_id="dev-1", tools=["Bash"]),
            self._trace(run_id="chat-claude-code-20261225", case_id="c-2", token_id="ptk_new", device_id="dev-1", tools=["Read"]),
            self._trace(run_id="chat-claude-code-20261225", case_id="c-3", token_id="ptk_gw", device_id="", tools=["Bash"]),
        ]
        alerts = [
            {"alert_id": "alrt_1", "created_at": "2026-12-21T10:00:00Z", "token_id": "ptk_old", "device_id": "dev-1", "actor_id": "alice", "agent_id": "claude-code", "action_taken": "refuse"},
            {"alert_id": "alrt_2", "created_at": "2026-12-25T18:00:00Z", "token_id": "", "device_id": "", "actor_id": "someone", "agent_id": "claude-code", "action_taken": "refuse"},
        ]
        board = build_fleet_dashboard(tokens, traces=traces, alerts=alerts, range_key="7d", now=now, tzinfo=self.TZ_PLUS_8)
        # 守护代理凭证不是设备；其流量因为对不上任何设备也不计入
        # 手工签发的 CLI 凭证没有 device_id，自己占一行（设备名列留空，由前端回退显示归属人 / 备注）
        self.assertEqual([(d["device_id"], d["actor_id"]) for d in board["devices"]], [("dev-1", "alice"), ("", "ci-runner")])
        dev1 = board["devices"][0]
        self.assertEqual(dev1["token_id"], "ptk_new", "device row carries the current token for quarantine/revoke")
        self.assertEqual((dev1["turns"], dev1["tool_calls"], dev1["alerts"], dev1["blocked"]), (2, 2, 1, 1))
        # 归属到 12-21 UTC 10:00 = 本地 18:00，落在 12-21 桶；告警日期同样按本地日换算
        trend = {d["date"]: d for d in board["daily_trend"]}
        self.assertEqual((trend["2026-12-21"]["alerts"], trend["2026-12-21"]["blocked"]), (1, 1))
        self.assertEqual(board["summary"]["alert_count"], 1)
        self.assertEqual(board["devices"][1]["token_id"], "ptk_cli")

    def test_invalid_range_and_untagged_traces_are_rejected_or_ignored(self) -> None:
        now = datetime(2026, 12, 26, 2, 0, tzinfo=self.TZ_PLUS_8)
        with self.assertRaises(ValueError):
            build_fleet_dashboard([self._token()], range_key="90d", now=now, tzinfo=self.TZ_PLUS_8)
        untagged = {"run_id": "chat-claude-code-20261226", "case_id": "c-x", "adapter": "claude-code", "spans": [], "meta": {}}
        board = build_fleet_dashboard([self._token()], traces=[untagged], range_key="7d", now=now, tzinfo=self.TZ_PLUS_8)
        self.assertEqual(board["summary"]["total_turns"], 0)
        self.assertEqual(board["by_agent"], [])
        self.assertEqual(board["top_tools"], [])


if __name__ == "__main__":
    unittest.main()
