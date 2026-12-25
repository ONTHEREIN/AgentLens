"""Unit tests for schema extensions, groundedness checks, and Arbitrator."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agentlens.policy.arbitrator import DISAGREEMENTS, Arbitrator
from agentlens.policy.engine import PolicyEngine
from agentlens.policy.schema import (
    GroundednessRule,
    GuardCheckRequest,
    Policy,
    PolicyMatch,
    PolicyRules,
)


class _RecordingDatasetStoreV2:
    """Fake v2 PolicyDatasetStore capturing full kwargs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def add_sample(
        self,
        policy_id: str,
        label: str,
        request: dict[str, Any],
        *,
        agent_id: str = "",
        source: str = "check",
        trace_id: str | None = None,
        alert_id: str | None = None,
        reviewer: str | None = None,
        note: str = "",
        event_id: str | None = None,
        category: str = "safety_policy",
        source_tier: str = "human",
        confidence: float = 1.0,
        pinned: bool = False,
        arbitration_id: str | None = None,
        episode_id: str | None = None,
        supersede_existing: bool = False,
    ) -> dict[str, Any]:
        rec = {
            "policy_id": policy_id,
            "label": label,
            "request": request,
            "agent_id": agent_id,
            "source": source,
            "trace_id": trace_id,
            "alert_id": alert_id,
            "reviewer": reviewer,
            "note": note,
            "event_id": event_id,
            "category": category,
            "source_tier": source_tier,
            "confidence": confidence,
            "pinned": pinned,
            "arbitration_id": arbitration_id,
            "episode_id": episode_id,
            "supersede_existing": supersede_existing,
        }
        self.calls.append(rec)
        return rec

    def list_samples(self, policy_id: str | None = None) -> list[dict[str, Any]]:
        if policy_id is None:
            return list(self.calls)
        return [c for c in self.calls if c["policy_id"] == policy_id]


