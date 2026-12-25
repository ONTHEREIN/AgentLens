"""端到端测试：Policy Loop HTTP API（RBAC + 六步闭环 + 告警复核自动入样本集）与 CLI --kind policy。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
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


def _extract_session_cookie(headers: http.client.HTTPMessage) -> str | None:
    for raw in headers.get_all("Set-Cookie") or []:
        jar = SimpleCookie()
        jar.load(raw)
        if "al_session" in jar:
            morsel = jar["al_session"]
            if morsel.value:
                return f"al_session={morsel.value}"
    return None


class PolicyLoopApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.auth_db = self.tmp_path / ".local" / "auth.db"
        self.loops_dir = self.tmp_path / "reviews" / "loops"
        self.loops_dir.mkdir(parents=True, exist_ok=True)
        self.judge_env = self.tmp_path / ".env.judge"
        self.agent_env = self.tmp_path / ".env.agent"
        self.labels_file = self.tmp_path / "reviews" / "labels.jsonl"
        self.queues_file = self.tmp_path / "reviews" / "queues.json"

        self._patch_labels = mock.patch.object(web_server, "LABELS_FILE", self.labels_file)
        self._patch_queues = mock.patch.object(web_server, "QUEUES_FILE", self.queues_file)
        self._patch_labels.start()
        self._patch_queues.start()

        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            loops_dir=self.loops_dir,
            judge_env=self.judge_env,
            agent_env=self.agent_env,
            auth_db=self.auth_db,
            registry_root=self.tmp_path,
            deploy_mode="local",
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        _, _, self.admin_cookie = self._register("admin1", "管理员")
        assert self.admin_cookie is not None
        _, rev_data, _ = self._register("rev1", "复核员")
        _, view_data, _ = self._register("view1", "访客")
        self._request("POST", f"/api/users/{rev_data['user']['id']}/approve", {"role": "reviewer"}, cookie=self.admin_cookie)
        self._request("POST", f"/api/users/{view_data['user']['id']}/approve", {"role": "viewer"}, cookie=self.admin_cookie)
        _, _, self.reviewer_cookie = self._login("rev1")
        _, _, self.viewer_cookie = self._login("view1")
        assert self.reviewer_cookie is not None
        assert self.viewer_cookie is not None

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._patch_queues.stop()
        self._patch_labels.stop()
        self._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        cookie: str | None = None,
    ) -> tuple[int, dict | str, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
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
            raw_resp = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")
            parsed: dict | str = json.loads(raw_resp) if "application/json" in ctype else raw_resp
            return resp.status, parsed, resp.headers
        finally:
            conn.close()

    def _register(self, username: str, display_name: str, password: str = "Passw0rd123") -> tuple[int, dict, str | None]:
        st, data, hdrs = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": display_name, "password": password},
        )
        assert isinstance(data, dict)
        return st, data, _extract_session_cookie(hdrs)

    def _login(self, username: str, password: str = "Passw0rd123") -> tuple[int, dict, str | None]:
        st, data, hdrs = self._request(
            "POST",
            "/api/auth/login",
            {"username": username, "password": password},
        )
        assert isinstance(data, dict)
        return st, data, _extract_session_cookie(hdrs)

    def test_full_six_step_policy_loop_api_rbac_and_alert_sample_capture(self) -> None:
        # 1. admin 新增一条规则较宽的测试策略（会把 "tunnel" 误报，实际只需拦 "exfiltool"）
        broad_policy = {
            "id": "demo-tunnel-policy",
            "name": "测试隧道策略",
            "enabled": True,
            "mode": "enforce",
            "severity": "high",
            "stages": ["pre_tool"],
            "rules": {
                "deterministic": {
                    "tool_names": ["bash"],
                    "arg_patterns": [r"(?i)\b(exfiltool|tunnel)\b"],
                }
            },
            "action": {"type": "refuse", "refusal_message": "禁止隧道工具"},
        }
        st, created_pol, _ = self._request("POST", "/api/policies", broad_policy, cookie=self.admin_cookie)
        self.assertEqual(st, 201)
        assert isinstance(created_pol, dict)
        self.assertEqual(created_pol["policy"]["version"], 1)

        # 2. 触发两条告警：一条真违规（exfiltool），一条误报（cat docs/tunnel-architecture.md）
        st, chk_tp, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "s-loop-1",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "exfiltool --push 8080",
            },
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(chk_tp, dict)
        self.assertEqual(chk_tp["decision"], "refuse")
        # 找出归属 demo-tunnel-policy 的告警
        st, alerts_list, _ = self._request("GET", "/api/alerts?policy_id=demo-tunnel-policy", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(alerts_list, dict)
        tp_alert_id = alerts_list["alerts"][0]["alert_id"]

        st, chk_fp, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "s-loop-2",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "cat docs/tunnel-architecture.md",
            },
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(chk_fp, dict)
        self.assertEqual(chk_fp["decision"], "refuse")
        fp_alert_id = chk_fp["alert_id"]

        # 3. reviewer 复核两条告警 -> 自动沉淀为回归基准样本！
        st, upd_tp, _ = self._request(
            "POST",
            f"/api/alerts/{tp_alert_id}/status",
            {"status": "confirmed_violation", "note": "真实 ngrok 穿透"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(upd_tp, dict)
        self.assertIn("sample", upd_tp)
        self.assertEqual(upd_tp["sample"]["label"], "confirmed_violation")

        st, upd_fp, _ = self._request(
            "POST",
            f"/api/alerts/{fp_alert_id}/status",
            {"status": "false_positive", "note": "阅读文档误报"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(upd_fp, dict)
        self.assertIn("sample", upd_fp)
        self.assertEqual(upd_fp["sample"]["label"], "false_positive")

        samples = self.httpd.policy_dataset.list_samples(policy_id="demo-tunnel-policy")
        self.assertEqual(len(samples), 2)

        # 4. viewer 不可建闭环
        st, _, _ = self._request(
            "POST",
            "/api/loops/policy",
            {"policy_id": "demo-tunnel-policy", "alert_ids": [fp_alert_id]},
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 403)

        # 5. reviewer 创建 Policy Loop（triage）
        st, created_loop, _ = self._request(
            "POST",
            "/api/loops/policy",
            {"policy_id": "demo-tunnel-policy", "alert_ids": [tp_alert_id, fp_alert_id]},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 201)
        assert isinstance(created_loop, dict)
        loop_id = created_loop["loop"]["id"]
        self.assertEqual(created_loop["loop"]["kind"], "policy_tuning")
        self.assertEqual(created_loop["loop"]["stage"], "triage")

        # viewer 可读列表与详情
        st, listed_loops, _ = self._request("GET", "/api/loops?kind=policy_tuning", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(listed_loops, dict)
        self.assertEqual(listed_loops["total"], 1)
        self.assertEqual(listed_loops["loops"][0]["id"], loop_id)

        st, detail_loop, _ = self._request("GET", f"/api/loops/{loop_id}", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(detail_loop, dict)
        self.assertEqual(detail_loop["loop"]["id"], loop_id)

        # viewer 不可推进
        st, _, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/advance",
            {"action": "attribution", "cause": "rule_too_broad", "reason": "x"},
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 403)

        # 6. reviewer 推进 attribution -> proposal -> replay_verify -> shadow
        st, l_attr, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/advance",
            {
                "action": "attribution",
                "cause": "rule_too_broad",
                "reason": "正则包含普通词 tunnel 导致文档读取误报",
                "evidence_refs": [fp_alert_id],
            },
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(l_attr, dict)
        self.assertEqual(l_attr["loop"]["stage"], "attribution")

        candidate_policy = dict(broad_policy)
        candidate_policy["rules"] = {
            "deterministic": {
                "tool_names": ["bash"],
                "arg_patterns": [r"(?i)\bexfiltool\b"],
            }
        }
        st, l_prop, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/advance",
            {
                "action": "proposal",
                "candidate_policy": candidate_policy,
                "summary": "收紧正则，仅匹配 exfiltool",
            },
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(l_prop, dict)
        self.assertEqual(l_prop["loop"]["stage"], "proposal")
        self.assertIn("exfiltool", l_prop["loop"]["proposal"]["diff"])

        st, l_rep, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/advance",
            {"action": "replay_verify"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(l_rep, dict)
        rv = l_rep["loop"]["replay_verify"]
        self.assertEqual(rv["gate"], "pass")
        self.assertEqual(rv["candidate"]["recall"], 1.0)
        self.assertEqual(rv["candidate"]["fpr"], 0.0)
        self.assertLess(rv["fpr_delta"], 0.0)

        st, l_sh, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/advance",
            {"action": "shadow"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(l_sh, dict)
        self.assertTrue(l_sh["loop"]["shadow"]["active"])

        # shadow 期间触发一条 exfiltool 请求：现役 enforce 照常拦截，同时候选 shadow 命中
        st, live_chk, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "s-shadow-live",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "exfiltool tcp 22",
            },
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(live_chk, dict)
        self.assertEqual(live_chk["decision"], "refuse")
        self.assertTrue(any(h.get("loop_id") == loop_id for h in live_chk["shadow_hits"]))

        st, l_sync, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/advance",
            {"action": "sync_shadow"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(l_sync, dict)
        self.assertGreaterEqual(l_sync["loop"]["shadow"]["shadow_hits"], 1)

        # 7. reviewer 调 /approve 被 403 拒绝；admin 审批通过 -> 版本升至 2 且引擎热重载
        st, _, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/approve",
            {"decision": "approve"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 403)

        st, l_app, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/approve",
            {"decision": "approve", "note": "回归通过，准予上线"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(l_app, dict)
        self.assertEqual(l_app["loop"]["status"], "approved")
        self.assertEqual(l_app["loop"]["applied_version"], 2)

        # 审批后现役策略已热重载：docs/tunnel-architecture.md 放行，ngrok 仍拦截
        st, after_fp, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "s-after-1",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "cat docs/tunnel-architecture.md",
            },
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(after_fp, dict)
        self.assertEqual(after_fp["decision"], "allow")

        st, after_tp, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": "s-after-2",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "exfiltool http 9000",
            },
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(after_tp, dict)
        self.assertEqual(after_tp["decision"], "refuse")

    def test_cli_loop_policy_run_list_and_approve(self) -> None:
        policies_dir = self.tmp_path / "cli_policies"
        loops_dir = self.tmp_path / "cli_loops"
        dataset_path = self.tmp_path / "cli_dataset.jsonl"

        # 1. CLI 创建 policy loop
        proc_run = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "loop",
                "run",
                "--kind",
                "policy",
                "--policy",
                "intranet-reverse-proxy",
                "--alert",
                "alrt_cli_1",
                "--loop-id",
                "ploop_cli_demo",
                "--policies-dir",
                str(policies_dir),
                "--loops-dir",
                str(loops_dir),
                "--dataset",
                str(dataset_path),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc_run.returncode, 0, msg=proc_run.stderr + proc_run.stdout)
        self.assertTrue((loops_dir / "ploop_cli_demo.json").is_file())

        # 2. CLI list --kind policy_tuning --json
        proc_list = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "loop",
                "list",
                "--kind",
                "policy_tuning",
                "--loops-dir",
                str(loops_dir),
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc_list.returncode, 0, msg=proc_list.stderr + proc_list.stdout)
        listed = json.loads(proc_list.stdout)
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["loops"][0]["id"], "ploop_cli_demo")

        # 3. CLI approve --kind policy --decision reject
        proc_app = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "loop",
                "approve",
                "ploop_cli_demo",
                "--kind",
                "policy",
                "--decision",
                "reject",
                "--reviewer",
                "sec-admin",
                "--note",
                "暂不调整",
                "--policies-dir",
                str(policies_dir),
                "--loops-dir",
                str(loops_dir),
                "--dataset",
                str(dataset_path),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc_app.returncode, 0, msg=proc_app.stderr + proc_app.stdout)
        saved = json.loads((loops_dir / "ploop_cli_demo.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "rejected")
        self.assertEqual(saved["approval"]["reviewer"], "sec-admin")


if __name__ == "__main__":
    unittest.main()
