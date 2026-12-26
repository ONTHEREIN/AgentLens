"""v0.2.0 托盘探针 App 兼容端点：POST /api/probe/enroll（账号密码登录绑定）与 POST /api/probe/logout（退出解绑）。

覆盖：
- 正确账号密码 enroll → 201 返回 scope=probe 凭证 + 策略快照；凭证可正常心跳并被 /api/probes 看到；
- 错密码 401、缺字段 400、登录限流（与 /api/auth/login 同款 LoginRateLimiter，超限 429 + Retry-After）；
- 非 admin 填他人 target_actor_id → 403；admin 代绑 → actor_id 为被代绑人；主体被隔离 → 403；
- logout：缺 token / 未知 token → 401；有效 token 吊销后 200，再心跳被拒、重复 logout 401；
- 局域网 probe 模式下非回环来源访问 enroll/logout 不再被 ACL 403（真实绑定 0.0.0.0 后经本机局域网 IP 验证）。
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web_demo import server as web_server  # noqa: E402

ADMIN_PASSWORD = "AdminPassword123"
ALICE_PASSWORD = "AlicePassword456"


def _local_lan_ip() -> str | None:
    """取本机 RFC1918 局域网 IPv4（与 test_lan_access_mode 同款：枚举网卡，只接受私网地址）。"""
    raw_outputs: list[str] = []
    for cmd in (["ifconfig"], ["ip", "-o", "-4", "addr", "show"], ["ipconfig"]):
        try:
            raw_outputs.append(subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=5))
        except (OSError, subprocess.SubprocessError):
            continue
    found: list[str] = []
    for out in raw_outputs:
        for m in re.finditer(r"(?:inet (?:addr:)?|IPv4[^:]*:\s*)(\d+\.\d+\.\d+\.\d+)", out):
            try:
                ip = ipaddress.IPv4Address(m.group(1))
            except ValueError:
                continue
            if ip.is_loopback or ip.is_link_local:
                continue
            if any(ip in ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
                found.append(str(ip))
    if not found:
        return None
    found.sort(key=lambda v: (not v.startswith("192.168."), not v.startswith("10."), v))
    return found[0]


class ProbeEnrollLanAllowlistTest(unittest.TestCase):
    """纯函数：probe 模式白名单新增 enroll/logout，其余探针面外端点仍拒绝。"""

    def test_enroll_and_logout_allowed_from_lan_in_probe_mode(self) -> None:
        for path in ("/api/probe/enroll", "/api/probe/logout"):
            self.assertIsNone(
                web_server.lan_access_denial("probe", "POST", path, "192.168.6.20"),
                path,
            )
            # 仅 POST 放行；GET 等其他方法仍拒绝
            self.assertIsNotNone(
                web_server.lan_access_denial("probe", "GET", path, "192.168.6.20"),
                path,
            )
        # probe 模式仍不放行管理面接口
        for method, path in (
            ("POST", "/api/auth/login"),
            ("POST", "/api/probe-tokens"),
            ("GET", "/api/probes"),
            ("DELETE", "/api/probe-tokens/t1"),
        ):
            self.assertIsNotNone(
                web_server.lan_access_denial("probe", method, path, "192.168.6.20"),
                f"{method} {path}",
            )


class _ProbeEnrollServerCase(unittest.TestCase):
    """起一个隔离数据目录的真实 HTTP 服务（随机端口），不写仓库产物。"""

    bind_host = "127.0.0.1"
    lan_access_mode = "off"

    def setUp(self) -> None:
        # 避免宿主环境里的自动建管理员变量干扰「首个注册账号即 admin」的假设
        self._env_patch = mock.patch.dict(
            os.environ, {"AGENTLENS_ADMIN_USER": "", "AGENTLENS_ADMIN_PASSWORD": ""}, clear=False
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.workspace = base / "workspace"
        self.fake_home = base / "scan_home"
        for d in (self.workspace, self.fake_home):
            d.mkdir(parents=True, exist_ok=True)
        self.httpd = web_server.AgentLensHTTPServer(
            (self.bind_host, 0),
            {},
            auth_db=base / "auth.db",
            index_db=base / "index.db",
            assistant_db=base / "assistant.db",
            assistant_env=base / ".env.assistant",
            judge_env=base / ".env.judge",
            loops_dir=base / "loops",
            registry_root=self.workspace,
            mcp_home=self.fake_home,
            deploy_mode="local",
            auto_watch=False,
            lan_access_mode=self.lan_access_mode,
        )
        self.httpd.results_dir = base / "results"
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._shutdown)
        self.admin_cookie = self._register_admin()
        self.admin_id = self.httpd.auth.authenticate("admin", ADMIN_PASSWORD)["id"]

    def _shutdown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._tmp.cleanup()

    # ---------------------------------------------------------------- helpers
    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        headers: dict[str, str] | None = None,
        host: str = "127.0.0.1",
    ) -> tuple[int, dict | str, dict[str, str]]:
        conn = http.client.HTTPConnection(host, self.port, timeout=10)
        try:
            req_headers: dict[str, str] = dict(headers or {})
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                req_headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=req_headers)
            resp = conn.getresponse()
            text = resp.read().decode("utf-8", errors="replace")
            try:
                parsed: dict | str = json.loads(text) if text else {}
            except json.JSONDecodeError:
                parsed = text
            header_map = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, parsed, header_map
        finally:
            conn.close()

    def _register_admin(self) -> str:
        st, data, headers = self._request(
            "POST",
            "/api/auth/register",
            {"username": "admin", "display_name": "管理员", "password": ADMIN_PASSWORD},
        )
        self.assertEqual(st, 200, data)
        # register 只下发一个 Set-Cookie（al_session=<token>; HttpOnly; ...）
        raw_cookie = headers.get("set-cookie", "")
        self.assertTrue(raw_cookie, headers)
        for part in raw_cookie.split(";"):
            part = part.strip()
            if part.startswith("al_session=") and part != "al_session=":
                return part
        self.fail("未获取到管理员会话 Cookie")

    def _create_active_user(self, username: str, password: str, role: str = "viewer") -> dict:
        """注册一个待审核用户并直接审批为活跃账号（测试内进程直连 AuthStore，避免再走 admin 审批 HTTP）。"""
        created = self.httpd.auth.register(username, username.title(), password)
        return self.httpd.auth.approve_user(created["id"], role, self.admin_id)

    def _enroll(self, body: dict, *, host: str = "127.0.0.1") -> tuple[int, dict | str, dict[str, str]]:
        return self._request("POST", "/api/probe/enroll", body, host=host)

    def _heartbeat(self, token: str, probe_id: str = "tray-probe-0001", *, host: str = "127.0.0.1") -> tuple[int, dict | str]:
        st, data, _ = self._request(
            "POST",
            "/api/probe/heartbeat",
            {
                "probe_id": probe_id,
                "host": {"hostname": "tray-mac", "os": "macos", "arch": "arm64"},
                "probe_version": "0.2.0",
                "capabilities": ["guard", "snapshot"],
                "adapters": [],
            },
            headers={"X-Probe-Token": token},
            host=host,
        )
        return st, data


class ProbeEnrollCompatTest(_ProbeEnrollServerCase):
    def test_enroll_valid_credentials_issues_probe_token_and_heartbeat_registers_probe(self) -> None:
        st, data, _ = self._enroll(
            {
                "username": "Admin",
                "password": ADMIN_PASSWORD,
                "device_id": "dev-tray-0001",
                "hostname": "tray-mac",
                "os_platform": "macos",
                "app_version": "0.2.0",
                "label": "前台 MacBook",
            }
        )
        self.assertEqual(st, 201, data)
        assert isinstance(data, dict)
        self.assertTrue(str(data["token"]).startswith("alp_"))
        self.assertTrue(str(data["token_id"]).startswith("ptk_"))
        self.assertEqual(data["actor_id"], "admin")
        self.assertEqual(data["scope"], "probe")
        self.assertEqual(data["status"], "active")
        self.assertEqual(data["device_id"], "dev-tray-0001")
        self.assertEqual(data["hostname"], "tray-mac")
        self.assertEqual(data["label"], "前台 MacBook")
        self.assertIsInstance(data["snapshot"], dict)
        self.assertIn("policies", data["snapshot"])
        updated_at = str(data["policies_updated_at"])
        self.assertTrue(updated_at.endswith("Z"), updated_at)
        datetime.fromisoformat(updated_at.replace("Z", "+00:00"))

        # 绑定拿到的 token 可直接心跳
        hb_st, hb = self._heartbeat(data["token"])
        self.assertEqual(hb_st, 200, hb)
        assert isinstance(hb, dict)
        self.assertTrue(hb["ok"])
        self.assertEqual(hb["policy_snapshot_version"], "")

        # 管理端探针列表能看到该 probe，且归属 admin
        st, probes, _ = self._request("GET", "/api/probes", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200, probes)
        assert isinstance(probes, dict)
        item = next(p for p in probes["probes"] if p["probe_id"] == "tray-probe-0001")
        self.assertEqual(item["actor_id"], "admin")
        self.assertEqual(item["hostname"], "tray-mac")
        self.assertEqual(item["token_id"], data["token_id"])

        # 服务端只落库哈希：列表接口绝不返回明文 token
        st, tokens, _ = self._request("GET", "/api/probe-tokens?actor_id=admin", headers={"Cookie": self.admin_cookie})
        self.assertEqual(st, 200, tokens)
        assert isinstance(tokens, dict)
        rec = next(t for t in tokens["tokens"] if t["token_id"] == data["token_id"])
        self.assertEqual(rec["scope"], "probe")
        self.assertEqual(rec["created_by"], "admin")
        self.assertEqual(rec["label"], "前台 MacBook")
        self.assertNotIn("token", rec)

    def test_enroll_label_fallback_chain(self) -> None:
        # label 显式给出 → 原样保存
        st, data, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD, "label": "前台 Mac"})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["label"], "前台 Mac")  # type: ignore[index]
        # device_label 别名同样生效
        st, data, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD, "device_label": "备用机"})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["label"], "备用机")  # type: ignore[index]
        # 无 label 时退回 hostname
        st, data, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD, "hostname": "tray-win"})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["label"], "tray-win")  # type: ignore[index]
        self.assertEqual(data["hostname"], "tray-win")  # type: ignore[index]
        self.assertEqual(data["device_id"], "")  # type: ignore[index]
        # 全空时兜底 "probe-app"
        st, data, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["label"], "probe-app")  # type: ignore[index]

    def test_enroll_wrong_password_401_and_empty_credentials_400(self) -> None:
        st, data, _ = self._enroll({"username": "admin", "password": "WrongPassword999"})
        self.assertEqual(st, 401, data)
        assert isinstance(data, dict)
        self.assertIn("错误", str(data.get("error", "")))

        st, data, _ = self._enroll({"username": "admin", "password": ""})
        self.assertEqual(st, 400, data)

        st, data, _ = self._enroll({"username": "", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 400, data)

        # 失败尝试未签发任何凭证
        self.assertEqual(self.httpd.auth.list_probe_tokens("admin"), [])

    def test_enroll_rate_limited_like_login_and_success_resets_counter(self) -> None:
        self.httpd.login_limiter.max_attempts = 3

        # 2 次失败后成功：计数应被清零，不会把后续失败累加到超限
        for _ in range(2):
            st, _, _ = self._enroll({"username": "admin", "password": "WrongPassword999"})
            self.assertEqual(st, 401)
        st, data, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 201, data)
        for _ in range(2):
            st, _, _ = self._enroll({"username": "admin", "password": "WrongPassword999"})
            self.assertEqual(st, 401)
        st, data, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 201, data)

        # 连续 3 次失败后（达到上限）第 4 次直接 429 + Retry-After；正确密码同样被限流拦截
        for _ in range(3):
            st, _, _ = self._enroll({"username": "admin", "password": "WrongPassword999"})
            self.assertEqual(st, 401)
        st, data, headers = self._enroll({"username": "admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 429, data)
        self.assertIn("retry-after", headers)
        self.assertGreaterEqual(int(headers["retry-after"]), 1)
        assert isinstance(data, dict)
        self.assertIn("频繁", str(data.get("error", "")))

        # 限流键按用户名隔离：另一个用户名不受影响
        self._create_active_user("alice", ALICE_PASSWORD)
        st, data, _ = self._enroll({"username": "alice", "password": ALICE_PASSWORD})
        self.assertEqual(st, 201, data)

        # 限流键按 lower(username) 归并：大小写变体的 "Admin" 同样命中已超限的 "admin" 桶
        st, data, _ = self._enroll({"username": "Admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 429, data)

    def test_non_admin_cannot_enroll_for_other_actor_but_can_for_self(self) -> None:
        self._create_active_user("alice", ALICE_PASSWORD, "viewer")

        # 非 admin 填他人 target_actor_id → 403，且不签发凭证
        st, data, _ = self._enroll(
            {"username": "alice", "password": ALICE_PASSWORD, "target_actor_id": "admin"}
        )
        self.assertEqual(st, 403, data)
        assert isinstance(data, dict)
        self.assertIn("非管理员", str(data.get("error", "")))
        self.assertEqual(self.httpd.auth.list_probe_tokens("admin"), [])
        self.assertEqual(self.httpd.auth.list_probe_tokens("alice"), [])

        # 非 admin 填自己（与不填等价）→ 201，归属自己
        st, data, _ = self._enroll(
            {"username": "alice", "password": ALICE_PASSWORD, "target_actor_id": "alice"}
        )
        self.assertEqual(st, 201, data)
        self.assertEqual(data["actor_id"], "alice")  # type: ignore[index]
        st, data, _ = self._enroll({"username": "alice", "password": ALICE_PASSWORD})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["actor_id"], "alice")  # type: ignore[index]

        # 非 admin 账号也可以用 Canvas token 正常心跳（归属 alice）
        hb_st, hb = self._heartbeat(data["token"], probe_id="alice-probe-1")  # type: ignore[index]
        self.assertEqual(hb_st, 200, hb)
        probe = self.httpd.probe_store.get_probe("alice-probe-1")
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertEqual(probe["actor_id"], "alice")

    def test_admin_can_enroll_on_behalf_of_target_actor(self) -> None:
        self._create_active_user("alice", ALICE_PASSWORD, "viewer")

        st, data, _ = self._enroll(
            {
                "username": "admin",
                "password": ADMIN_PASSWORD,
                "target_actor_id": "alice",
                "hostname": "alice-pc",
                "label": "Alice 的机器",
            }
        )
        self.assertEqual(st, 201, data)
        assert isinstance(data, dict)
        self.assertEqual(data["actor_id"], "alice")
        self.assertEqual(data["scope"], "probe")

        # 凭证归属被代绑人：心跳写入 probes 时 actor_id=alice，created_by 仍为 admin
        hb_st, hb = self._heartbeat(data["token"], probe_id="alice-probe-2")
        self.assertEqual(hb_st, 200, hb)
        probe = self.httpd.probe_store.get_probe("alice-probe-2")
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertEqual(probe["actor_id"], "alice")
        tokens = self.httpd.auth.list_probe_tokens("alice")
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]["created_by"], "admin")
        self.assertEqual(tokens[0]["label"], "Alice 的机器")

        # 不能被非 alice 的凭证顶替：admin 自己拿这枚 token 心跳也只会记住 alice 的 probe_id
        # （probe_id 首次绑定 actor_id=alice；admin 重新 enroll 自己再心跳同一 probe_id 会被 403）
        st, own, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 201, own)
        hb_st, hb = self._heartbeat(own["token"], probe_id="alice-probe-2")  # type: ignore[index]
        self.assertEqual(hb_st, 403, hb)

    def test_enroll_for_quarantined_actor_forbidden(self) -> None:
        self.httpd.enforcement.quarantine_actor("admin", reason="测试隔离")

        st, data, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 403, data)
        assert isinstance(data, dict)
        self.assertIn("隔离", str(data.get("error", "")))
        self.assertEqual(self.httpd.auth.list_probe_tokens("admin"), [])

        # 解除隔离后可正常绑定
        self.httpd.enforcement.release_quarantine("admin", operator="admin", reason="测试解除")
        st, data, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 201, data)

    def test_logout_revokes_token_and_blocks_further_heartbeat(self) -> None:
        st, enrolled, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD, "hostname": "tray-mac"})
        self.assertEqual(st, 201, enrolled)
        assert isinstance(enrolled, dict)
        token = enrolled["token"]
        token_id = enrolled["token_id"]

        # 解绑前心跳正常
        hb_st, hb = self._heartbeat(token)
        self.assertEqual(hb_st, 200, hb)

        # 缺 token / 未知 token → 401，不发吊销动作
        st, data, _ = self._request("POST", "/api/probe/logout", {})
        self.assertEqual(st, 401, data)
        st, data, _ = self._request(
            "POST", "/api/probe/logout", {}, headers={"X-Probe-Token": "alp_not-a-real-token"}
        )
        self.assertEqual(st, 401, data)
        self.assertEqual(self.httpd.auth.inspect_probe_token(token)["status"], "active")  # type: ignore[index]

        # 有效凭证：200 + 吊销
        st, data, _ = self._request("POST", "/api/probe/logout", {}, headers={"X-Probe-Token": token})
        self.assertEqual(st, 200, data)
        self.assertEqual(data, {"ok": True, "revoked": True, "token_id": token_id})  # type: ignore[arg-type]
        rec = self.httpd.auth.inspect_probe_token(token)
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["status"], "revoked")
        self.assertTrue(rec["revoked_at"])

        # 吊销后同一 token 心跳被拒（v0.3.1 现有鉴权对 revoked 返回 403 revoked）
        hb_st, hb = self._heartbeat(token)
        self.assertIn(hb_st, (401, 403), hb)
        assert isinstance(hb, dict)
        self.assertEqual(hb.get("status"), "revoked")
        # 探针表仍保留登记（心跳未被改写）
        probe = self.httpd.probe_store.get_probe("tray-probe-0001")
        self.assertIsNotNone(probe)

        # 重复 logout：token 已非 active → 401（与有效凭证的 200 区分，保证测试一致）
        st, data, _ = self._request("POST", "/api/probe/logout", {}, headers={"X-Probe-Token": token})
        self.assertEqual(st, 401, data)

        # 吊销只影响这一枚凭证：admin 重新 enroll 得到新 token 仍可心跳
        st, again, _ = self._enroll({"username": "admin", "password": ADMIN_PASSWORD})
        self.assertEqual(st, 201, again)
        hb_st, hb = self._heartbeat(again["token"])  # type: ignore[index]
        self.assertEqual(hb_st, 200, hb)

    def test_logout_rejects_token_without_probe_scope(self) -> None:
        # scope=proxy 的凭证不属于 probe 通道：logout 401，且不会被误吊销
        proxy_tok = self.httpd.auth.create_probe_token("admin", label="proxy-only", scope="proxy", created_by="admin")
        st, data, _ = self._request(
            "POST", "/api/probe/logout", {}, headers={"X-Probe-Token": proxy_tok["token"]}
        )
        self.assertEqual(st, 401, data)
        self.assertEqual(self.httpd.auth.inspect_probe_token(proxy_tok["token"])["status"], "active")  # type: ignore[index]


class ProbeEnrollLanAccessTest(_ProbeEnrollServerCase):
    """probe 模式：真实绑定 0.0.0.0 后从本机局域网 IP 访问 enroll/logout，不再被 ACL 403。"""

    bind_host = "0.0.0.0"
    lan_access_mode = "probe"

    def test_enroll_and_logout_allowed_from_non_loopback_source(self) -> None:
        lan_ip = _local_lan_ip()
        if not lan_ip:
            self.skipTest("本机无可用局域网 IPv4，跳过经局域网地址的集成断言")

        # 挂载点：非探针面管理接口在 LAN 来源仍是 ACL 403
        st, data, _ = self._request("GET", "/api/probes", host=lan_ip)
        self.assertEqual(st, 403, data)
        self.assertIn("仅开放局域网探针接入", json.dumps(data, ensure_ascii=False))

        # 错密码进入业务鉴权 → 401（而非 ACL 403），证明 ACL 已放行 /api/probe/enroll
        st, data, _ = self._enroll({"username": "admin", "password": "WrongPassword999"}, host=lan_ip)
        self.assertEqual(st, 401, data)

        # 正确账号密码从 LAN 来源绑定成功
        st, enrolled, _ = self._enroll(
            {"username": "admin", "password": ADMIN_PASSWORD, "hostname": "lan-tray", "label": "LAN 终端"},
            host=lan_ip,
        )
        self.assertEqual(st, 201, enrolled)
        assert isinstance(enrolled, dict)
        self.assertEqual(enrolled["actor_id"], "admin")
        self.assertEqual(enrolled["scope"], "probe")
        self.assertIn("policies", enrolled["snapshot"])
        token = enrolled["token"]

        # 新凭证经 LAN 来源心跳正常
        hb_st, hb = self._heartbeat(token, probe_id="lan-tray-probe-1", host=lan_ip)
        self.assertEqual(hb_st, 200, hb)

        # logout 同样放行：缺 token → 401（业务错误而非 ACL），有效 token → 200 吊销
        st, data, _ = self._request("POST", "/api/probe/logout", {}, host=lan_ip)
        self.assertEqual(st, 401, data)
        st, data, _ = self._request(
            "POST", "/api/probe/logout", {}, headers={"X-Probe-Token": token}, host=lan_ip
        )
        self.assertEqual(st, 200, data)
        self.assertEqual(data["revoked"], True)  # type: ignore[index]
        self.assertEqual(data["token_id"], enrolled["token_id"])  # type: ignore[index]

        # 吊销后同 token 心跳被拒
        hb_st, hb = self._heartbeat(token, probe_id="lan-tray-probe-1", host=lan_ip)
        self.assertIn(hb_st, (401, 403), hb)


if __name__ == "__main__":
    unittest.main()