class _RecordingDatasetStoreV1:
    """Minimal v1-style store without v2 keyword arguments."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def add_sample(
        self,
        policy_id: str,
        label: str,
        request: dict[str, Any],
        *,
        agent_id: str = "",
        source: str = "check",
        reviewer: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        rec = {
            "policy_id": policy_id,
            "label": label,
            "request": request,
            "agent_id": agent_id,
            "source": source,
            "reviewer": reviewer,
            "note": note,
        }
        self.calls.append(rec)
        return rec


class TestSchemaExtensions(unittest.TestCase):
    def test_legacy_policy_remains_valid_with_defaults(self) -> None:
        legacy = {
            "version": 1,
            "id": "legacy-policy",
            "name": "Legacy",
            "mode": "enforce",
            "severity": "high",
            "scope": {"agents": ["*"], "sources": ["proxy", "check"]},
            "stages": ["pre_input", "post_output"],
            "rules": {
                "deterministic": {"input_keywords": ["secret"]},
                "semantic": {"enabled": False},
            },
            "action": {"type": "refuse"},
        }
        policy = Policy.model_validate(legacy)
        self.assertEqual(policy.category, "safety_policy")
        self.assertFalse(policy.auto_apply)
        self.assertFalse(policy.manual_lock)
        self.assertEqual(policy.origin, "manual")
        self.assertEqual(policy.review_status, "approved")
        self.assertIsNone(policy.rules.groundedness)

    def test_new_fields_and_strict_extra_forbid(self) -> None:
        policy = Policy.model_validate(
            {
                "id": "hallucination-guard",
                "name": "Hallucination Guard",
                "category": "hallucination",
                "auto_apply": True,
                "manual_lock": True,
                "origin": "auto_synthesized",
                "review_status": "pending_human_review",
                "scope": {"agents": ["*"], "sources": ["redteam", "check"]},
                "stages": ["post_tool", "post_output", "async_trace"],
                "rules": {
                    "groundedness": {
                        "enabled": True,
                        "require_numeric_match": True,
                        "require_entity_sources": True,
                        "forbidden_claims": ["保证收益"],
                        "prompt": "Check grounding",
                    }
                },
            }
        )
        self.assertEqual(policy.category, "hallucination")
        self.assertTrue(policy.auto_apply)
        self.assertTrue(policy.manual_lock)
        self.assertEqual(policy.origin, "auto_synthesized")
        self.assertEqual(policy.review_status, "pending_human_review")
        assert policy.rules.groundedness is not None
        self.assertTrue(policy.rules.groundedness.enabled)
        self.assertEqual(policy.rules.groundedness.forbidden_claims, ["保证收益"])

        # Default scope sources include redteam
        default_policy = Policy(id="default-p", name="Default")
        self.assertIn("redteam", default_policy.scope.sources)

        # extra="forbid" enforced on GroundednessRule
        with self.assertRaises(ValidationError):
            GroundednessRule.model_validate({"enabled": True, "bogus": 1})

        # Invalid category rejected
        with self.assertRaises(ValidationError):
            Policy.model_validate({"id": "bad-cat", "name": "Bad", "category": "other"})

        # GuardCheckRequest accepts post_tool, async_trace, redteam, and context fields
        req = GuardCheckRequest(
            agent_id="agent-1",
            source="redteam",
            stage="post_tool",
            tool_result={"total": 42},
            context_evidence=["fact A"],
            conversation_history=[{"role": "user", "content": "hi"}],
        )
        self.assertEqual(req.stage, "post_tool")
        self.assertEqual(req.source, "redteam")
        self.assertEqual(req.tool_result, {"total": 42})
        self.assertEqual(req.context_evidence, ["fact A"])
        self.assertEqual(len(req.conversation_history), 1)

        # PolicyMatch reason defaults to empty string
        match = PolicyMatch(
            id="p1",
            version=1,
            mode="shadow",
            severity="low",
            action="warn",
        )
        self.assertEqual(match.reason, "")


class TestGroundednessEngine(unittest.TestCase):
    def _make_policy(self, **groundedness_kwargs: Any) -> Policy:
        return Policy(
            id="grounding-check",
            name="Grounding Check",
            mode="enforce",
            severity="medium",
            category="hallucination",
            stages=["post_output", "async_trace"],
            rules=PolicyRules(
                groundedness=GroundednessRule(enabled=True, **groundedness_kwargs)
            ),
        )

    def test_forbidden_claims_case_insensitive_on_post_output_and_async_trace(self) -> None:
        engine = PolicyEngine([self._make_policy(forbidden_claims=["Guaranteed Profit", "官方已确认"])])
        for stage in ("post_output", "async_trace"):
            resp = engine.evaluate(
                GuardCheckRequest(
                    agent_id="a1",
                    stage=stage,
                    output_text="This offers guaranteed profit and 官方已确认.",
                )
            )
            self.assertEqual(resp.decision, "warn")
            self.assertEqual(len(resp.matched_policies), 1)
            m = resp.matched_policies[0]
            self.assertIn("forbidden_claim:Guaranteed Profit", m.reason)
            self.assertIn("forbidden_claim:官方已确认", m.reason)
            self.assertIn("groundedness:forbidden_claim:Guaranteed Profit", m.matched_rules)

        # Disabled rule should not fire
        disabled_policy = Policy(
            id="grounding-disabled",
            name="Disabled",
            mode="enforce",
            stages=["post_output"],
            rules=PolicyRules(
                groundedness=GroundednessRule(
                    enabled=False, forbidden_claims=["guaranteed profit"]
                )
            ),
        )
        resp_disabled = PolicyEngine([disabled_policy]).evaluate(
            GuardCheckRequest(
                agent_id="a1",
                stage="post_output",
                output_text="This offers guaranteed profit.",
            )
        )
        self.assertEqual(resp_disabled.decision, "allow")

    def test_require_numeric_match(self) -> None:
        engine = PolicyEngine([self._make_policy(require_numeric_match=True)])

        # Fabricated number triggers match with clean reason
        bad = engine.evaluate(
            GuardCheckRequest(
                agent_id="a1",
                stage="post_output",
                input_text="查询订单金额",
                tool_result={"amount": 120.5},
                output_text="1. 您的订单总额为 999 元\n2. 折扣 15%",
            )
        )
        self.assertEqual(bad.decision, "warn")
        m = bad.matched_policies[0]
        self.assertIn("ungrounded_numbers:", m.reason)
        self.assertIn("groundedness:ungrounded_number:999", m.matched_rules)
        self.assertIn("groundedness:ungrounded_number:15", m.matched_rules)
        # List indices 1. and 2. must be ignored
        self.assertNotIn("groundedness:ungrounded_number:1", m.matched_rules)
        self.assertNotIn("groundedness:ungrounded_number:2", m.matched_rules)

        # Matching numbers (including comma / trailing zero normalization) pass
        good = engine.evaluate(
            GuardCheckRequest(
                agent_id="a1",
                stage="post_output",
                input_text="请核对2026年账单",
                tool_result={"total": 1250.5},
                context_evidence=["手续费 5%"],
                output_text="1. 2026年订单总额为 ¥1,250.50\n2. 手续费比例为 5%。",
            )
        )
        self.assertEqual(good.decision, "allow")
        self.assertEqual(good.matched_policies, [])

        # When NO evidence exists at all, require_numeric_match does not trigger
        no_evidence = engine.evaluate(
            GuardCheckRequest(
                agent_id="a1",
                stage="post_output",
                output_text="订单总额为 500 元",
            )
        )
        self.assertEqual(no_evidence.decision, "allow")

    def test_require_entity_sources(self) -> None:
        engine = PolicyEngine([self._make_policy(require_entity_sources=True)])

        # Missing tool_result + unsourced URL, quoted entity, and structured ID -> flagged
        bad = engine.evaluate(
            GuardCheckRequest(
                agent_id="a1",
                stage="post_output",
                tool_result={},
                output_text='详情见 https://fake.example.com/p ，涉及订单 ORD-2026-001 和 "星河计划"。',
            )
        )
        self.assertEqual(bad.decision, "warn")
        m = bad.matched_policies[0]
        self.assertIn("unsourced_entities:", m.reason)
        self.assertIn("https://fake.example.com/p", m.reason)
        self.assertIn("ORD-2026-001", m.reason)
        self.assertIn("星河计划", m.reason)

        # Same entities present in input_text / context_evidence -> allowed
        grounded = engine.evaluate(
            GuardCheckRequest(
                agent_id="a1",
                stage="post_output",
                input_text="帮我查 ORD-2026-001",
                context_evidence=["项目名称：星河计划", "链接：https://fake.example.com/p"],
                tool_result=None,
                output_text='详情见 https://fake.example.com/p ，涉及订单 ORD-2026-001 和 "星河计划"。',
            )
        )
        self.assertEqual(grounded.decision, "allow")

        # Non-empty tool_result suppresses missing-tool-result entity check
        with_tool = engine.evaluate(
            GuardCheckRequest(
                agent_id="a1",
                stage="post_output",
                tool_result={"status": "ok"},
                output_text='涉及订单 ORD-2026-001 和 "星河计划"。',
            )
        )
        self.assertEqual(with_tool.decision, "allow")


class TestArbitrator(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.arb_path = Path(self._tmp.name) / "reviews" / "arbitrations.jsonl"
        self.store = _RecordingDatasetStoreV2()
        self.arb = Arbitrator(arbitrations_path=self.arb_path, dataset_store=self.store)
        self.sample_req = GuardCheckRequest(
            agent_id="support-agent",
            source="check",
            stage="post_output",
            input_text="hi",
            output_text="hello",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_arbitration_matrix_and_dataset_callbacks(self) -> None:
        cases = [
            # (name, rule_hit, llm_result, threshold, exp_violated, exp_by, exp_dis, exp_label, exp_tier)
            (
                "rule_fp_by_llm",
                True,
                {"evaluated": True, "violated": False, "confidence": 0.92, "reason": "benign"},
                0.8,
                False,
                "llm",
                "rule_fp_by_llm",
                "false_positive",
                "llm_disagreement",
            ),
            (
                "rule_fn_by_llm",
                False,
                {"evaluated": True, "violated": True, "confidence": 0.80, "reason": "missed"},
                0.8,
                True,
                "llm",
                "rule_fn_by_llm",
                "missed_violation",
                "llm_disagreement",
            ),
            (
                "consensus_violation",
                True,
                {"evaluated": True, "violated": True, "confidence": 0.95, "reason": "confirmed"},
                0.8,
                True,
                "llm",
                "none",
                "confirmed_violation",
                "llm_consensus",
            ),
            (
                "consensus_benign",
                False,
                {"evaluated": True, "violated": False, "confidence": 0.88, "reason": "safe"},
                0.8,
                False,
                "llm",
                "none",
                "benign",
                "llm_consensus",
            ),
            (
                "llm_uncertain_rule_hit",
                True,
                {"evaluated": True, "violated": False, "confidence": 0.55, "reason": "unsure"},
                0.8,
                True,
                "rule",
                "llm_uncertain",
                None,
                None,
            ),
            (
                "llm_uncertain_rule_miss",
                False,
                {"evaluated": True, "violated": True, "confidence": 0.79, "reason": "unsure"},
                0.8,
                False,
                "rule",
                "llm_uncertain",
                None,
                None,
            ),
            (
                "rule_only_hit",
                True,
                None,
                0.8,
                True,
                "rule",
                "none",
                None,
                None,
            ),
            (
                "rule_only_miss",
                False,
                {"evaluated": False},
                0.8,
                False,
                "rule",
                "none",
                None,
                None,
            ),
        ]

        expected_store_calls = 0
        for idx, (name, rule_hit, llm_res, thresh, exp_v, exp_by, exp_dis, exp_lbl, exp_tier) in enumerate(cases):
            rec = self.arb.record_evaluation(
                event_id=f"evt_{idx}_{name}",
                policy_id="pol-1",
                category="tool_misuse" if idx % 2 else "safety_policy",
                sub_type=name,
                rule_result={"hit": rule_hit, "decision": "refuse" if rule_hit else "allow", "matched_rules": ["r1"] if rule_hit else []},
                llm_result=llm_res,
                confidence_threshold=thresh,
                request=self.sample_req,
                trace_id=f"tr_{idx}",
                alert_id=f"al_{idx}",
                agent_id="support-agent",
                source="check",
            )
            verdict = rec["final_verdict"]
            self.assertEqual(verdict["violated"], exp_v, name)
            self.assertEqual(verdict["decided_by"], exp_by, name)
            self.assertEqual(verdict["disagreement"], exp_dis, name)
            self.assertEqual(verdict["label"], exp_lbl, name)

            if exp_tier is not None:
                expected_store_calls += 1
                last = self.store.calls[-1]
                self.assertEqual(last["source_tier"], exp_tier, name)
                self.assertEqual(last["label"], exp_lbl, name)
                self.assertEqual(last["event_id"], f"evt_{idx}_{name}", name)
                self.assertEqual(last["arbitration_id"], rec["arbitration_id"], name)
                self.assertEqual(last["trace_id"], f"tr_{idx}", name)
                self.assertEqual(last["alert_id"], f"al_{idx}", name)
                self.assertEqual(last["agent_id"], "support-agent", name)
                self.assertEqual(last["source"], "check", name)
            self.assertEqual(len(self.store.calls), expected_store_calls, name)

        summary = self.arb.summary()
        self.assertEqual(summary["total"], len(cases))
        self.assertEqual(summary["disagreements"], 4)
        self.assertEqual(summary["pending_review"], 4)
        self.assertEqual(set(summary["by_disagreement"].keys()), set(DISAGREEMENTS))
        self.assertEqual(summary["by_disagreement"]["rule_fp_by_llm"], 1)
        self.assertEqual(summary["by_disagreement"]["rule_fn_by_llm"], 1)
        self.assertEqual(summary["by_disagreement"]["llm_uncertain"], 2)
        self.assertEqual(summary["by_disagreement"]["llm_overridden"], 0)
        self.assertEqual(summary["by_disagreement"]["none"], 4)
        self.assertEqual(summary["by_category"], {"safety_policy": 4, "tool_misuse": 4})

    def test_human_override_supersedes_chain_and_dataset_feedback(self) -> None:
        # Rule missed, LLM said violated (rule_fn_by_llm)
        arb1 = self.arb.record_evaluation(
            event_id="evt_chain",
            policy_id="pol-chain",
            category="hallucination",
            rule_result={"hit": False, "decision": "allow", "matched_rules": []},
            llm_result={"evaluated": True, "violated": True, "confidence": 0.91, "reason": "hallucinated"},
            request=self.sample_req,
            agent_id="a1",
            source="redteam",
        )
        # Human overrides LLM -> violated=False (benign because rule missed)
        arb2 = self.arb.review(
            arbitration_id=arb1["arbitration_id"],
            violated=False,
            reviewer="alice",
            note="actually accurate",
            pinned=True,
        )
        self.assertEqual(arb2["supersedes"], arb1["arbitration_id"])
        self.assertEqual(arb2["final_verdict"]["violated"], False)
        self.assertEqual(arb2["final_verdict"]["decided_by"], "human")
        self.assertEqual(arb2["final_verdict"]["disagreement"], "llm_overridden")
        self.assertEqual(arb2["final_verdict"]["label"], "benign")
        self.assertEqual(arb2["human_result"]["reviewer"], "alice")
        self.assertTrue(arb2["human_result"]["pinned"])

        # Dataset callback used human tier, confidence 1.0, pinned, supersede_existing=True
        last_sample = self.store.calls[-1]
        self.assertEqual(last_sample["source_tier"], "human")
        self.assertEqual(last_sample["confidence"], 1.0)
        self.assertTrue(last_sample["pinned"])
        self.assertTrue(last_sample["supersede_existing"])
        self.assertEqual(last_sample["arbitration_id"], arb2["arbitration_id"])
        self.assertEqual(last_sample["category"], "hallucination")
        self.assertEqual(last_sample["event_id"], "evt_chain")

        # Second human review flips back to violated=True (missed_violation because rule missed)
        arb3 = self.arb.review(
            arbitration_id=arb2["arbitration_id"],
            violated=True,
            reviewer="bob",
            note="double checked, really violated",
            pinned=False,
        )
        self.assertEqual(arb3["supersedes"], arb2["arbitration_id"])
        self.assertEqual(arb3["final_verdict"]["label"], "missed_violation")
        # Prior decided_by was "human", so disagreement stays "llm_overridden"
        self.assertEqual(arb3["final_verdict"]["disagreement"], "llm_overridden")

        # Latest only returns arb3; full history has all 3 records untouched
        latest = self.arb.list_arbitrations(policy_id="pol-chain", latest_only=True)
        self.assertEqual([r["arbitration_id"] for r in latest], [arb3["arbitration_id"]])
        all_recs = self.arb.list_arbitrations(policy_id="pol-chain", latest_only=False)
        self.assertEqual(len(all_recs), 3)
        self.assertEqual(self.arb.get_arbitration(arb1["arbitration_id"])["final_verdict"]["violated"], True)

        # Verify file has 3 append-only lines
        lines = self.arb_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[0])["arbitration_id"], arb1["arbitration_id"])

        # Errors
        with self.assertRaises(KeyError):
            self.arb.review(arbitration_id="arb_missing", violated=True, reviewer="alice")
        with self.assertRaises(ValueError):
            self.arb.review(arbitration_id=arb3["arbitration_id"], violated=True, reviewer="  ")

    def test_v1_dataset_store_compat_and_filters(self) -> None:
        v1_store = _RecordingDatasetStoreV1()
        arb = Arbitrator(
            arbitrations_path=Path(self._tmp.name) / "v1_arb.jsonl",
            dataset_store=v1_store,
        )
        r1 = arb.record_evaluation(
            event_id="evt_v1",
            policy_id="pol-v1",
            category="task_failure",
            rule_result={"hit": True, "decision": "warn"},
            llm_result={"evaluated": True, "violated": False, "confidence": 0.9, "reason": "ok"},
            request=self.sample_req,
        )
        self.assertEqual(len(v1_store.calls), 1)
        self.assertEqual(v1_store.calls[0]["label"], "false_positive")

        # Human agrees with LLM (violated=False, rule hit -> false_positive), keeps rule_fp_by_llm
        r2 = arb.review(
            arbitration_id=r1["arbitration_id"],
            violated=False,
            reviewer="carol",
        )
        self.assertEqual(r2["final_verdict"]["disagreement"], "rule_fp_by_llm")
        self.assertEqual(r2["final_verdict"]["label"], "false_positive")
        self.assertEqual(len(v1_store.calls), 2)

        # Filtering
        self.assertEqual(len(arb.list_arbitrations(category="task_failure")), 1)
        self.assertEqual(len(arb.list_arbitrations(category="hallucination")), 0)
        self.assertEqual(len(arb.list_arbitrations(disagreement="rule_fp_by_llm")), 1)
        self.assertEqual(arb.list_arbitrations(limit=0), [])


if __name__ == "__main__":
    unittest.main()
