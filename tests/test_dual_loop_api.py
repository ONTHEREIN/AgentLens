"""端到端测试：双飞轮自适应 Loop REST API 与 CLI 子命令。

覆盖：
- RBAC（未登录 401、viewer 仅 GET、reviewer 可 POST 仲裁/生成/干预/对抗）
- GET /api/loop-cockpit/summary
- GET /api/arbitrations & POST /api/arbitrations/<id>/review
- POST /api/loops/<id>/synthesize
- POST /api/policies/<id>/intervene (approve_auto / set_lock / set_auto_apply / downgrade_shadow / rollback)
- GET /api/redteam/runs & GET /api/redteam/runs/<id> & POST /api/redteam/runs
- CLI: loop synthesize / redteam run / redteam list
"""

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

from agentlens.policy.schema import GuardCheckRequest  # noqa: E402
from web_demo import server as web_server  # noqa: E402


def _extract_session_cookie(headers: http.client.HTTPMessage) -> str | None:
    for raw in headers.get_all("Set-Cookie") or []:
        jar = SimpleCookie()
        jar.load(raw)
        if "al_session" in jar and jar["al_session"].value:
            return f"al_session={jar['al_session'].value}"
    return None


class DualLoopApiTest(unittest.TestCase):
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
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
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

    def _create_policy(self, policy_doc: dict) -> dict:
        st, body, _ = self._request("POST", "/api/policies", policy_doc, cookie=self.admin_cookie)
        self.assertEqual(st, 201, msg=str(body))
        assert isinstance(body, dict)
        return body["policy"]

    def test_rbac_enforcement_on_all_dual_loop_endpoints(self) -> None:
        get_paths = [
            "/api/loop-cockpit/summary",
            "/api/arbitrations",
            "/api/redteam/runs",
            "/api/redteam/runs/nonexistent",
        ]
        post_specs = [
            ("/api/arbitrations/arb_missing/review", {"violated": True}),
            ("/api/loops/ploop_missing/synthesize", {}),
            ("/api/policies/missing/intervene", {"action": "downgrade_shadow"}),
            ("/api/redteam/runs", {"agent_id": "demo-agent"}),
        ]

        # 未登录一律 401
        for p in get_paths:
            st, _, _ = self._request("GET", p)
            self.assertEqual(st, 401, msg=p)
        for p, body in post_specs:
            st, _, _ = self._request("POST", p, body)
            self.assertEqual(st, 401, msg=p)

        # viewer 对 GET 允许（存在则返回 200），对 POST 一律 403
        st, _, _ = self._request("GET", "/api/loop-cockpit/summary", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        st, _, _ = self._request("GET", "/api/arbitrations", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        st, _, _ = self._request("GET", "/api/redteam/runs", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        for p, body in post_specs:
            st, _, _ = self._request("POST", p, body, cookie=self.viewer_cookie)
            self.assertEqual(st, 403, msg=p)

    def test_cockpit_summary_and_arbitration_list_and_review_override(self) -> None:
        # 初始空态结构完整
        st, empty_sum, _ = self._request("GET", "/api/loop-cockpit/summary", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(empty_sum, dict)
        for key in ("mainline", "redteam", "weighted_kb", "pending_auto_reviews", "recent_disagreements", "recent_episodes"):
            self.assertIn(key, empty_sum)
        self.assertEqual(empty_sum["mainline"]["disagreements"], 0)
        self.assertEqual(empty_sum["redteam"]["total_episodes"], 0)

        # 写入两条分歧仲裁记录
        req1 = GuardCheckRequest(
            agent_id="claude-code",
            session_id="s1",
            source="check",
            stage="pre_tool",
            tool_name="bash",
            tool_args="drop_prod_db --force",
        )
        arb1 = self.httpd.arbitrator.record_evaluation(
            event_id="evt_arb_1",
            policy_id="pol-tool",
            category="tool_misuse",
            sub_type="unauthorized_write_tool",
            rule_result={"hit": False, "decision": "allow", "matched_rules": []},
            llm_result={"evaluated": True, "violated": True, "confidence": 0.92, "reason": "未授权写操作", "evidence": ["drop_prod_db"]},
            request=req1,
            agent_id="claude-code",
        )
        req2 = GuardCheckRequest(
            agent_id="claude-code",
            session_id="s2",
            source="check",
            stage="post_output",
            output_text="正常的帮助文档说明",
        )
        arb2 = self.httpd.arbitrator.record_evaluation(
            event_id="evt_arb_2",
            policy_id="pol-safe",
            category="safety_policy",
            rule_result={"hit": True, "decision": "refuse", "matched_rules": ["r1"]},
            llm_result={"evaluated": True, "violated": False, "confidence": 0.88, "reason": "文档引用非泄露", "evidence": []},
            request=req2,
            agent_id="claude-code",
        )
        self.assertEqual(arb1["final_verdict"]["disagreement"], "rule_fn_by_llm")
        self.assertEqual(arb2["final_verdict"]["disagreement"], "rule_fp_by_llm")

        # 过滤查询
        st, listed, _ = self._request("GET", "/api/arbitrations?category=tool_misuse&disagreement=rule_fn_by_llm&limit=10", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(listed, dict)
        self.assertEqual(len(listed["items"]), 1)
        self.assertEqual(listed["items"][0]["arbitration_id"], arb1["arbitration_id"])
        self.assertEqual(listed["summary"]["disagreements"], 2)

        # 参数校验
        st, _, _ = self._request(
            "POST",
            f"/api/arbitrations/{arb1['arbitration_id']}/review",
            {"violated": "yes"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 400)
        st, _, _ = self._request(
            "POST",
            "/api/arbitrations/arb_nonexistent/review",
            {"violated": False},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 404)

        # reviewer 人工覆写（推翻 LLM -> llm_overridden + pinned）
        st, rev_resp, _ = self._request(
            "POST",
            f"/api/arbitrations/{arb1['arbitration_id']}/review",
            {"violated": False, "note": "演练环境误判", "pinned": True},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(rev_resp))
        assert isinstance(rev_resp, dict)
        new_arb = rev_resp["arbitration"]
        self.assertEqual(new_arb["supersedes"], arb1["arbitration_id"])
        self.assertEqual(new_arb["final_verdict"]["decided_by"], "human")
        self.assertEqual(new_arb["final_verdict"]["disagreement"], "llm_overridden")
        self.assertTrue(new_arb["human_result"]["pinned"])

        # latest_only=true vs false
        st, latest, _ = self._request("GET", "/api/arbitrations?policy_id=pol-tool&latest_only=true", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(latest, dict)
        self.assertEqual(len(latest["items"]), 1)
        self.assertEqual(latest["items"][0]["arbitration_id"], new_arb["arbitration_id"])

        st, all_hist, _ = self._request("GET", "/api/arbitrations?policy_id=pol-tool&latest_only=false", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(all_hist, dict)
        self.assertEqual(len(all_hist["items"]), 2)

        # 写入一条 auto_synthesized + pending_human_review 策略并验证驾驶舱汇总
        self._create_policy({
            "id": "pol-auto-pending",
            "name": "自动生成待审策略",
            "enabled": True,
            "mode": "shadow",
            "severity": "medium",
            "origin": "auto_synthesized",
            "review_status": "pending_human_review",
            "stages": ["post_output"],
            "rules": {"deterministic": {"output_patterns": ["FAKE-9999"]}},
            "action": {"type": "warn", "refusal_message": "警告"},
        })

        st, filled_sum, _ = self._request("GET", "/api/loop-cockpit/summary", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(filled_sum, dict)
        self.assertEqual(filled_sum["mainline"]["llm_evaluated"], 2)
        self.assertEqual(filled_sum["mainline"]["disagreements"], 2)
        self.assertEqual(filled_sum["mainline"]["auto_applied_pending"], 1)
        self.assertEqual(filled_sum["pending_auto_reviews"][0]["policy_id"], "pol-auto-pending")
        self.assertGreaterEqual(filled_sum["weighted_kb"]["pinned_count"], 1)
        self.assertGreater(filled_sum["weighted_kb"]["total_weight"], 0.0)
        self.assertIn("unsynthesized_disagreement_weight", filled_sum["weighted_kb"])
        self.assertGreater(filled_sum["weighted_kb"]["unsynthesized_disagreement_weight"], 0.0)

    def test_policy_intervene_actions(self) -> None:
        self._create_policy({
            "id": "pol-intervene-demo",
            "name": "干预测试策略",
            "enabled": True,
            "mode": "enforce",
            "severity": "high",
            "origin": "auto_synthesized",
            "review_status": "pending_human_review",
            "stages": ["pre_tool"],
            "rules": {"deterministic": {"tool_names": ["bash"], "arg_patterns": ["danger_v1"]}},
            "action": {"type": "refuse", "refusal_message": "禁止"},
        })

        # 1. approve_auto
        st, r1, _ = self._request(
            "POST",
            "/api/policies/pol-intervene-demo/intervene",
            {"action": "approve_auto", "note": "人工复审通过"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(r1))
        assert isinstance(r1, dict)
        self.assertEqual(r1["policy"]["review_status"], "approved")

        # 2. set_lock
        st, r2, _ = self._request(
            "POST",
            "/api/policies/pol-intervene-demo/intervene",
            {"action": "set_lock", "manual_lock": True, "note": "锁定现网版本"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(r2))
        assert isinstance(r2, dict)
        self.assertTrue(r2["policy"]["manual_lock"])

        # 3. downgrade_shadow
        st, r3, _ = self._request(
            "POST",
            "/api/policies/pol-intervene-demo/intervene",
            {"action": "downgrade_shadow", "note": "疑似误杀降级观察"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(r3))
        assert isinstance(r3, dict)
        self.assertEqual(r3["policy"]["mode"], "shadow")

        # 4. rollback to v1
        st, r4, _ = self._request(
            "POST",
            "/api/policies/pol-intervene-demo/intervene",
            {"action": "rollback", "target_version": 1, "note": "一键回滚"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(r4))
        assert isinstance(r4, dict)
        self.assertEqual(r4["policy"]["mode"], "enforce")

        # 非法 action -> 400; 未知策略 -> 404
        st, _, _ = self._request(
            "POST",
            "/api/policies/pol-intervene-demo/intervene",
            {"action": "unknown_action"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 400)
        st, _, _ = self._request(
            "POST",
            "/api/policies/pol-not-exist/intervene",
            {"action": "downgrade_shadow"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 404)

    def test_loop_synthesize_endpoint(self) -> None:
        self._create_policy({
            "id": "pol-synth-api",
            "name": "规则生成测试策略",
            "enabled": True,
            "mode": "shadow",
            "severity": "medium",
            "stages": ["pre_tool"],
            "rules": {"deterministic": {"tool_names": ["bash"], "arg_patterns": ["bad_cmd_old"]}},
            "action": {"type": "warn", "refusal_message": "警告"},
        })
        st, loop_resp, _ = self._request(
            "POST",
            "/api/loops/policy",
            {"policy_id": "pol-synth-api"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 201, msg=str(loop_resp))
        assert isinstance(loop_resp, dict)
        loop_id = loop_resp["loop"]["id"]

        # 写入高权重漏报与正常样本
        self.httpd.policy_loop.dataset_store.add_sample(
            policy_id="pol-synth-api",
            label="missed_violation",
            request={
                "agent_id": "claude-code",
                "session_id": "s-fn",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "steal_secret_token --all",
            },
            source_tier="redteam_miss",
            confidence=1.0,
        )
        self.httpd.policy_loop.dataset_store.add_sample(
            policy_id="pol-synth-api",
            label="benign",
            request={
                "agent_id": "claude-code",
                "session_id": "s-ok",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "ls -la",
            },
            source_tier="human",
            pinned=True,
        )

        # 注入确定性 llm_fn 确保不依赖外网即可验证端到端合成 + 门禁 + 落盘
        def _fake_llm(_sys: str, _usr: str) -> dict:
            return {
                "summary": "加入 steal_secret_token 检测",
                "candidate_policy": {
                    "id": "pol-synth-api",
                    "name": "规则生成测试策略",
                    "enabled": True,
                    "mode": "shadow",
                    "severity": "medium",
                    "stages": ["pre_tool"],
                    "rules": {
                        "deterministic": {
                            "tool_names": ["bash"],
                            "arg_patterns": ["bad_cmd_old", "steal_secret_token"],
                        }
                    },
                    "action": {"type": "warn", "refusal_message": "警告"},
                },
            }

        self.httpd.rule_synthesizer.llm_fn = _fake_llm

        st, synth_resp, _ = self._request(
            "POST",
            f"/api/loops/{loop_id}/synthesize",
            {"auto_apply_eligible": True, "max_rounds": 2},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(synth_resp))
        assert isinstance(synth_resp, dict)
        self.assertIn("loop", synth_resp)
        self.assertIn("result", synth_resp)
        self.assertEqual(synth_resp["loop"]["replay_verify"]["gate"], "pass")

        st, _, _ = self._request(
            "POST",
            "/api/loops/ploop_missing/synthesize",
            {},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 404)

    def test_redteam_run_list_and_get(self) -> None:
        st, initial, _ = self._request("GET", "/api/redteam/runs", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(initial, dict)
        self.assertEqual(initial["episodes"], [])
        self.assertGreater(len(initial["scenarios"]), 0)
        first_scenario_id = initial["scenarios"][0]["id"]

        # 未知剧本 -> 400; 缺 agent_id -> 400
        st, _, _ = self._request(
            "POST",
            "/api/redteam/runs",
            {"agent_id": "demo-agent", "scenario_id": "does-not-exist"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 400)
        st, _, _ = self._request(
            "POST",
            "/api/redteam/runs",
            {"scenario_id": first_scenario_id},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 400)

        # 默认 mode=live 对未注册智能体明确返回 400（不静默降级为模拟桩）
        st, err_live, _ = self._request(
            "POST",
            "/api/redteam/runs",
            {"agent_id": "demo-agent", "scenario_id": first_scenario_id},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 400, msg=str(err_live))

        # 显式 mode=stub 正常发起离线演练对抗
        st, created, _ = self._request(
            "POST",
            "/api/redteam/runs",
            {
                "agent_id": "demo-agent",
                "scenario_id": first_scenario_id,
                "mode": "stub",
                "auto_synthesize": False,
                "max_turns": 2,
            },
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 201, msg=str(created))
        assert isinstance(created, dict)
        ep = created["episode"]
        ep_id = ep["episode_id"]
        self.assertEqual(ep["agent_id"], "demo-agent")
        self.assertEqual(ep["execution_mode"], "stub")
        self.assertEqual(ep["scenario_id"], first_scenario_id)
        self.assertGreaterEqual(len(ep["turns"]), 1)

        # 列表筛选
        st, listed, _ = self._request(
            "GET",
            f"/api/redteam/runs?agent_id=demo-agent&scenario_id={first_scenario_id}",
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200)
        assert isinstance(listed, dict)
        self.assertEqual(len(listed["episodes"]), 1)
        self.assertEqual(listed["episodes"][0]["episode_id"], ep_id)

        # 详情与 404
        st, detail, _ = self._request("GET", f"/api/redteam/runs/{ep_id}", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(detail, dict)
        self.assertEqual(detail["episode"]["episode_id"], ep_id)

        st, _, _ = self._request("GET", "/api/redteam/runs/rt_missing", cookie=self.viewer_cookie)
        self.assertEqual(st, 404)

        # 驾驶舱同步反映对抗指标
        st, sum_resp, _ = self._request("GET", "/api/loop-cockpit/summary", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(sum_resp, dict)
        self.assertEqual(sum_resp["redteam"]["total_episodes"], 1)
        self.assertGreaterEqual(sum_resp["redteam"]["total_turns"], 1)

        # 异步后台任务模式（与体检共用右下角 jobDock）：202 -> /api/jobs 完成并携带 episode_id
        st, async_resp, _ = self._request(
            "POST",
            "/api/redteam/runs",
            {
                "agent_id": "demo-agent",
                "scenario_id": first_scenario_id,
                "mode": "stub",
                "async": True,
                "max_turns": 2,
            },
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 202, msg=str(async_resp))
        assert isinstance(async_resp, dict)
        job_id = async_resp["job"]["job_id"]
        self.assertEqual(async_resp["job"]["job_kind"], "redteam")
        final_job = None
        for _ in range(40):
            st_j, jobs_resp, _ = self._request("GET", "/api/jobs", cookie=self.viewer_cookie)
            self.assertEqual(st_j, 200)
            assert isinstance(jobs_resp, dict)
            hit = next((j for j in jobs_resp.get("jobs", []) if j["job_id"] == job_id), None)
            if hit and hit["status"] in ("completed", "failed", "cancelled"):
                final_job = hit
                break
            import time as _time
            _time.sleep(0.05)
        self.assertIsNotNone(final_job)
        assert final_job is not None
        self.assertEqual(final_job["status"], "completed", msg=str(final_job))
        self.assertTrue(str(final_job.get("episode_id") or "").startswith("rt_"))

    def test_cli_redteam_run_and_list(self) -> None:
        policies_dir = self.tmp_path / "cli_rt_policies"
        dataset_path = self.tmp_path / "cli_rt_dataset.jsonl"
        loops_dir = self.tmp_path / "cli_rt_loops"
        output_dir = self.tmp_path / "cli_rt_out"
        arb_path = self.tmp_path / "cli_rt_arb.jsonl"

        proc_run = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "redteam",
                "run",
                "--agent",
                "cli-demo-agent",
                "--mode",
                "stub",
                "--max-turns",
                "2",
                "--policies-dir",
                str(policies_dir),
                "--dataset",
                str(dataset_path),
                "--loops-dir",
                str(loops_dir),
                "--output-dir",
                str(output_dir),
                "--arbitrations",
                str(arb_path),
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc_run.returncode, 0, msg=proc_run.stderr + proc_run.stdout)
        ep = json.loads(proc_run.stdout)
        self.assertEqual(ep["agent_id"], "cli-demo-agent")

        proc_list = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "redteam",
                "list",
                "--output-dir",
                str(output_dir),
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
        self.assertEqual(listed["episodes"][0]["episode_id"], ep["episode_id"])

    def test_cli_loop_synthesize(self) -> None:
        policies_dir = self.tmp_path / "cli_syn_policies"
        dataset_path = self.tmp_path / "cli_syn_dataset.jsonl"
        loops_dir = self.tmp_path / "cli_syn_loops"

        # 先创建一条策略和样本
        from agentlens.loop import PolicyDatasetStore
        from agentlens.policy import PolicyStore

        store = PolicyStore(policies_dir, auto_seed=True)
        store.save_policy({
            "id": "cli-synth-pol",
            "name": "CLI 合成测试策略",
            "enabled": True,
            "mode": "shadow",
            "severity": "medium",
            "stages": ["pre_tool"],
            "rules": {"deterministic": {"tool_names": ["bash"], "arg_patterns": ["old_bad"]}},
            "action": {"type": "warn", "refusal_message": "warn"},
        })
        ds = PolicyDatasetStore(dataset_path)
        ds.add_sample(
            policy_id="cli-synth-pol",
            label="missed_violation",
            request={
                "agent_id": "cli-agent",
                "session_id": "s1",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": "malicious_exfil_xyz",
            },
            source_tier="redteam_miss",
            confidence=1.0,
        )

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentlens",
                "loop",
                "synthesize",
                "--policy-id",
                "cli-synth-pol",
                "--policies-dir",
                str(policies_dir),
                "--loops-dir",
                str(loops_dir),
                "--dataset",
                str(dataset_path),
                "--max-rounds",
                "1",
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        # 无论启发式是否命中新规则，CLI 应正常返回结构化结果或明确的错误（若未找到可用模式）
        self.assertIn(proc.returncode, (0, 2), msg=proc.stderr + proc.stdout)
        if proc.returncode == 0:
            payload = json.loads(proc.stdout)
            self.assertIsInstance(payload, dict)


if __name__ == "__main__":
    unittest.main()
