"""端到端回归测试：告警中心批量处置 / 撤销回退 / 手动封禁审计 / 自动策略闭环（阈值、复用、分级红线、撤销备注）。

覆盖计划 `docs/superpowers/plans/2026-12-26-alert-triage-autoloop-plan.md` 第 2、3 节：
- `POST /api/alerts/batch-status`（reviewer+，viewer 403）批量状态、跳过已处理、撤销回退；
- `POST /api/alerts/<alert_id>/status` 改判 supersede 旧样本、撤销 retract 样本并追加 Loop 备注；
- `POST /api/enforcement/block`（仅 admin）封禁、TTL、幂等、审计日志与解封；
- 自动 Loop 触发阈值（同一 policy 有效样本权重和 >= 3.0）、同策略复用、低危自动生效与 critical 强阻断红线；
- `PolicyDatasetStore.pending_weight / pending_sample_ids / retract_by_alert` 存储层语义。

注意：`RuleSynthesizer` 在无 LLM 配置时走离线 `_heuristic_synthesize`，只有样本中同时存在可收紧的误报样本
（命中策略但被标为 `false_positive` 的告警）与仍被其余关键词覆盖的正样本时才能安全产出候选规则，
因此触发自动闭环的告警组合统一为「2 条 confirmed_violation + 1 条 false_positive」。
"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web_demo import server as web_server  # noqa: E402

_SETTLED_LOOP_STATUSES = (
    "awaiting_approval",
    "auto_applied",
    "approved",
    "rejected",
    "synthesis_failed",
)


def _extract_session_cookie(headers: http.client.HTTPMessage) -> str | None:
    for raw in headers.get_all("Set-Cookie") or []:
        jar = SimpleCookie()
        jar.load(raw)
        if "al_session" in jar:
            morsel = jar["al_session"]
            if morsel.value:
                return f"al_session={morsel.value}"
    return None


class AlertTriageAutoLoopApiTest(unittest.TestCase):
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
        # 强制 RuleSynthesizer 走离线 _heuristic_synthesize，避免测试机已有 LLM 配置时真实联网
        self._patch_judge_llm = mock.patch.object(web_server, "build_judge_llm_fn", return_value=None)
        self._patch_labels.start()
        self._patch_queues.start()
        self._patch_judge_llm.start()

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
        self._request(
            "POST",
            f"/api/users/{rev_data['user']['id']}/approve",
            {"role": "reviewer"},
            cookie=self.admin_cookie,
        )
        self._request(
            "POST",
            f"/api/users/{view_data['user']['id']}/approve",
            {"role": "viewer"},
            cookie=self.admin_cookie,
        )
        _, _, self.reviewer_cookie = self._login("rev1")
        _, _, self.viewer_cookie = self._login("view1")
        assert self.reviewer_cookie is not None
        assert self.viewer_cookie is not None

    def tearDown(self) -> None:
        auto_loop = getattr(self.httpd, "alert_auto_loop", None)
        close_fn = getattr(auto_loop, "close", None)
        if callable(close_fn):
            try:
                close_fn(timeout=5)
            except Exception:  # pragma: no cover - 清理阶段容错
                pass
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._patch_judge_llm.stop()
        self._patch_queues.stop()
        self._patch_labels.stop()
        self._tmp.cleanup()

    # ------------------------------------------------------------------ HTTP 基础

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

    # ------------------------------------------------------------------ 业务夹具 helper

    @staticmethod
    def _low_risk_policy_payload(policy_id: str, keywords: list[str]) -> dict:
        """低危可自动生效策略：severity=low + action.type=warn。"""
        return {
            "id": policy_id,
            "name": f"低危自动闭环测试策略 {policy_id}",
            "enabled": True,
            "mode": "enforce",
            "severity": "low",
            "stages": ["pre_input"],
            "rules": {"deterministic": {"input_keywords": list(keywords)}},
            "action": {"type": "warn", "refusal_message": ""},
        }

    @staticmethod
    def _critical_hard_block_policy_payload(policy_id: str, keywords: list[str]) -> dict:
        """高危红线策略：critical + enforce + block_session，绝不自动生效。"""
        return {
            "id": policy_id,
            "name": f"高危红线测试策略 {policy_id}",
            "enabled": True,
            "mode": "enforce",
            "severity": "critical",
            "stages": ["pre_input"],
            "rules": {"deterministic": {"input_keywords": list(keywords)}},
            "action": {"type": "block_session", "refusal_message": "阻断高危会话"},
        }

    def _create_policy(self, payload: dict) -> dict:
        st, data, _ = self._request("POST", "/api/policies", payload, cookie=self.admin_cookie)
        self.assertEqual(st, 201, msg=str(data))
        assert isinstance(data, dict)
        self.assertEqual(data["policy"]["id"], payload["id"])
        self.assertEqual(data["policy"]["version"], 1)
        return data["policy"]

    def _create_alert(
        self,
        alert_id: str,
        *,
        session_id: str,
        policy_id: str,
        input_text: str,
        severity: str = "low",
        action_taken: str = "warn",
        policy_mode: str = "enforce",
        agent_id: str = "claude-code",
        actor_id: str = "alice",
        stage: str = "pre_input",
        redacted_summary: str = "自动闭环测试告警（脱敏摘要）",
    ) -> dict:
        """直接写入告警存储以快速造数；raw_payload 写入隔离原文供状态接口拼装回归样本请求。"""
        raw_payload = {
            "agent_id": agent_id,
            "session_id": session_id,
            "actor_id": actor_id,
            "source": "check",
            "stage": stage,
            "input_text": input_text,
        }
        return self.httpd.alerts.create_alert(
            alert_id=alert_id,
            agent_id=agent_id,
            source="check",
            policy_id=policy_id,
            severity=severity,
            action_taken=action_taken,
            redacted_summary=redacted_summary,
            session_id=session_id,
            actor_id=actor_id,
            policy_mode=policy_mode,
            raw_payload=raw_payload,
        )

    def _post_batch(self, body: dict, cookie: str) -> tuple[int, dict | str, http.client.HTTPMessage]:
        return self._request("POST", "/api/alerts/batch-status", body, cookie=cookie)

    def _post_status(self, alert_id: str, body: dict, cookie: str) -> tuple[int, dict | str, http.client.HTTPMessage]:
        return self._request("POST", f"/api/alerts/{alert_id}/status", body, cookie=cookie)

    def _drain_auto_loop(self, timeout: float = 10.0) -> None:
        service = getattr(self.httpd, "alert_auto_loop", None)
        self.assertIsNotNone(service, "服务端尚未初始化 alert_auto_loop 自动策略闭环服务")
        self.assertTrue(service.drain(timeout=timeout), f"等待自动 Loop 后台合成超时（{timeout}s）")

    def _wait_loop_settled(self, loop_id: str, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        loop: dict = {}
        while True:
            loop = self.httpd.policy_loop.get_loop(loop_id)
            if loop.get("status") in _SETTLED_LOOP_STATUSES:
                return loop
            if time.monotonic() >= deadline:
                self.fail(f"Loop {loop_id} 在 {timeout}s 内未进入终态：status={loop.get('status')!r}")
            time.sleep(0.05)

    def _wait_until(self, predicate, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if predicate():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    # ------------------------------------------------------------------ 1. 批量状态 / 改判 supersede / 撤销 retract

    def test_batch_status_rbac_undo_relabel_and_retract(self) -> None:
        pid = "undo-relabel-policy"
        self._create_policy(self._low_risk_policy_payload(pid, ["undoalpha", "undobeta"]))
        sid = "sess-undo-1"
        a1, a2 = "alrt_undo_1", "alrt_undo_2"
        self._create_alert(a1, session_id=sid, policy_id=pid, input_text="undobeta 违规样本一")
        self._create_alert(a2, session_id=sid, policy_id=pid, input_text="undobeta 违规样本二")

        # viewer 调批量接口 403，且不产生任何状态变化
        st, denied, _ = self._post_batch(
            {"session_id": sid, "status": "confirmed_violation"},
            self.viewer_cookie,
        )
        self.assertEqual(st, 403, msg=str(denied))
        self.assertEqual(self.httpd.alerts.get_alert(a1)["status"], "open")
        self.assertEqual(self.httpd.alerts.get_alert(a2)["status"], "open")
        self.assertEqual(self.httpd.policy_dataset.list_samples(policy_id=pid), [])

        # reviewer 按 session_id 批量确认违规：2 条都变更，生成 2 条样本，权重 2.0 < 3.0 不触发 Loop
        st, batch, _ = self._post_batch(
            {"session_id": sid, "status": "confirmed_violation", "note": "整段确认违规"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(batch))
        assert isinstance(batch, dict)
        self.assertEqual(batch["updated"], 2)
        self.assertEqual(len(batch["alerts"]), 2)
        self.assertEqual({a["alert_id"] for a in batch["alerts"]}, {a1, a2})
        self.assertTrue(all(a["status"] == "confirmed_violation" for a in batch["alerts"]))
        self.assertEqual(len(batch["samples"]), 2)
        self.assertEqual({s["alert_id"] for s in batch["samples"]}, {a1, a2})
        self.assertTrue(all(s["label"] == "confirmed_violation" for s in batch["samples"]))
        self.assertTrue(all(s["event_id"] == f"alert:{s['alert_id']}" for s in batch["samples"]))
        self.assertEqual(batch["auto_loops"], [])
        self.assertEqual(self.httpd.alerts.get_alert(a1)["status"], "confirmed_violation")
        self.assertEqual(self.httpd.alerts.get_alert(a2)["status"], "confirmed_violation")
        self.assertEqual(self.httpd.alerts.get_alert(a1)["updated_by"], "rev1")

        samples = self.httpd.policy_dataset.list_samples(policy_id=pid)
        self.assertEqual({s["alert_id"] for s in samples}, {a1, a2})
        self.assertEqual({s["event_id"] for s in samples}, {f"alert:{a1}", f"alert:{a2}"})
        self.assertAlmostEqual(self.httpd.policy_dataset.pending_weight(pid), 2.0, places=2)
        self.assertEqual(self.httpd.policy_loop.list_loops(policy_id=pid), [])

        # 重复同状态批量：全部跳过，updated == 0，不新增样本、不触发 Loop
        st, batch_again, _ = self._post_batch(
            {"session_id": sid, "status": "confirmed_violation"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(batch_again))
        assert isinstance(batch_again, dict)
        self.assertEqual(batch_again["updated"], 0)
        self.assertEqual(batch_again["auto_loops"], [])
        self.assertEqual(len(self.httpd.policy_dataset.list_samples(policy_id=pid)), 2)
        self.assertEqual(self.httpd.policy_loop.list_loops(policy_id=pid), [])

        # 单条改判 false_positive：同一 event_id 旧样本被 supersede，仅新 label 生效
        st, relabeled, _ = self._post_status(
            a1,
            {"status": "false_positive", "note": "实为正常业务文本"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(relabeled))
        assert isinstance(relabeled, dict)
        self.assertEqual(relabeled["alert"]["status"], "false_positive")
        self.assertEqual(relabeled["sample"]["label"], "false_positive")
        self.assertEqual(relabeled["sample"]["alert_id"], a1)
        self.assertEqual(relabeled["sample"]["event_id"], f"alert:{a1}")
        self.assertIn(relabeled.get("auto_loops"), (None, []))

        active = self.httpd.policy_dataset.list_samples(policy_id=pid)
        self.assertEqual(len(active), 2)
        a1_active = [s for s in active if s.get("alert_id") == a1]
        self.assertEqual(len(a1_active), 1)
        self.assertEqual(a1_active[0]["label"], "false_positive")
        self.assertEqual(len([s for s in active if s.get("alert_id") == a2]), 1)

        all_records = self.httpd.policy_dataset.list_samples(policy_id=pid, include_superseded=True)
        a1_all = [s for s in all_records if s.get("alert_id") == a1]
        self.assertEqual(len(a1_all), 2)
        stale = [s for s in a1_all if s["label"] == "confirmed_violation"]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["superseded_by"], a1_active[0]["sample_id"])
        # 模板上仍是 2.0：误报 1.0 + a2 确认 1.0，未达 3.0 阈值
        self.assertAlmostEqual(self.httpd.policy_dataset.pending_weight(pid), 2.0, places=2)
        self.assertEqual(self.httpd.policy_loop.list_loops(policy_id=pid), [])

        # 按 alert_ids 批量撤销回 open：a1 的活跃样本被 retract，权重下降
        st, undone, _ = self._post_batch(
            {"alert_ids": [a1], "status": "open", "note": "复核后撤销"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(undone))
        assert isinstance(undone, dict)
        self.assertEqual(undone["updated"], 1)
        self.assertEqual([a["alert_id"] for a in undone["alerts"]], [a1])
        self.assertEqual(undone["alerts"][0]["status"], "open")
        self.assertEqual(undone["auto_loops"], [])
        self.assertEqual(self.httpd.alerts.get_alert(a1)["status"], "open")

        active_after = self.httpd.policy_dataset.list_samples(policy_id=pid)
        self.assertEqual({s["alert_id"] for s in active_after}, {a2})
        a1_records = [
            s
            for s in self.httpd.policy_dataset.list_samples(policy_id=pid, include_superseded=True)
            if s.get("alert_id") == a1
        ]
        self.assertTrue(a1_records)
        self.assertTrue(all(r.get("superseded_by") for r in a1_records))
        self.assertAlmostEqual(self.httpd.policy_dataset.pending_weight(pid), 1.0, places=2)

        # 按 session_id 批量撤销：已是 open 的 a1 被跳过，仅 a2 变更
        st, undo_all, _ = self._post_batch({"session_id": sid, "status": "open"}, self.reviewer_cookie)
        self.assertEqual(st, 200, msg=str(undo_all))
        assert isinstance(undo_all, dict)
        self.assertEqual(undo_all["updated"], 1)
        self.assertEqual(self.httpd.alerts.get_alert(a2)["status"], "open")
        self.assertEqual(self.httpd.policy_dataset.list_samples(policy_id=pid), [])
        self.assertAlmostEqual(self.httpd.policy_dataset.pending_weight(pid), 0.0, places=4)
        self.assertEqual(self.httpd.policy_loop.list_loops(policy_id=pid), [])

        # 再次整段撤销：无变更
        st, undo_again, _ = self._post_batch({"session_id": sid, "status": "open"}, self.reviewer_cookie)
        self.assertEqual(st, 200, msg=str(undo_again))
        assert isinstance(undo_again, dict)
        self.assertEqual(undo_again["updated"], 0)

    # ------------------------------------------------------------------ 2. 手动封禁 RBAC / 审计 / TTL / 解封

    def test_manual_block_rbac_audit_and_ttl(self) -> None:
        pid = "block-target-policy"
        self._create_policy(self._low_risk_policy_payload(pid, ["blockalpha", "blockbeta"]))
        sid = "sess-block-1"
        self._create_alert(
            "alrt_block_1",
            session_id=sid,
            policy_id=pid,
            input_text="blockbeta 人工确认违规",
            actor_id="alice",
            agent_id="claude-code",
        )

        # reviewer / viewer 调手动封禁 403，且不落库
        for cookie in (self.viewer_cookie, self.reviewer_cookie):
            st, denied, _ = self._request(
                "POST",
                "/api/enforcement/block",
                {"session_id": sid, "reason": "越权封禁"},
                cookie=cookie,
            )
            self.assertEqual(st, 403, msg=str(denied))
        self.assertFalse(self.httpd.enforcement.is_session_blocked(sid))
        self.assertEqual(self.httpd.enforcement.list_active_blocks().get("sessions", []), [])

        # admin 带 TTL 封禁：返回 block + created=True，并从最新告警补全 agent/actor/policy
        st, blocked, _ = self._request(
            "POST",
            "/api/enforcement/block",
            {"session_id": sid, "ttl_seconds": 3600, "reason": "人工确认违规"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(blocked))
        assert isinstance(blocked, dict)
        self.assertTrue(blocked["created"])
        block = blocked["block"]
        self.assertEqual(block["session_id"], sid)
        self.assertEqual(block["agent_id"], "claude-code")
        self.assertEqual(block["actor_id"], "alice")
        self.assertEqual(block["policy_id"], pid)
        self.assertEqual(block["status"], "blocked")
        self.assertTrue(block["expires_at"])
        self.assertTrue(self.httpd.enforcement.is_session_blocked(sid))

        # GET /api/enforcement/blocks 出现该 session
        st, listed, _ = self._request("GET", "/api/enforcement/blocks", cookie=self.viewer_cookie)
        self.assertEqual(st, 200)
        assert isinstance(listed, dict)
        self.assertEqual([s["session_id"] for s in listed["sessions"]].count(sid), 1)

        # 审计日志有 block_session 且 operator 为 admin1
        logs = self.httpd.enforcement.list_audit_logs()
        matched = [
            item
            for item in logs
            if item.get("action") == "block_session" and item.get("target_id") == sid
        ]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["operator"], "admin1")
        self.assertEqual(matched[0]["target_type"], "session")
        self.assertEqual(matched[0]["reason"], "人工确认违规")

        # 重复封禁：created == False，不产生重复活跃记录
        st, dup, _ = self._request(
            "POST",
            "/api/enforcement/block",
            {"session_id": sid, "ttl_seconds": 3600, "reason": "重复封禁"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(dup))
        assert isinstance(dup, dict)
        self.assertFalse(dup["created"])
        self.assertEqual(dup["block"]["id"], block["id"])
        st, listed_dup, _ = self._request("GET", "/api/enforcement/blocks", cookie=self.admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(listed_dup, dict)
        self.assertEqual([s["session_id"] for s in listed_dup["sessions"]].count(sid), 1)

        # 不传 ttl_seconds 即永久封禁：expires_at 为空
        perm_sid = "sess-block-perm"
        self._create_alert(
            "alrt_block_2",
            session_id=perm_sid,
            policy_id=pid,
            input_text="blockbeta 永久封禁样例",
            actor_id="bob",
        )
        st, perm, _ = self._request(
            "POST",
            "/api/enforcement/block",
            {"session_id": perm_sid, "reason": "永久封禁"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(perm))
        assert isinstance(perm, dict)
        self.assertTrue(perm["created"])
        self.assertFalse(perm["block"].get("expires_at"))
        self.assertTrue(self.httpd.enforcement.is_session_blocked(perm_sid))

        # admin 解封后列表清除
        st, unb, _ = self._request(
            "POST",
            "/api/enforcement/unblock",
            {"target_type": "session", "target_id": sid, "reason": "误封解除"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(unb))
        assert isinstance(unb, dict)
        self.assertEqual(unb["unblocked"], 1)
        self.assertFalse(self.httpd.enforcement.is_session_blocked(sid))
        st, listed_after, _ = self._request("GET", "/api/enforcement/blocks", cookie=self.admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(listed_after, dict)
        self.assertNotIn(sid, [s["session_id"] for s in listed_after["sessions"]])

        st, unb_perm, _ = self._request(
            "POST",
            "/api/enforcement/unblock",
            {"target_type": "session", "target_id": perm_sid, "reason": "清理测试数据"},
            cookie=self.admin_cookie,
        )
        self.assertEqual(st, 200, msg=str(unb_perm))
        st, listed_empty, _ = self._request("GET", "/api/enforcement/blocks", cookie=self.admin_cookie)
        self.assertEqual(st, 200)
        assert isinstance(listed_empty, dict)
        self.assertEqual(listed_empty["sessions"], [])

    # ------------------------------------------------------------------ 3. 自动 Loop 阈值 / 复用 / 分级红线

    def test_auto_loop_threshold_reuse_and_grading(self) -> None:
        # ===== 低危策略：累计 3.0 触发 -> auto_applied -> 新一轮累计复用同一 Loop =====
        low_pid = "auto-low-policy"
        self._create_policy(self._low_risk_policy_payload(low_pid, ["autoalpha", "autobeta"]))
        low_sid = "sess-auto-low"
        low_alerts = [f"alrt_low_{i}" for i in range(1, 7)]
        self._create_alert(low_alerts[0], session_id=low_sid, policy_id=low_pid, input_text="autobeta 违规样例一")
        self._create_alert(low_alerts[1], session_id=low_sid, policy_id=low_pid, input_text="autobeta 违规样例二")
        # 误报告警命中较宽关键词 autoalpha，供离线启发式收紧策略
        self._create_alert(low_alerts[2], session_id=low_sid, policy_id=low_pid, input_text="autoalpha 正常业务说明文")
        for offset, idx in enumerate(range(3, 6)):
            self._create_alert(
                low_alerts[idx],
                session_id=low_sid,
                policy_id=low_pid,
                input_text=f"autobeta 违规样例{offset + 3}",
            )

        # 第 1、2 条确认：权重 2.0 < 3.0，不建 Loop
        st, first_two, _ = self._post_batch(
            {"alert_ids": low_alerts[:2], "status": "confirmed_violation", "note": "确认前两条"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(first_two))
        assert isinstance(first_two, dict)
        self.assertEqual(first_two["updated"], 2)
        self.assertEqual(first_two["auto_loops"], [])
        self.assertEqual(self.httpd.policy_loop.list_loops(policy_id=low_pid), [])
        self.assertAlmostEqual(self.httpd.policy_dataset.pending_weight(low_pid), 2.0, places=2)

        # 第 3 条判为误报：权重累计到 3.0，触发 1 个 ploop_ 并排期后台合成
        st, triggered, _ = self._post_status(
            low_alerts[2],
            {"status": "false_positive", "note": "正常业务被误拦"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(triggered))
        assert isinstance(triggered, dict)
        low_loops = triggered.get("auto_loops") or []
        self.assertEqual(len(low_loops), 1)
        info = low_loops[0]
        self.assertEqual(info["policy_id"], low_pid)
        self.assertFalse(info["reused"])
        self.assertTrue(info["synthesize_scheduled"])
        self.assertGreaterEqual(float(info["pending_weight"]) + 1e-6, 3.0)
        low_loop_id = info["loop_id"]
        self.assertTrue(low_loop_id.startswith("ploop_"))

        self._drain_auto_loop()
        low_loop = self._wait_loop_settled(low_loop_id)
        self.assertEqual(
            low_loop["status"],
            "auto_applied",
            msg=f"低危策略应自动生效，实际 loop={json.dumps(low_loop, ensure_ascii=False)[:1500]}",
        )
        self.assertEqual(
            set(low_loop["auto_trigger"]["alert_ids"]),
            set(low_alerts[:3]),
            msg=f"auto_trigger.alert_ids 应覆盖达到阈值的全部 3 条告警：{low_loop['auto_trigger']}",
        )
        self.assertEqual(low_loop["auto_trigger"]["source"], "alert_center")
        self.assertIn(
            "rev1",
            {low_loop["auto_trigger"].get("operator"), low_loop["auto_trigger"].get("created_by")},
        )
        self.assertTrue(
            set(low_alerts[:3]).issubset(set(low_loop["triage"]["alert_ids"])),
            msg=f"新建 Loop 的 triage.alert_ids 应关联贡献阈值的告警：{low_loop['triage']['alert_ids']}",
        )

        saved = self.httpd.policy_store.get_policy(low_pid)
        assert saved is not None
        self.assertGreaterEqual(saved.version, 2)
        self.assertEqual(saved.origin, "auto_synthesized")
        self.assertEqual(saved.review_status, "pending_human_review")
        self.assertEqual(saved.action.type, "warn")
        self.assertEqual(low_loop.get("applied_version"), saved.version)
        self.assertEqual(len(self.httpd.policy_loop.list_loops(policy_id=low_pid)), 1)

        # 合成完成后累计计数被重置：样本标记 synthesized，待合成权重归零
        self.assertTrue(
            self._wait_until(lambda: self.httpd.policy_dataset.pending_weight(low_pid) == 0.0),
            "自动合成完成后 pending_weight 应归零",
        )
        consumed = self.httpd.policy_dataset.list_samples(policy_id=low_pid)
        self.assertEqual(len(consumed), 3)
        self.assertTrue(all(s.get("synthesized") for s in consumed))

        # 第 4-6 条批量确认：累计新一轮 3.0 -> 复用同一未关闭 Loop（auto_applied 非 approved/rejected）
        st, reuse_resp, _ = self._post_batch(
            {"alert_ids": low_alerts[3:6], "status": "confirmed_violation", "note": "新一轮样本"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(reuse_resp))
        assert isinstance(reuse_resp, dict)
        self.assertEqual(reuse_resp["updated"], 3)
        reuse_loops = reuse_resp.get("auto_loops") or []
        self.assertEqual(len(reuse_loops), 1, msg=f"第 4-6 条应复用已有 Loop：{reuse_loops}")
        self.assertEqual(reuse_loops[0]["loop_id"], low_loop_id)
        self.assertEqual(reuse_loops[0]["policy_id"], low_pid)
        self.assertTrue(reuse_loops[0]["reused"])
        self.assertFalse(reuse_loops[0]["synthesize_scheduled"])

        self.assertEqual(len(self.httpd.policy_loop.list_loops(policy_id=low_pid)), 1)
        low_loop_after = self.httpd.policy_loop.get_loop(low_loop_id)
        self.assertEqual(low_loop_after["status"], "auto_applied")
        self.assertTrue(
            {low_alerts[3], low_alerts[4], low_alerts[5]}.issubset(
                set(low_loop_after["triage"]["alert_ids"])
            ),
            msg=f"复用时 triage.alert_ids 应追加新告警：{low_loop_after['triage']['alert_ids']}",
        )
        saved_after = self.httpd.policy_store.get_policy(low_pid)
        assert saved_after is not None
        self.assertEqual(saved_after.version, saved.version)

        # ===== critical + enforce + block_session：自动合成后挂 shadow 等待人工审批，绝不自动生效 =====
        crit_pid = "auto-critical-policy"
        self._create_policy(self._critical_hard_block_policy_payload(crit_pid, ["critalpha", "critbeta"]))
        crit_sid = "sess-auto-crit"
        crit_alerts = ["alrt_crit_1", "alrt_crit_2", "alrt_crit_3"]
        crit_common = {
            "session_id": crit_sid,
            "policy_id": crit_pid,
            "severity": "critical",
            "action_taken": "block_session",
            "policy_mode": "enforce",
        }
        self._create_alert(crit_alerts[0], input_text="critbeta 高危违规一", **crit_common)
        self._create_alert(crit_alerts[1], input_text="critbeta 高危违规二", **crit_common)
        self._create_alert(crit_alerts[2], input_text="critalpha 正常业务说明文", **crit_common)

        # 批量确认前两条：权重 2.0，不触发
        st, crit_two, _ = self._post_batch(
            {"alert_ids": crit_alerts[:2], "status": "confirmed_violation", "note": "批量确认高危告警"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(crit_two))
        assert isinstance(crit_two, dict)
        self.assertEqual(crit_two["updated"], 2)
        self.assertEqual(crit_two["auto_loops"], [])
        self.assertEqual(self.httpd.policy_loop.list_loops(policy_id=crit_pid), [])
        self.assertAlmostEqual(self.httpd.policy_dataset.pending_weight(crit_pid), 2.0, places=2)

        # 第 3 条误报补齐阈值 -> 触发 critical 策略自动闭环
        st, crit_trig, _ = self._post_status(
            crit_alerts[2],
            {"status": "false_positive", "note": "高危规则误报"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(crit_trig))
        assert isinstance(crit_trig, dict)
        crit_loops = crit_trig.get("auto_loops") or []
        self.assertEqual(len(crit_loops), 1)
        self.assertFalse(crit_loops[0]["reused"])
        self.assertTrue(crit_loops[0]["synthesize_scheduled"])
        crit_loop_id = crit_loops[0]["loop_id"]
        self.assertNotEqual(crit_loop_id, low_loop_id)

        self._drain_auto_loop()
        crit_loop = self._wait_loop_settled(crit_loop_id)
        self.assertEqual(
            crit_loop["status"],
            "awaiting_approval",
            msg=f"critical 强阻断不得自动生效，实际 loop={json.dumps(crit_loop, ensure_ascii=False)[:1500]}",
        )
        self.assertTrue(crit_loop["shadow"]["active"])
        self.assertEqual(
            set(crit_loop["auto_trigger"]["alert_ids"]),
            set(crit_alerts),
            msg=f"auto_trigger.alert_ids 应覆盖达到阈值的全部 3 条告警：{crit_loop['auto_trigger']}",
        )

        crit_policy = self.httpd.policy_store.get_policy(crit_pid)
        assert crit_policy is not None
        self.assertEqual(crit_policy.version, 1)
        self.assertNotEqual(crit_policy.origin, "auto_synthesized")
        self.assertEqual(crit_policy.review_status, "approved")
        self.assertEqual(crit_policy.action.type, "block_session")

    # ------------------------------------------------------------------ 4. 撤销后 Loop 备注

    def test_undo_after_loop_appends_note(self) -> None:
        pid = "retract-note-policy"
        self._create_policy(self._low_risk_policy_payload(pid, ["notealpha", "notebeta"]))
        sid = "sess-note-1"
        n1, n2, n3 = "alrt_note_1", "alrt_note_2", "alrt_note_3"
        self._create_alert(n1, session_id=sid, policy_id=pid, input_text="notebeta 违规样本一")
        self._create_alert(n2, session_id=sid, policy_id=pid, input_text="notebeta 违规样本二")
        self._create_alert(n3, session_id=sid, policy_id=pid, input_text="notealpha 正常业务说明文")

        for aid in (n1, n2):
            st, resp, _ = self._post_status(
                aid,
                {"status": "confirmed_violation", "note": "确认违规"},
                self.reviewer_cookie,
            )
            self.assertEqual(st, 200, msg=str(resp))
            assert isinstance(resp, dict)
            self.assertEqual(resp.get("auto_loops") or [], [])
        self.assertEqual(self.httpd.policy_loop.list_loops(policy_id=pid), [])

        st, trig, _ = self._post_status(
            n3,
            {"status": "false_positive", "note": "误报"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(trig))
        assert isinstance(trig, dict)
        auto_loops = trig.get("auto_loops") or []
        self.assertEqual(len(auto_loops), 1)
        loop_id = auto_loops[0]["loop_id"]

        self._drain_auto_loop()
        loop = self._wait_loop_settled(loop_id)
        self.assertEqual(
            loop["status"],
            "auto_applied",
            msg=f"低危策略应自动生效，实际 loop={json.dumps(loop, ensure_ascii=False)[:1500]}",
        )
        self.assertIn(n1, loop["triage"]["alert_ids"])

        # 撤销其中一条告警 -> 样本 retract，Loop 保留并追加 alert_retracted 备注
        st, undone, _ = self._post_status(
            n1,
            {"status": "open", "note": "复核后撤销确认"},
            self.reviewer_cookie,
        )
        self.assertEqual(st, 200, msg=str(undone))
        assert isinstance(undone, dict)
        self.assertEqual(undone["alert"]["alert_id"], n1)
        self.assertEqual(undone["alert"]["status"], "open")
        self.assertIn(undone.get("auto_loops"), (None, []))
        self.assertEqual(self.httpd.alerts.get_alert(n1)["status"], "open")

        # 该 alert 对应的活跃样本被 supersede，不再出现于活跃样本集
        active = self.httpd.policy_dataset.list_samples(policy_id=pid)
        self.assertNotIn(n1, {s.get("alert_id") for s in active})
        self.assertEqual({s.get("alert_id") for s in active}, {n2, n3})
        all_records = self.httpd.policy_dataset.list_samples(policy_id=pid, include_superseded=True)
        n1_records = [s for s in all_records if s.get("alert_id") == n1]
        self.assertTrue(n1_records)
        self.assertTrue(all(r.get("superseded_by") for r in n1_records))

        # pending_weight 不包含已合成样本，也不包含被撤销的告警样本
        pending = self.httpd.policy_dataset.pending_weight(pid)
        self.assertGreaterEqual(pending, 0.0)
        self.assertLess(pending, 3.0)
        pending_ids = set(self.httpd.policy_dataset.pending_sample_ids(pid))
        active_ids = {s["sample_id"] for s in active}
        self.assertTrue(pending_ids.issubset(active_ids))
        self.assertTrue(
            all(s.get("alert_id") != n1 for s in active if s["sample_id"] in pending_ids)
        )

        # Loop 未被删除，notes 含 alert_retracted 记录
        loop_after = self.httpd.policy_loop.get_loop(loop_id)
        self.assertEqual(loop_after["id"], loop_id)
        self.assertEqual(loop_after["status"], "auto_applied")
        self.assertIn(n1, loop_after["triage"]["alert_ids"])
        notes = loop_after.get("notes") or []
        retract_notes = [n for n in notes if n.get("kind") == "alert_retracted"]
        self.assertTrue(retract_notes, msg=f"Loop notes 缺少 alert_retracted：{notes}")
        self.assertTrue(any(n1 in str(n.get("text") or "") for n in retract_notes))
        self.assertTrue(any(n.get("operator") == "rev1" for n in retract_notes))
        self.assertEqual(
            [item["id"] for item in self.httpd.policy_loop.list_loops(policy_id=pid)],
            [loop_id],
        )

    # ------------------------------------------------------------------ 5. 存储层语义（计划 §2.1）

    def test_dataset_pending_weight_and_retract_helpers(self) -> None:
        store = self.httpd.policy_dataset
        pid = "ds-helper-policy"

        def _req(text: str) -> dict:
            return {"agent_id": "claude-code", "source": "check", "stage": "pre_input", "input_text": text}

        s1 = store.add_sample(pid, "confirmed_violation", _req("beta one"), alert_id="a1", event_id="alert:a1")
        s2 = store.add_sample(pid, "confirmed_violation", _req("beta two"), alert_id="a2", event_id="alert:a2")
        s3 = store.add_sample(pid, "false_positive", _req("alpha three"), alert_id="a3", event_id="alert:a3")

        self.assertEqual(
            set(store.pending_sample_ids(pid)),
            {s1["sample_id"], s2["sample_id"], s3["sample_id"]},
        )
        self.assertAlmostEqual(store.pending_weight(pid), 3.0, places=2)

        # 已合成样本不再计入待合成权重
        marked = store.mark_synthesized([s1["sample_id"], s2["sample_id"]], "ploop_test_ds")
        self.assertEqual(marked, 2)
        self.assertEqual(set(store.pending_sample_ids(pid)), {s3["sample_id"]})
        self.assertAlmostEqual(store.pending_weight(pid), 1.0, places=2)

        # retract_by_alert：按 alert 废止活跃样本，已合成样本保留但不再计入待合成权重，幂等
        self.assertEqual(store.retract_by_alert("a3"), 1)
        self.assertEqual(store.pending_sample_ids(pid), [])
        self.assertEqual(store.pending_weight(pid), 0.0)
        active = store.list_samples(policy_id=pid)
        self.assertEqual({s["sample_id"] for s in active}, {s1["sample_id"], s2["sample_id"]})
        self.assertTrue(all(s.get("synthesized") for s in active))
        superseded = [s for s in store.list_samples(policy_id=pid, include_superseded=True) if s["sample_id"] == s3["sample_id"]]
        self.assertEqual(len(superseded), 1)
        self.assertTrue(superseded[0]["superseded_by"])
        self.assertIn("retract", str(superseded[0]["superseded_by"]))
        self.assertEqual(store.retract_by_alert("a3"), 0)
        self.assertEqual(store.retract_by_alert("no-such-alert"), 0)


if __name__ == "__main__":
    unittest.main()
