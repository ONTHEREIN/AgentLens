"""局域网接入模式（off / probe / full）与探针面 ACL 测试。

覆盖：
- 纯函数：模式归一化、回环判定（含 IPv4-mapped）、各模式放行/拒绝矩阵
- 真实子进程集成：绑定 0.0.0.0 后经本机局域网 IP 访问，验证 probe 模式只放行探针接入
  （enroll → 心跳 → 快照全链路 201/200，管理接口与静态页 403）；full 模式放行审计台
  但内部关停接口仅限回环；off 模式不受 ACL 约束；回环访问任何模式下都不受影响。
"""

from __future__ import annotations

import http.client
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web_demo import server as web_server  # noqa: E402

PASSWORD = "Passw0rd123"


def _local_lan_ip() -> str | None:
    """取本机 RFC1918 局域网 IPv4（优先 192.168/10/172.16）；拿不到返回 None。

    不能只看默认出口 IP：开着 TUN/fake-ip 代理时 UDP connect 会选中 198.18.0.0 之类
    的虚拟网段，所以这里枚举网卡地址并只接受 RFC1918 私网地址。
    """
    import ipaddress
    import re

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
            if ip.is_private:
                # 排除 198.18.0.0/15 等非 RFC1918 的“私网”段（Clash fake-ip/TUN）
                if any(ip in ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
                    found.append(str(ip))
    if not found:
        return None
    # 优先常见家用/办公网段
    found.sort(key=lambda v: (not v.startswith("192.168."), not v.startswith("10."), v))
    return found[0]


class LanAccessPureTest(unittest.TestCase):
    def test_normalize_and_resolve_mode(self) -> None:
        self.assertEqual(web_server.normalize_lan_access_mode(" PROBE "), "probe")
        self.assertEqual(web_server.normalize_lan_access_mode("Full"), "full")
        self.assertEqual(web_server.normalize_lan_access_mode("off"), "off")
        self.assertEqual(web_server.normalize_lan_access_mode(""), "off")
        self.assertEqual(web_server.normalize_lan_access_mode("bogus"), "off")
        self.assertEqual(web_server.normalize_lan_access_mode(None), "off")
        with mock.patch.dict("os.environ", {"AGENTLENS_LAN_ACCESS_MODE": "probe"}, clear=False):
            self.assertEqual(web_server.resolve_lan_access_mode(None), "probe")
            self.assertEqual(web_server.resolve_lan_access_mode("off"), "off")

    def test_loopback_peer_detection(self) -> None:
        for ip in ("127.0.0.1", "127.8.9.10", "::1", "::ffff:127.0.0.1", "0:0:0:0:0:0:0:1"):
            self.assertTrue(web_server.is_loopback_peer(ip), ip)
        for ip in ("192.168.6.20", "10.0.0.5", "8.8.8.8", "fe80::1", "not-an-ip", ""):
            self.assertFalse(web_server.is_loopback_peer(ip), ip)

    def test_probe_mode_allowlist(self) -> None:
        allowed = [
            ("GET", "/api/health"),
            ("GET", "/api/policies/snapshot"),
            ("POST", "/api/probe/enroll"),
            ("POST", "/api/probe/heartbeat"),
            ("POST", "/api/probe/logout"),
            ("POST", "/api/ingest/trace"),
            ("POST", "/api/guard/check"),
        ]
        for method, path in allowed:
            self.assertIsNone(
                web_server.lan_access_denial("probe", method, path, "192.168.6.20"),
                f"{method} {path}",
            )
        denied = [
            ("GET", "/"),
            ("GET", "/api/auth/me"),
            ("GET", "/api/probe-tokens"),
            ("GET", "/api/probe/dashboard"),
            ("POST", "/api/auth/login"),
            ("POST", "/api/probe-tokens"),
            ("POST", "/api/internal/shutdown"),
            ("DELETE", "/api/probe-tokens/t1"),
        ]
        for method, path in denied:
            self.assertIsNotNone(
                web_server.lan_access_denial("probe", method, path, "192.168.6.20"),
                f"{method} {path}",
            )

    def test_off_and_full_modes(self) -> None:
        self.assertIsNone(web_server.lan_access_denial("off", "GET", "/api/auth/me", "192.168.6.20"))
        self.assertIsNone(web_server.lan_access_denial("full", "GET", "/api/auth/me", "192.168.6.20"))
        self.assertIsNone(web_server.lan_access_denial("full", "POST", "/api/probe-tokens", "192.168.6.20"))
        self.assertIsNotNone(
            web_server.lan_access_denial("full", "POST", "/api/internal/shutdown", "192.168.6.20")
        )
        # 回环来源永远放行
        for mode in ("off", "probe", "full"):
            self.assertIsNone(web_server.lan_access_denial(mode, "GET", "/api/auth/me", "127.0.0.1"))
            self.assertIsNone(web_server.lan_access_denial(mode, "POST", "/api/internal/shutdown", "::1"))


class _ServerProcess:
    """启动真实 server.py 子进程（隔离 AGENTLENS_DATA_DIR，不触碰仓库数据）。"""

    def __init__(self, mode: str) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        env["AGENTLENS_DATA_DIR"] = self._tmp.name
        env["PYTHONUTF8"] = "1"
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "web_demo" / "server.py"),
                "--host", "0.0.0.0",
                "--port", "0",
                "--lan-access-mode", mode,
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self.port = self._wait_ready()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line.rstrip("\n"))
        self.lines.put(None)

    def _wait_ready(self) -> int:
        deadline = 40
        try:
            for _ in range(deadline):
                try:
                    line = self.lines.get(timeout=0.5)
                except queue.Empty:
                    if self.proc.poll() is not None:
                        break
                    continue
                if line is None:
                    break
                if line.startswith("AGENTLENS_READY "):
                    payload = json.loads(line.split(" ", 1)[1])
                    return int(payload["port"])
        finally:
            pass
        self.close()
        raise RuntimeError("服务端未在预期时间内打印 AGENTLENS_READY")

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc.stdout is not None:
            try:
                self.proc.stdout.close()
            except OSError:
                pass
        self._tmp.cleanup()


