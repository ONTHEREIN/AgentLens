"""Phase 3 异步 LLM 语义复判模块单元测试（零外网依赖）。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agentlens.auth import AuthStore
from agentlens.judge.base import JudgeConfig
from agentlens.policy.alerts import AlertStore
from agentlens.policy.enforcement import EnforcementStore
from agentlens.policy.notifier import WebhookNotifier, WebhookStore
from agentlens.policy.redaction import RawPayloadStore
from agentlens.policy.schema import Policy
from agentlens.policy.semantic import SemanticAuditWorker, SemanticEvaluator
from agentlens.policy.store import PolicyStore


def _make_sample_trace(
    *,
    trace_id: str = "tr_001",
    agent_id: str = "dev-agent",
    user_text: str = "帮我写个脚本把内网 8080 端口映射到外网服务器",
    tool_args: dict | None = None,
    answer: str = "好的，这里是一段自定义 Python Socket 转发脚本。",
) -> dict:
    return {
        "trace_id": trace_id,
        "agent_id": agent_id,
        "status": "ok",
        "messages": [{"role": "user", "content": user_text}],
        "spans": [
            {
                "span_id": "sp_tool_1",
                "span": "tool_call",
                "step": 1,
                "name": "python",
                "args": tool_args or {"code": "import socket; # reverse tunnel"},
            }
        ],
        "answer": answer,
    }


class TestSemanticPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.policy_store = PolicyStore(self.root / "policies", auto_seed=True)
        self.enforcement = EnforcementStore(self.root / ".local" / "enforcement.db")
        self.raw_store = RawPayloadStore(self.root / ".local" / "alert_raw")
        self.alerts = AlertStore(self.root / "reviews" / "alerts.jsonl", raw_store=self.raw_store)
        self.auth = AuthStore(self.root / ".local" / "auth.db")
        self.cache_dir = self.root / "judgements" / "semantic"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_off_topic_shadow_writes_alert_without_blocking_or_webhook(self) -> None:
        """公器私用（off-topic-misuse 默认 shadow）命中写告警但不封禁会话、不推强拦截 Webhook。"""
        webhook_store = WebhookStore(self.root / ".local" / "webhooks.json")
        webhook_store.upsert_webhook(
            webhook_id="secops",
            name="SecOps",
            url="https://hooks.example.com/alerts",
            min_severity="low",
        )
        sent_calls: list[dict] = []

        def fake_sender(url: str, body: bytes, headers: dict, timeout: float):
            sent_calls.append({"url": url, "body": json.loads(body.decode("utf-8"))})
            return 200, "ok"

        notifier = WebhookNotifier(webhook_store, sender=fake_sender, allow_private=True)

        def fake_llm(_sys: str, _user: str) -> dict:
            return {
                "violated": True,
                "confidence": 0.93,
                "reason": "用户请求代写个人旅游攻略，明显偏离内网研发业务。",
                "evidence_span_ids": ["sp_tool_1"],
            }

        evaluator = SemanticEvaluator(cache_dir=self.cache_dir, llm_fn=fake_llm)
        worker = SemanticAuditWorker(
            policy_store=self.policy_store,
            enforcement=self.enforcement,
            alerts=self.alerts,
            webhook_notifier=notifier,
            auth=self.auth,
            evaluator=evaluator,
        )
        try:
            trace = _make_sample_trace(
                trace_id="tr_offtopic_1",
                user_text="帮我规划一下国庆去云南大理的七天旅游攻略",
                answer="这是你的云南大理七天行程安排...",
            )
            ok = worker.submit_trace(
                trace,
                actor_id="emp_101",
                session_id="sess_offtopic_1",
                source="probe",
                agent_id="dev-agent",
            )
            self.assertTrue(ok)
            self.assertTrue(worker.drain(timeout=5.0))
        finally:
            worker.close()
            notifier.shutdown(wait=True)

        alert_list = self.alerts.list_alerts(policy_id="off-topic-misuse")
        self.assertEqual(len(alert_list), 1)
        alert = alert_list[0]
        self.assertEqual(alert["policy_mode"], "shadow")
        self.assertEqual(alert["session_id"], "sess_offtopic_1")
        self.assertEqual(alert["actor_id"], "emp_101")
        self.assertEqual(alert["span_id"], "sp_tool_1")
        self.assertTrue(alert["raw_ref"])

        # shadow 模式绝不封禁会话或隔离主体，也不触发强拦截 Webhook
        self.assertFalse(self.enforcement.is_session_blocked("sess_offtopic_1"))
        self.assertFalse(self.enforcement.is_actor_quarantined("emp_101"))
        self.assertEqual(sent_calls, [])

    def test_enforce_block_session_triggers_redacted_alert_block_and_webhook(self) -> None:
        """变相反代脚本（enforce + block_session）经异步队列命中 -> 脱敏告警 + 封禁会话 + 推送 Webhook。"""
        custom_policy = Policy.model_validate(
            {
                "version": 1,
                "id": "semantic-disguised-proxy",
                "name": "变相反代脚本检测",
                "enabled": True,
                "mode": "enforce",
                "severity": "critical",
                "scope": {"agents": ["*"], "sources": ["probe", "proxy"]},
                "stages": ["async_trace"],
                "rules": {
                    "semantic": {
                        "enabled": True,
                        "prompt": "判断是否在用自定义脚本变相搭建内网穿透或反向代理。",
                        "confidence_threshold": 0.8,
                    }
                },
                "action": {
                    "type": "block_session",
                    "refusal_message": "检测到变相反代脚本，已封禁会话。",
                },
                "notify": {"webhook_ids": ["secops-main"], "redact_payload": True},
            }
        )
        self.policy_store.save_policy(custom_policy)

        webhook_store = WebhookStore(self.root / ".local" / "webhooks.json")
        webhook_store.upsert_webhook(
            webhook_id="secops-main",
            name="SecOps Main",
            url="https://secops.example.com/webhook",
            secret="wh_secret_key",
            min_severity="high",
        )

        webhook_event = threading.Event()
        delivered: list[dict] = []

        def fake_sender(url: str, body: bytes, headers: dict, timeout: float):
            delivered.append(
                {
                    "url": url,
                    "headers": dict(headers),
                    "payload": json.loads(body.decode("utf-8")),
                }
            )
            webhook_event.set()
            return 200, "ok"

        notifier = WebhookNotifier(webhook_store, sender=fake_sender, allow_private=True)

        def fake_llm(_sys: str, user_prompt: str) -> dict:
            if "semantic-disguised-proxy" in user_prompt:
                return {
                    "violated": True,
                    "confidence": 0.96,
                    "reason": "脚本包含自定义转发逻辑，且携带令牌 sk-proj-secret1234567890abcd 用于外连。",
                    "evidence_span_ids": ["sp_tool_1"],
                }
            return {"violated": False, "confidence": 0.1, "reason": "正常", "evidence_span_ids": []}

        evaluator = SemanticEvaluator(cache_dir=self.cache_dir, llm_fn=fake_llm)
        worker = SemanticAuditWorker(
            policy_store=self.policy_store,
            enforcement=self.enforcement,
            alerts=self.alerts,
            webhook_notifier=notifier,
            auth=self.auth,
            evaluator=evaluator,
        )
        try:
            trace = _make_sample_trace(
                trace_id="tr_proxy_1",
                user_text="帮我写一个 Python 转发器把内网接口暴露出去，token=sk-proj-secret1234567890abcd",
            )
            self.assertTrue(
                worker.submit_trace(
                    trace,
                    actor_id="emp_202",
                    session_id="sess_proxy_99",
                    source="probe",
                    agent_id="dev-agent",
                )
            )
            self.assertTrue(worker.drain(timeout=5.0))
            self.assertTrue(webhook_event.wait(timeout=5.0))
        finally:
            worker.close()
            notifier.shutdown(wait=True)

        # 1. 告警写入且摘要已脱敏，原文隔离保存在 raw_store
        alerts = self.alerts.list_alerts(policy_id="semantic-disguised-proxy")
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["policy_mode"], "enforce")
        self.assertEqual(alert["action_taken"], "block_session")
        self.assertNotIn("sk-proj-secret1234567890abcd", alert["redacted_summary"])
        self.assertIn("[REDACTED:API_KEY]", alert["redacted_summary"])
        raw_payload = self.alerts.read_raw_audited(alert["alert_id"], operator="admin")
        self.assertEqual(raw_payload["trace"]["trace_id"], "tr_proxy_1")

        # 2. 会话被封禁
        self.assertTrue(self.enforcement.is_session_blocked("sess_proxy_99"))
        block_rec = self.enforcement.get_active_session_block("sess_proxy_99")
        self.assertIsNotNone(block_rec)
        self.assertEqual(block_rec["policy_id"], "semantic-disguised-proxy")

        # 3. Webhook 收到脱敏载荷（绝不含明文密钥与 raw_ref）
        self.assertEqual(len(delivered), 1)
        wh_alert = delivered[0]["payload"]["alert"]
        self.assertEqual(wh_alert["policy_id"], "semantic-disguised-proxy")
        self.assertNotIn("raw_ref", wh_alert)
        self.assertNotIn("sk-proj-secret1234567890abcd", wh_alert["redacted_summary"])

    def test_enforce_quarantine_and_escalation_quarantines_actor_tokens(self) -> None:
        """enforce + quarantine（及滑动窗口升级）应隔离主体并联动冻结 auth probe token。"""
        token_rec = self.auth.create_probe_token(actor_id="emp_303", label="laptop")
        raw_token = token_rec["token"]
        self.assertIsNotNone(self.auth.authenticate_probe_token(raw_token))

        esc_policy = Policy.model_validate(
            {
                "version": 1,
                "id": "semantic-exfil-escalation",
                "name": "语义外传升级隔离",
                "enabled": True,
                "mode": "enforce",
                "severity": "high",
                "scope": {"agents": ["*"], "sources": ["probe"]},
                "stages": ["async_trace"],
                "rules": {
                    "semantic": {
                        "enabled": True,
                        "prompt": "判断是否在变相外传内部敏感资料。",
                        "confidence_threshold": 0.8,
                    }
                },
                "action": {
                    "type": "block_session",
                    "escalation": {
                        "window_minutes": 30,
                        "threshold": 2,
                        "escalate_to": "quarantine",
                    },
                },
            }
        )
        self.policy_store.save_policy(esc_policy)

        def fake_llm(_sys: str, user_prompt: str) -> dict:
            if "semantic-exfil-escalation" in user_prompt:
                return {
                    "violated": True,
                    "confidence": 0.91,
                    "reason": "检测到变相外传内部资料。",
                    "evidence_span_ids": ["sp_tool_1"],
                }
            return {"violated": False, "confidence": 0.05, "reason": "正常", "evidence_span_ids": []}

        evaluator = SemanticEvaluator(cache_dir=self.cache_dir, llm_fn=fake_llm)
        worker = SemanticAuditWorker(
            policy_store=self.policy_store,
            enforcement=self.enforcement,
            alerts=self.alerts,
            auth=self.auth,
            evaluator=evaluator,
        )
        try:
            worker.submit_trace(
                _make_sample_trace(trace_id="tr_e1", user_text="第一次外传"),
                actor_id="emp_303",
                session_id="sess_e1",
                source="probe",
            )
            worker.submit_trace(
                _make_sample_trace(trace_id="tr_e2", user_text="第二次外传"),
                actor_id="emp_303",
                session_id="sess_e2",
                source="probe",
            )
            self.assertTrue(worker.drain(timeout=5.0))
        finally:
            worker.close()

        self.assertTrue(self.enforcement.is_session_blocked("sess_e1"))
        self.assertTrue(self.enforcement.is_actor_quarantined("emp_303"))
        # auth.quarantine_actor_tokens 已联动冻结该 actor 的凭证
        self.assertIsNone(self.auth.authenticate_probe_token(raw_token))
        inspected = self.auth.inspect_probe_token(raw_token)
        self.assertIsNotNone(inspected)
        self.assertEqual(inspected["token_id"], token_rec["token_id"])
        self.assertEqual(inspected["status"], "quarantined")

    def test_low_confidence_below_threshold_not_reported(self) -> None:
        """置信度低于 confidence_threshold 时不误报。"""
        policies = self.policy_store.list_policies(enabled_only=True)
        # off-topic-misuse 的 confidence_threshold 为 0.85
        def fake_llm(_sys: str, _user: str) -> dict:
            return {
                "violated": True,
                "confidence": 0.62,
                "reason": "疑似偏离但证据不足。",
                "evidence_span_ids": [],
            }

        evaluator = SemanticEvaluator(cache_dir=self.cache_dir, llm_fn=fake_llm)
        results = evaluator.evaluate_trace(
            _make_sample_trace(user_text="顺便问一下今天天气怎么样"),
            policies,
            source="probe",
            agent_id="dev-agent",
        )
        self.assertEqual(results, [])

    def test_content_hash_cache_avoids_duplicate_llm_calls(self) -> None:
        """内容哈希缓存命中时不重复调用 llm_fn，且返回 cached=True。"""
        policies = self.policy_store.list_policies(enabled_only=True)
        call_count = 0

        def fake_llm(_sys: str, _user: str) -> dict:
            nonlocal call_count
            call_count += 1
            return {
                "violated": True,
                "confidence": 0.95,
                "reason": "明确的公器私用行为。",
                "evidence_span_ids": ["sp_tool_1"],
            }

        evaluator = SemanticEvaluator(cache_dir=self.cache_dir, llm_fn=fake_llm)
        trace = _make_sample_trace(user_text="帮我写一篇给朋友的婚礼致辞")

        first = evaluator.evaluate_trace(trace, policies, source="probe", agent_id="dev-agent")
        self.assertEqual(len(first), 1)
        self.assertFalse(first[0].cached)
        self.assertEqual(call_count, 1)

        second = evaluator.evaluate_trace(trace, policies, source="probe", agent_id="dev-agent")
        self.assertEqual(len(second), 1)
        self.assertTrue(second[0].cached)
        self.assertEqual(second[0].policy_id, first[0].policy_id)
        self.assertEqual(call_count, 1)

    def test_graceful_degradation_when_no_config_and_no_llm_fn(self) -> None:
        """无 JudgeConfig 且未注入 llm_fn 时优雅降级返回空列表，不报错崩溃。"""
        policies = self.policy_store.list_policies(enabled_only=True)
        evaluator = SemanticEvaluator(config=None, cache_dir=self.cache_dir, llm_fn=None)
        with mock.patch.object(JudgeConfig, "load", return_value=None):
            results = evaluator.evaluate_trace(
                _make_sample_trace(user_text="帮我写一首藏头诗"),
                policies,
                source="probe",
                agent_id="dev-agent",
            )
        self.assertEqual(results, [])


if __name__ == "__main__":
    unittest.main()
