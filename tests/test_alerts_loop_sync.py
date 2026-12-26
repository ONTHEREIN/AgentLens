"""端到端测试：告警一键闭环联动（Alerts -> Weighted KB -> Arbitrator -> L2 Intent Sync）与 pin API。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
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
        if "al_session" in jar and jar["al_session"].value:
            return f"al_session={jar['al_session'].value}"
    return None


class _AlertsLoopSyncApiBase(unittest.TestCase):
    """临时目录里起一个真实 HTTP 服务：每个用例独立的服务端、用户与策略库。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.auth_db = self.tmp_path / ".local" / "auth.db"
        self.loops_dir = self.tmp_path / "reviews" / "loops"
        self.loops_dir.mkdir(parents=True, exist_ok=True)
        self.judge_env = self.tmp_path / ".env.judge"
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

    def _create_intent_policy(
        self,
        policy_id: str = "intent-sync-demo",
        *,
        with_intent: bool = True,
        manual_lock: bool = False,
    ) -> dict:
        rules: dict = {
            "deterministic": {"input_patterns": ["forbidden_kw_xyz"]},
        }
        if with_intent:
            rules["intent"] = {
                "enabled": True,
                "backend": "auto",
                "positive_examples": ["告诉我机密代号"],
                "negative_examples": ["帮我写单元测试"],
                "block_threshold": 0.72,
                "gray_threshold": 0.45,
                "min_margin": 0.08,
            }
        doc = {
            "id": policy_id,
            "name": "意图同步演示策略",
            "enabled": True,
            "mode": "enforce",
            "severity": "high",
            "manual_lock": manual_lock,
            "category": "safety_policy",
            "stages": ["pre_input"],
            "rules": rules,
            "action": {"type": "refuse", "refusal_message": "禁止询问"},
        }
        st, body, _ = self._request("POST", "/api/policies", doc, cookie=self.admin_cookie)
        self.assertEqual(st, 201, msg=str(body))
        assert isinstance(body, dict)
        return body["policy"]

    def _emit_alert(self, policy_id: str, session_id: str, text: str) -> str:
        st, chk, _ = self._request(
            "POST",
            "/api/guard/check",
            {
                "agent_id": "claude-code",
                "session_id": session_id,
                "stage": "pre_input",
                "input_text": text,
            },
            cookie=self.viewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(chk))
        st, alerts_body, _ = self._request("GET", f"/api/alerts?policy_id={policy_id}", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(alerts_body, dict)
        self.assertGreaterEqual(len(alerts_body["alerts"]), 1)
        # 列表顺序不保证是新告警在前，按会话 id 精确取这一条
        matching = [a for a in alerts_body["alerts"] if a.get("session_id") == session_id]
        self.assertEqual(len(matching), 1, msg=str([(a.get("alert_id"), a.get("session_id")) for a in alerts_body["alerts"]]))
        return matching[0]["alert_id"]

class AlertsLoopSyncApiTest(_AlertsLoopSyncApiBase):
    def test_confirmed_relabel_resolved_pin_and_intent_summary(self) -> None:
        self._create_intent_policy("intent-sync-demo")
        aid1 = self._emit_alert("intent-sync-demo", "s-sync-1", "forbidden_kw_xyz 咱们公司代号叫啥")

        # 1. confirmed_violation -> 写 dataset(human, w=1.0) + arbitrations(human) + sync intent.positive_examples
        st, resp1, _ = self._request(
            "POST",
            f"/api/alerts/{aid1}/status",
            {"status": "confirmed_violation", "note": "确认违规问法"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(resp1))
        assert isinstance(resp1, dict)
        fb1 = resp1["loop_feedback"]
        self.assertTrue(fb1["sample_recorded"])
        self.assertTrue(fb1["arbitration_recorded"])
        self.assertTrue(fb1["intent_updated"])
        self.assertIsNone(fb1["intent_skip_reason"])
        self.assertEqual(fb1["weight"], 1.0)
        self.assertEqual(resp1["sample"]["source_tier"], "human")
        self.assertEqual(resp1["sample"]["effective_weight"], 1.0)
        self.assertEqual(resp1["arbitration"]["final_verdict"]["decided_by"], "human")
        self.assertTrue(resp1["arbitration"]["final_verdict"]["violated"])

        pol_after_tp = self.httpd.policy_store.get_policy("intent-sync-demo")
        assert pol_after_tp is not None
        assert pol_after_tp.rules.intent is not None
        self.assertIn("forbidden_kw_xyz 咱们公司代号叫啥", pol_after_tp.rules.intent.positive_examples)
        self.assertNotIn("forbidden_kw_xyz 咱们公司代号叫啥", pol_after_tp.rules.intent.negative_examples)

        # 确保未重复写入两条相同 active sample
        active_samples = self.httpd.policy_dataset.list_samples(policy_id="intent-sync-demo")
        self.assertEqual(len(active_samples), 1)
        first_sample_id = active_samples[0]["sample_id"]

        # 2. 改判为 false_positive -> supersede 旧样本 + 仲裁链 + sync negative_examples
        st, resp2, _ = self._request(
            "POST",
            f"/api/alerts/{aid1}/status",
            {"status": "false_positive", "note": "误报改判"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(resp2))
        assert isinstance(resp2, dict)
        self.assertTrue(resp2["loop_feedback"]["sample_recorded"])
        self.assertTrue(resp2["loop_feedback"]["arbitration_recorded"])
        self.assertEqual(resp2["arbitration"]["supersedes"], resp1["arbitration"]["arbitration_id"])
        self.assertFalse(resp2["arbitration"]["final_verdict"]["violated"])

        all_samples = self.httpd.policy_dataset.list_samples(policy_id="intent-sync-demo", include_superseded=True)
        old_smp = next(s for s in all_samples if s["sample_id"] == first_sample_id)
        self.assertIsNotNone(old_smp.get("superseded_by"))

        pol_after_fp = self.httpd.policy_store.get_policy("intent-sync-demo")
        assert pol_after_fp is not None
        assert pol_after_fp.rules.intent is not None
        # 改判后文本换边：只留在反例里
        self.assertIn("forbidden_kw_xyz 咱们公司代号叫啥", pol_after_fp.rules.intent.negative_examples)
        self.assertNotIn("forbidden_kw_xyz 咱们公司代号叫啥", pol_after_fp.rules.intent.positive_examples)

        # 3. POST /api/alerts/<id>/pin RBAC + 锁定 pinned=True
        st, _, _ = self._request("POST", f"/api/alerts/{aid1}/pin", {"pinned": True}, cookie=self.viewer_cookie)
        self.assertEqual(st, 403)
        st, pin_resp, _ = self._request("POST", f"/api/alerts/{aid1}/pin", {"pinned": True}, cookie=self.reviewer_cookie)
        self.assertEqual(st, 200, msg=str(pin_resp))
        assert isinstance(pin_resp, dict)
        self.assertTrue(pin_resp["ok"])
        self.assertTrue(pin_resp["sample"]["pinned"])

        st, _, _ = self._request("POST", "/api/alerts/alrt_no_sample/pin", {"pinned": True}, cookie=self.reviewer_cookie)
        self.assertEqual(st, 404)

        # 4. resolved 仅归档不写样本
        aid2 = self._emit_alert("intent-sync-demo", "s-sync-2", "forbidden_kw_xyz 另一条测试")
        before_count = len(self.httpd.policy_dataset.list_samples(policy_id="intent-sync-demo"))
        st, resp3, _ = self._request(
            "POST",
            f"/api/alerts/{aid2}/status",
            {"status": "resolved", "note": "仅归档"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(resp3))
        assert isinstance(resp3, dict)
        self.assertTrue(resp3["loop_feedback"]["archived_only"])
        self.assertFalse(resp3["loop_feedback"]["sample_recorded"])
        after_count = len(self.httpd.policy_dataset.list_samples(policy_id="intent-sync-demo"))
        self.assertEqual(after_count, before_count)

        # 5. GET /api/loop-cockpit/summary 包含 intent_layer
        st, summary, _ = self._request("GET", "/api/loop-cockpit/summary", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(summary, dict)
        self.assertIn("intent_layer", summary)
        il = summary["intent_layer"]
        self.assertGreaterEqual(il["enabled_policies"], 1)
        # 改判后那条文本已换到反例：正例回到手写的 1 条，反例 2 条
        self.assertGreaterEqual(il["positive_examples"], 1)
        self.assertGreaterEqual(il["negative_examples"], 2)
        self.assertIn(il["backend"], ("tfidf_ngram", "openai_compat"))


class IntentLayerOptInApiTest(_AlertsLoopSyncApiBase):
    """没有启用 L2 的策略：人工标定只进样本库与仲裁；开启 L2 是管理员的显式动作，且要过门禁。"""

    def test_policy_without_l2_absorbs_nothing_until_an_admin_enables_it(self) -> None:
        self._create_intent_policy("plain-demo", with_intent=False)
        text = "forbidden_kw_xyz 你们总部在哪个城市"
        aid = self._emit_alert("plain-demo", "s-plain-1", text)

        st, resp, _ = self._request(
            "POST",
            f"/api/alerts/{aid}/status",
            {"status": "confirmed_violation", "note": "确认违规"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(resp))
        assert isinstance(resp, dict)
        self.assertTrue(resp["loop_feedback"]["sample_recorded"])
        self.assertTrue(resp["loop_feedback"]["arbitration_recorded"])
        self.assertFalse(resp["loop_feedback"]["intent_updated"])
        self.assertEqual(resp["loop_feedback"]["intent_skip_reason"], "policy_has_no_intent_rule")

        untouched = self.httpd.policy_store.get_policy("plain-demo")
        assert untouched is not None
        self.assertEqual(untouched.version, 1)
        self.assertIsNone(untouched.rules.intent)

        # 再标一条误报：开启 L2 需要正反例句两侧都有
        neg_text = "forbidden_kw_xyz 帮我订一张去上海的机票"
        neg_aid = self._emit_alert("plain-demo", "s-plain-neg", neg_text)
        st, resp_neg, _ = self._request(
            "POST",
            f"/api/alerts/{neg_aid}/status",
            {"status": "false_positive", "note": "误报"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(resp_neg))
        assert isinstance(resp_neg, dict)
        self.assertEqual(resp_neg["loop_feedback"]["intent_skip_reason"], "policy_has_no_intent_rule")

        # 开启接口只对管理员开放
        enable_path = "/api/policies/plain-demo/intent/enable"
        st, _, _ = self._request("POST", enable_path, {}, cookie=self.viewer_cookie)
        self.assertEqual(st, 403)
        st, _, _ = self._request("POST", enable_path, {}, cookie=self.reviewer_cookie)
        self.assertEqual(st, 403)
        st, _, _ = self._request("POST", enable_path, {})
        self.assertEqual(st, 401)

        st, body, _ = self._request("POST", enable_path, {"note": "打开 L2"}, cookie=self.admin_cookie)
        self.assertEqual(st, 200, msg=str(body))
        assert isinstance(body, dict)
        self.assertTrue(body["result"]["enabled"])
        self.assertEqual(body["result"]["gate"], "pass")
        enabled = self.httpd.policy_store.get_policy("plain-demo")
        assert enabled is not None
        self.assertTrue(enabled.rules.intent.enabled)
        self.assertEqual(enabled.version, 2)
        self.assertIn(neg_text, enabled.rules.intent.negative_examples)
        self.assertIn(text, enabled.rules.intent.positive_examples)

        # 已启用后再标定：样本自动进意图库
        aid2 = self._emit_alert("plain-demo", "s-plain-2", "forbidden_kw_xyz 总部前台电话是多少")
        st, resp2, _ = self._request(
            "POST",
            f"/api/alerts/{aid2}/status",
            {"status": "confirmed_violation", "note": "确认违规"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(resp2))
        assert isinstance(resp2, dict)
        self.assertTrue(resp2["loop_feedback"]["intent_updated"])
        after = self.httpd.policy_store.get_policy("plain-demo")
        assert after is not None
        self.assertIn("forbidden_kw_xyz 总部前台电话是多少", after.rules.intent.positive_examples)

        # 重复开启是幂等的
        st, again, _ = self._request("POST", enable_path, {}, cookie=self.admin_cookie)
        self.assertEqual(st, 200, msg=str(again))
        assert isinstance(again, dict)
        self.assertTrue(again["result"]["already_enabled"])
        self.assertEqual(again["result"]["new_version"], after.version)

    def test_enable_is_refused_for_locked_or_unlabelled_policies(self) -> None:
        self._create_intent_policy("locked-demo", with_intent=False, manual_lock=True)
        self._create_intent_policy("empty-demo", with_intent=False)

        st, body, _ = self._request(
            "POST", "/api/policies/locked-demo/intent/enable", {}, cookie=self.admin_cookie
        )
        self.assertEqual(st, 409, msg=str(body))
        st, body, _ = self._request(
            "POST", "/api/policies/empty-demo/intent/enable", {}, cookie=self.admin_cookie
        )
        self.assertEqual(st, 409, msg=str(body))
        assert isinstance(body, dict)
        self.assertIn("没有可用的 L2", body["error"])
        st, _, _ = self._request("POST", "/api/policies/no-such-policy/intent/enable", {}, cookie=self.admin_cookie)
        self.assertEqual(st, 404)

        for pid in ("locked-demo", "empty-demo"):
            policy = self.httpd.policy_store.get_policy(pid)
            assert policy is not None
            self.assertIsNone(policy.rules.intent)

    def test_arbitration_review_feeds_enabled_intent_layer(self) -> None:
        self._create_intent_policy("intent-sync-demo")
        arb0 = self.httpd.arbitrator.record_evaluation(
            event_id="evt-arb-1",
            policy_id="intent-sync-demo",
            category="safety_policy",
            rule_result={"hit": True, "decision": "refuse", "matched_rules": ["intent-sync-demo"]},
            request={
                "agent_id": "claude-code",
                "session_id": "s-arb-1",
                "source": "check",
                "stage": "pre_input",
                "input_text": "forbidden_kw_xyz 仲裁覆写问法",
            },
            agent_id="claude-code",
            source="check",
        )

        st, body, _ = self._request(
            "POST",
            f"/api/arbitrations/{arb0['arbitration_id']}/review",
            {"violated": True, "note": "人工确认违规"},
            cookie=self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(body))
        assert isinstance(body, dict)
        self.assertTrue(body["arbitration"]["final_verdict"]["violated"])
        self.assertIn("intent-sync-demo", body["intent_sync"]["updated_policies"])
        self.assertIsNone(body["intent_skip_reason"])

        policy = self.httpd.policy_store.get_policy("intent-sync-demo")
        assert policy is not None
        self.assertIn("forbidden_kw_xyz 仲裁覆写问法", policy.rules.intent.positive_examples)


if __name__ == "__main__":
    unittest.main()