class LanAccessHttpTest(unittest.TestCase):
    def _start(self, mode: str) -> _ServerProcess:
        proc = _ServerProcess(mode)
        self.addCleanup(proc.close)
        return proc

    @staticmethod
    def _request(
        host: str,
        port: int,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict | str, dict[str, str]]:
        conn = http.client.HTTPConnection(host, port, timeout=10)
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
                parsed: dict | str = json.loads(text)
            except json.JSONDecodeError:
                parsed = text
            header_map = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, parsed, header_map
        finally:
            conn.close()

    def _require_lan_ip(self) -> str:
        lan_ip = _local_lan_ip()
        if not lan_ip:
            self.skipTest("本机无可用局域网 IPv4，跳过经局域网地址的集成断言")
        return lan_ip

    def test_probe_mode_over_lan_ip(self) -> None:
        proc = self._start("probe")
        lan_ip = self._require_lan_ip()
        port = proc.port

        # 回环访问不受 ACL 影响：注册管理员与读取会话状态都正常
        st, data, _ = self._request(
            "127.0.0.1", port, "POST", "/api/auth/register",
            body={"username": "lanadmin", "display_name": "LAN Admin", "password": PASSWORD},
        )
        self.assertEqual(st, 200, data)
        st, data, _ = self._request("127.0.0.1", port, "GET", "/api/auth/me")
        self.assertEqual(st, 200, data)
        self.assertEqual(data.get("authenticated"), False)  # type: ignore[union-attr]
        st, data, _ = self._request("127.0.0.1", port, "GET", "/api/settings")
        self.assertEqual(st, 401, data)  # 进入正常鉴权，而非 ACL 403

        # 局域网来源：health 放行且回显模式
        st, data, _ = self._request(lan_ip, port, "GET", "/api/health")
        self.assertEqual(st, 200, data)
        self.assertEqual(data.get("lan_access_mode"), "probe")  # type: ignore[union-attr]

        # 非探针面一律 403
        st, data, _ = self._request(lan_ip, port, "GET", "/api/auth/me")
        self.assertEqual(st, 403, data)
        self.assertIn("仅开放局域网探针接入", json.dumps(data, ensure_ascii=False))
        st, data, _ = self._request(lan_ip, port, "GET", "/")
        self.assertEqual(st, 403, data)
        st, data, _ = self._request(lan_ip, port, "GET", "/api/probe-tokens")
        self.assertEqual(st, 403, data)

        # 探针面完整链路：enroll（混合登录绑定）→ heartbeat → snapshot
        st, data, _ = self._request(
            lan_ip, port, "POST", "/api/probe/enroll",
            body={
                "username": "lanadmin", "password": PASSWORD,
                "device_id": "dev-lan-1", "hostname": "lan-pc", "label": "局域网测试机",
            },
        )
        self.assertEqual(st, 201, data)
        assert isinstance(data, dict)
        token = data.get("token")
        self.assertTrue(token and str(token).startswith("alp_"))
        self.assertEqual(data.get("actor_id"), "lanadmin")

        auth = {"X-Probe-Token": str(token)}
        st, data, _ = self._request(
            lan_ip, port, "POST", "/api/probe/heartbeat",
            body={"device_id": "dev-lan-1", "hostname": "lan-pc", "app_version": "test"},
            headers=auth,
        )
        self.assertEqual(st, 200, data)
        st, data, _ = self._request(lan_ip, port, "GET", "/api/policies/snapshot", headers=auth)
        self.assertEqual(st, 200, data)
        self.assertIn("policies", data)  # type: ignore[operator]

    def test_full_mode_over_lan_ip(self) -> None:
        proc = self._start("full")
        lan_ip = self._require_lan_ip()
        port = proc.port

        self._request(
            "127.0.0.1", port, "POST", "/api/auth/register",
            body={"username": "fulladmin", "display_name": "Full Admin", "password": PASSWORD},
        )
        # 局域网浏览器可打开审计台并登录
        st, data, _ = self._request(lan_ip, port, "GET", "/api/auth/me")
        self.assertEqual(st, 200, data)
        st, data, headers = self._request(
            lan_ip, port, "POST", "/api/auth/login",
            body={"username": "fulladmin", "password": PASSWORD},
        )
        self.assertEqual(st, 200, data)
        cookie = ""
        for part in headers.get("set-cookie", "").split(";"):
            part = part.strip()
            if part.startswith("al_session="):
                cookie = part
        self.assertTrue(cookie)
        st, data, _ = self._request(lan_ip, port, "GET", "/api/settings", headers={"Cookie": cookie})
        self.assertEqual(st, 200, data)

        # 内部关停接口即使来自局域网也先被 ACL 拦下
        st, data, _ = self._request(lan_ip, port, "POST", "/api/internal/shutdown", body={})
        self.assertEqual(st, 403, data)
        self.assertIn("仅允许本机回环访问", json.dumps(data, ensure_ascii=False))

    def test_off_mode_does_not_restrict_lan_source(self) -> None:
        proc = self._start("off")
        lan_ip = self._require_lan_ip()
        port = proc.port
        st, data, _ = self._request(lan_ip, port, "GET", "/api/auth/me")
        self.assertEqual(st, 200, data)
        st, data, _ = self._request(lan_ip, port, "GET", "/api/health")
        self.assertEqual(st, 200, data)
        self.assertNotIn("lan_access_mode", data)  # type: ignore[operator]


if __name__ == "__main__":
    unittest.main()
