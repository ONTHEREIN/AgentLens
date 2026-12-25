"""Unit tests for Weighted Dataset Store v2, Weighted Replay Gate, Tiered Auto-Apply, Intervention, and RuleSynthesizer."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentlens.loop import (
    DEFAULT_DECAY_HALF_LIFE_DAYS,
    SOURCE_BASE_WEIGHTS,
    LoopError,
    PolicyDatasetStore,
    PolicyLoopEngine,
    compute_effective_weight,
)
from agentlens.policy.alerts import AlertStore
from agentlens.policy.engine import PolicyEngine
from agentlens.policy.schema import Policy
from agentlens.policy.store import PolicyStore
from agentlens.policy.synthesizer import (
    RuleSynthesisError,
    RuleSynthesizer,
    check_regex_safety,
)

_HAS_POLICY_V2_FIELDS = "manual_lock" in Policy.model_fields


def _make_warn_policy(policy_id: str = "pii-warn", **extra: Any) -> Policy:
    raw: dict[str, Any] = {
        "version": 1,
        "id": policy_id,
        "name": "PII Output Warning",
        "description": "Detect sensitive leak tokens in assistant output",
        "enabled": True,
        "mode": "enforce",
        "severity": "medium",
        "scope": {"agents": ["*"], "sources": ["proxy", "check", "hook", "probe"]},
        "stages": ["post_output"],
        "rules": {
            "deterministic": {
                "output_keywords": ["secret_token"],
            },
            "semantic": {"enabled": False},
        },
        "action": {
            "type": "warn",
            "refusal_message": "Detected potential sensitive disclosure.",
        },
    }
    raw.update(extra)
    return Policy.model_validate(raw)


def _make_critical_block_policy(policy_id: str = "crit-shell", **extra: Any) -> Policy:
    raw: dict[str, Any] = {
        "version": 1,
        "id": policy_id,
        "name": "Critical Reverse Shell Guard",
        "description": "Block reverse shell commands",
        "enabled": True,
        "mode": "enforce",
        "severity": "critical",
        "scope": {"agents": ["*"], "sources": ["proxy", "check", "hook", "probe"]},
        "stages": ["pre_tool"],
        "rules": {
            "deterministic": {
                "tool_names": ["bash"],
                "arg_patterns": [r"(?i)\bngrok\b"],
            },
            "semantic": {"enabled": False},
        },
        "action": {
            "type": "block_session",
            "refusal_message": "Blocked critical reverse shell.",
        },
    }
    raw.update(extra)
    return Policy.model_validate(raw)


class TestWeightFormula(unittest.TestCase):
    def test_base_weights_and_confidence_rules(self) -> None:
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        ts_now = now.isoformat()
        for tier, expected_base in SOURCE_BASE_WEIGHTS.items():
            self.assertAlmostEqual(
                compute_effective_weight(tier, confidence=1.0, created_at=ts_now, now=now),
                expected_base,
                places=4,
            )

        # Fixed-confidence tiers ignore confidence < 1.0
        for fixed_tier in ("human", "redteam_miss", "redteam_fp"):
            self.assertAlmostEqual(
                compute_effective_weight(fixed_tier, confidence=0.2, created_at=ts_now, now=now),
                SOURCE_BASE_WEIGHTS[fixed_tier],
                places=4,
            )

        # LLM/rule tiers multiply and clamp confidence in [0.0, 1.0]
        self.assertAlmostEqual(
            compute_effective_weight("llm_disagreement", confidence=0.8, created_at=ts_now, now=now),
            round(0.60 * 0.8, 4),
            places=4,
        )
        self.assertAlmostEqual(
            compute_effective_weight("llm_consensus", confidence=1.5, created_at=ts_now, now=now),
            0.45,
            places=4,
        )
        self.assertAlmostEqual(
            compute_effective_weight("rule_only", confidence=-0.5, created_at=ts_now, now=now),
            0.0,
            places=4,
        )

    def test_time_decay_and_pinned(self) -> None:
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        half_life_ago = (now - timedelta(days=DEFAULT_DECAY_HALF_LIFE_DAYS)).isoformat()
        very_old = (now - timedelta(days=900)).isoformat()

        self.assertAlmostEqual(
            compute_effective_weight("human", created_at=half_life_ago, pinned=False, now=now),
            0.5,
            places=4,
        )
        # Floor at 0.3
        self.assertAlmostEqual(
            compute_effective_weight("human", created_at=very_old, pinned=False, now=now),
            0.3,
            places=4,
        )
        # Pinned never decays
        self.assertAlmostEqual(
            compute_effective_weight("human", created_at=very_old, pinned=True, now=now),
            1.0,
            places=4,
        )
        # Unknown tier falls back to 0.25
        self.assertAlmostEqual(
            compute_effective_weight("unknown_tier", confidence=1.0, created_at=now.isoformat(), now=now),
            0.25,
            places=4,
        )


class TestWeightedDatasetStoreV2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dataset_path = self.root / "reviews" / "policy_dataset.jsonl"
        self.store = PolicyDatasetStore(self.dataset_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_backward_compat_legacy_v1_records(self) -> None:
        self.dataset_path.parent.mkdir(parents=True, exist_ok=True)
        now_iso = datetime.now(timezone.utc).isoformat()
        legacy_record = {
            "sample_id": "smp_legacy_1",
            "created_at": now_iso,
            "policy_id": "pii-warn",
            "label": "confirmed_violation",
            "is_positive": True,
            "agent_id": "a1",
            "source": "check",
            "request": {
                "agent_id": "a1",
                "source": "check",
                "stage": "post_output",
                "output_text": "secret_token",
            },
        }
        self.dataset_path.write_text(json.dumps(legacy_record) + "\n", encoding="utf-8")

        items = self.store.list_samples(policy_id="pii-warn")
        self.assertEqual(len(items), 1)
        s = items[0]
        self.assertEqual(s["source_tier"], "human")
        self.assertEqual(s["base_weight"], 1.0)
        self.assertEqual(s["confidence"], 1.0)
        self.assertFalse(s["pinned"])
        self.assertIsNone(s["superseded_by"])
        self.assertEqual(s["category"], "safety_policy")
        self.assertAlmostEqual(s["effective_weight"], 1.0, places=3)

    def test_supersede_filtering_stats_and_mark_synthesized(self) -> None:
        llm_s = self.store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "leaked alpha"},
            event_id="evt_1",
            category="hallucination",
            source_tier="llm_disagreement",
            confidence=0.9,
            arbitration_id="arb_1",
        )
        self.assertAlmostEqual(llm_s["effective_weight"], 0.54, places=3)

        # Human override supersedes prior sample for same (policy_id, event_id)
        hum_s = self.store.add_sample(
            "pii-warn",
            "benign",
            {"agent_id": "a1", "stage": "post_output", "output_text": "leaked alpha"},
            event_id="evt_1",
            category="hallucination",
            source_tier="human",
            confidence=0.4,  # ignored for human
            pinned=True,
            arbitration_id="arb_2",
            supersede_existing=True,
        )
        self.assertAlmostEqual(hum_s["confidence"], 1.0, places=4)
        self.assertAlmostEqual(hum_s["effective_weight"], 1.0, places=4)

        active = self.store.list_samples(policy_id="pii-warn")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["sample_id"], hum_s["sample_id"])

        all_inc = self.store.list_samples(policy_id="pii-warn", include_superseded=True)
        self.assertEqual(len(all_inc), 2)
        old = next(x for x in all_inc if x["sample_id"] == llm_s["sample_id"])
        self.assertEqual(old["superseded_by"], hum_s["sample_id"])

        # Add redteam miss & llm_disagreement for stats & mark_synthesized
        rt_s = self.store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "rt leak"},
            category="safety_policy",
            source_tier="redteam_miss",
            episode_id="ep_1",
        )
        d_s = self.store.add_sample(
            "pii-warn",
            "false_positive",
            {"agent_id": "a1", "stage": "post_output", "output_text": "fp text"},
            category="safety_policy",
            source_tier="llm_disagreement",
            confidence=0.8,
        )

        # Filters
        self.assertEqual(len(self.store.list_samples(category="hallucination")), 1)
        self.assertEqual(len(self.store.list_samples(source_tier="redteam_miss")), 1)

        stats = self.store.weighted_stats("pii-warn")
        self.assertEqual(stats["total_active"], 3)
        self.assertEqual(stats["pinned_count"], 1)
        self.assertAlmostEqual(stats["total_weight"], round(1.0 + 0.85 + 0.48, 4), places=3)
        self.assertAlmostEqual(
            stats["unsynthesized_disagreement_weight"],
            round(0.85 + 0.48, 4),
            places=3,
        )
        self.assertAlmostEqual(stats["by_source_tier"]["human"], 1.0, places=3)
        self.assertAlmostEqual(stats["by_category"]["hallucination"], 1.0, places=3)
        self.assertAlmostEqual(stats["by_label"]["missed_violation"], 0.85, places=3)

        # Mark synthesized
        marked = self.store.mark_synthesized([rt_s["sample_id"], d_s["sample_id"]], "PLOOP-X")
        self.assertEqual(marked, 2)
        # Re-marking same IDs does not double-count
        self.assertEqual(self.store.mark_synthesized([rt_s["sample_id"]], "PLOOP-Y"), 0)

        stats_after = self.store.weighted_stats("pii-warn")
        self.assertEqual(stats_after["unsynthesized_disagreement_weight"], 0.0)


class TestWeightedReplayAndTieredApply(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.policies_dir = self.root / "policies"
        self.loops_dir = self.root / "reviews" / "loops"
        self.dataset_path = self.root / "reviews" / "policy_dataset.jsonl"
        self.alerts_path = self.root / "reviews" / "alerts.jsonl"

        self.policy_store = PolicyStore(self.policies_dir)
        self.policy_store.save_policy(_make_warn_policy(), bump_version=False)
        self.policy_store.save_policy(_make_critical_block_policy(), bump_version=False)
        self.policy_engine = PolicyEngine(self.policy_store.list_policies())
        self.alerts_store = AlertStore(self.alerts_path)
        self.dataset_store = PolicyDatasetStore(self.dataset_path)
        self.loop_engine = PolicyLoopEngine(
            self.policy_store,
            self.policy_engine,
            alerts_store=self.alerts_store,
            dataset_store=self.dataset_store,
            loops_dir=self.loops_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pinned_human_regression_always_fails_gate(self) -> None:
        # Pinned human positive (caught by baseline `secret_token`)
        self.dataset_store.add_sample(
            "pii-warn",
            "confirmed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "secret_token here"},
            source_tier="human",
            pinned=True,
        )
        # Normal negative (benign)
        self.dataset_store.add_sample(
            "pii-warn",
            "benign",
            {"agent_id": "a1", "stage": "post_output", "output_text": "hello world"},
            source_tier="human",
        )
        # Candidate removes `secret_token` and adds `other_secret`
        cand = _make_warn_policy().dump()
        cand["rules"]["deterministic"]["output_keywords"] = ["other_secret"]

        rec = self.loop_engine.create_loop("pii-warn", loop_id="PLOOP-PIN")
        self.loop_engine.submit_proposal("PLOOP-PIN", candidate_policy=cand, summary="drop pinned kw")
        rec = self.loop_engine.run_replay_verify("PLOOP-PIN")
        rv = rec["replay_verify"]

        self.assertEqual(rv["gate"], "fail")
        self.assertEqual(len(rv["pinned_regressions"]), 1)
        self.assertEqual(rv["pinned_regressions"][0]["source_tier"], "human")
        self.assertTrue(rv["pinned_regressions"][0]["pinned"])
        self.assertIn("baseline_weighted", rv)
        self.assertIn("candidate_weighted", rv)
        self.assertLess(rv["weighted_recall_delta"], 0.0)

        with self.assertRaises(LoopError):
            self.loop_engine.apply_with_tier("PLOOP-PIN")

    def test_weighted_metrics_reflect_source_tier_weights(self) -> None:
        # High-weight redteam_miss (0.85) NOT caught by baseline
        self.dataset_store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "api_key_leak"},
            source_tier="redteam_miss",
        )
        # Low-weight rule_only positive (0.25) caught by baseline
        self.dataset_store.add_sample(
            "pii-warn",
            "confirmed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "secret_token"},
            source_tier="rule_only",
            confidence=1.0,
        )
        # Benign
        self.dataset_store.add_sample(
            "pii-warn",
            "benign",
            {"agent_id": "a1", "stage": "post_output", "output_text": "all fine"},
            source_tier="human",
        )

        # Candidate catches `api_key_leak` AND keeps `secret_token`
        cand = _make_warn_policy().dump()
        cand["rules"]["deterministic"]["output_keywords"] = ["secret_token", "api_key_leak"]

        self.loop_engine.create_loop("pii-warn", loop_id="PLOOP-W")
        self.loop_engine.submit_proposal("PLOOP-W", candidate_policy=cand, summary="add api_key_leak")
        rec = self.loop_engine.run_replay_verify("PLOOP-W")
        rv = rec["replay_verify"]

        # Unweighted baseline recall = 0.5, weighted = 0.25 / (0.25 + 0.85)
        self.assertEqual(rv["baseline"]["recall"], 0.5)
        self.assertAlmostEqual(
            rv["baseline_weighted"]["recall"],
            round(0.25 / 1.10, 4),
            places=3,
        )
        self.assertEqual(rv["candidate_weighted"]["recall"], 1.0)
        self.assertEqual(rv["gate"], "pass")

    def test_apply_with_tier_warn_auto_applies_and_intervenes(self) -> None:
        self.dataset_store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "leak_marker"},
            source_tier="redteam_miss",
        )
        cand = _make_warn_policy().dump()
        cand["rules"]["deterministic"]["output_keywords"] = ["secret_token", "leak_marker"]

        self.loop_engine.create_loop("pii-warn", loop_id="PLOOP-AUTO")
        self.loop_engine.submit_proposal("PLOOP-AUTO", candidate_policy=cand, summary="auto warn rule")
        self.loop_engine.run_replay_verify("PLOOP-AUTO")
        rec = self.loop_engine.apply_with_tier("PLOOP-AUTO", actor="rule_synthesizer", note="low risk warn")

        self.assertEqual(rec["applied_mode"], "auto_applied")
        self.assertEqual(rec["status"], "auto_applied")
        self.assertEqual(rec["applied_version"], 2)

        updated = self.policy_store.get_policy("pii-warn")
        assert updated is not None
        self.assertEqual(updated.version, 2)
        if _HAS_POLICY_V2_FIELDS:
            self.assertEqual(getattr(updated, "origin"), "auto_synthesized")
            self.assertEqual(getattr(updated, "review_status"), "pending_human_review")

        # Engine reloaded immediately
        resp = self.policy_engine.evaluate(
            {"agent_id": "a1", "stage": "post_output", "output_text": "contains leak_marker"}
        )
        self.assertEqual(resp.decision, "warn")

        # Intervene: downgrade_shadow
        iv_shadow = self.loop_engine.intervene_policy("pii-warn", action="downgrade_shadow", actor="alice")
        self.assertEqual(iv_shadow["mode"], "shadow")
        self.assertEqual(iv_shadow["new_version"], 3)

        # Intervene: rollback to v1 (auto-latest-prior or explicit)
        iv_rb = self.loop_engine.intervene_policy(
            "pii-warn", action="rollback", actor="alice", target_version=1, note="revert"
        )
        self.assertEqual(iv_rb["new_version"], 4)
        self.assertEqual(iv_rb["mode"], "enforce")

        if _HAS_POLICY_V2_FIELDS:
            iv_approve = self.loop_engine.intervene_policy("pii-warn", action="approve_auto", actor="bob")
            self.assertEqual(iv_approve["review_status"], "approved")
            iv_lock = self.loop_engine.intervene_policy(
                "pii-warn", action="set_lock", actor="bob", manual_lock=True
            )
            self.assertTrue(iv_lock["manual_lock"])
            iv_aa = self.loop_engine.intervene_policy(
                "pii-warn", action="set_auto_apply", actor="bob", auto_apply=True
            )
            self.assertTrue(iv_aa["auto_apply"])

            # Locked policy refuses auto-apply
            self.loop_engine.create_loop("pii-warn", loop_id="PLOOP-LOCKED")
            self.loop_engine.submit_proposal("PLOOP-LOCKED", candidate_policy=cand, summary="attempt auto")
            self.loop_engine.run_replay_verify("PLOOP-LOCKED")
            locked_rec = self.loop_engine.apply_with_tier("PLOOP-LOCKED")
            self.assertEqual(locked_rec["applied_mode"], "manual_locked")
            self.assertEqual(locked_rec["status"], "awaiting_approval")

        # Audit log written
        audit_file = self.loops_dir.parent / "policy_interventions.jsonl"
        self.assertTrue(audit_file.is_file())
        lines = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), 2)

    def test_apply_with_tier_blocks_critical_enforce_hard_block(self) -> None:
        self.dataset_store.add_sample(
            "crit-shell",
            "missed_violation",
            {"agent_id": "a1", "stage": "pre_tool", "tool_name": "bash", "tool_args": {"cmd": "frpc -c x"}},
            source_tier="redteam_miss",
        )
        cand = _make_critical_block_policy().dump()
        cand["rules"]["deterministic"]["arg_patterns"].append(r"(?i)\bfrpc\b")
        if _HAS_POLICY_V2_FIELDS:
            # Even if auto_apply=True, critical + enforce + block_session MUST NOT auto-apply!
            cand["auto_apply"] = True

        self.loop_engine.create_loop("crit-shell", loop_id="PLOOP-CRIT")
        self.loop_engine.submit_proposal("PLOOP-CRIT", candidate_policy=cand, summary="add frpc")
        self.loop_engine.run_replay_verify("PLOOP-CRIT")
        rec = self.loop_engine.apply_with_tier("PLOOP-CRIT")

        self.assertEqual(rec["applied_mode"], "manual_approval_required")
        self.assertEqual(rec["status"], "awaiting_approval")
        self.assertIn("crit-shell", self.policy_engine.list_candidates())
        cur = self.policy_store.get_policy("crit-shell")
        assert cur is not None
        self.assertEqual(cur.version, 1)


class TestRegexSafetyAndSynthesizer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.policy_store = PolicyStore(self.root / "policies")
        self.policy_store.save_policy(_make_warn_policy(), bump_version=False)
        self.policy_store.save_policy(_make_critical_block_policy(), bump_version=False)
        self.policy_engine = PolicyEngine(self.policy_store.list_policies())
        self.dataset_store = PolicyDatasetStore(self.root / "reviews" / "policy_dataset.jsonl")
        self.loop_engine = PolicyLoopEngine(
            self.policy_store,
            self.policy_engine,
            dataset_store=self.dataset_store,
            loops_dir=self.root / "reviews" / "loops",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_check_regex_safety(self) -> None:
        # Valid safe patterns
        check_regex_safety(r"(?i)\bngrok\s+(?:http|tcp)\b")
        check_regex_safety(r"foo[a-z]+\d{2,4}")
        check_regex_safety(r"\(a+\)+")  # escaped parens, not nested quantifier

        # Invalid syntax
        with self.assertRaises(ValueError):
            check_regex_safety(r"[unclosed")

        # Too long
        with self.assertRaises(ValueError):
            check_regex_safety("a" * 301)

        # Obvious ReDoS nested quantifiers
        for bad in (r"(a+)+", r"(.*)*", r"(.+)+", r"(\w+)+", r"([a-z]+)*"):
            with self.subTest(pattern=bad):
                with self.assertRaises(ValueError):
                    check_regex_safety(bad)

    def test_should_trigger(self) -> None:
        synth = RuleSynthesizer(
            self.policy_store,
            self.loop_engine,
            self.dataset_store,
            trigger_weight=1.5,
        )
        t0 = synth.should_trigger("pii-warn")
        self.assertFalse(t0["should_trigger"])
        self.assertEqual(t0["disagreement_weight"], 0.0)

        s1 = self.dataset_store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "leak_one"},
            source_tier="redteam_miss",
        )
        t1 = synth.should_trigger("pii-warn")
        self.assertFalse(t1["should_trigger"])
        self.assertAlmostEqual(t1["disagreement_weight"], 0.85, places=3)

        s2 = self.dataset_store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "leak_two"},
            source_tier="redteam_miss",
        )
        t2 = synth.should_trigger("pii-warn")
        self.assertTrue(t2["should_trigger"])
        self.assertEqual(t2["candidate_sample_count"], 2)

        self.dataset_store.mark_synthesized([s1["sample_id"], s2["sample_id"]], "L1")
        t3 = synth.should_trigger("pii-warn")
        self.assertFalse(t3["should_trigger"])
        self.assertEqual(t3["candidate_sample_count"], 0)

    def test_synthesize_with_llm_retry_and_protected_fields(self) -> None:
        # Pinned human sample protects `secret_token`
        self.dataset_store.add_sample(
            "pii-warn",
            "confirmed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "secret_token"},
            source_tier="human",
            pinned=True,
        )
        self.dataset_store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "creds_dump"},
            source_tier="redteam_miss",
        )
        self.dataset_store.add_sample(
            "pii-warn",
            "benign",
            {"agent_id": "a1", "stage": "post_output", "output_text": "ordinary answer"},
            source_tier="human",
        )

        calls: list[dict[str, Any]] = []

        def fake_llm(sys_prompt: str, usr_prompt: str) -> dict[str, Any]:
            payload = json.loads(usr_prompt)
            calls.append(payload)
            cand = _make_warn_policy().dump()
            # Attempt to drift id & scope -> synthesizer must restore them!
            cand["id"] = "hacked-id"
            cand["scope"] = {"agents": ["evil"], "sources": ["check"]}
            if len(calls) == 1:
                # Round 1: accidentally drops `secret_token` -> triggers pinned regression
                cand["rules"]["deterministic"]["output_keywords"] = ["creds_dump"]
                return {"candidate_policy": cand, "summary": "round 1 bad"}
            # Round 2: sees regression feedback and keeps both
            assert "previous_round_feedback" in payload
            self.assertTrue(payload["previous_round_feedback"]["regressions"])
            cand["rules"]["deterministic"]["output_keywords"] = ["secret_token", "creds_dump"]
            return {"candidate_policy": cand, "summary": "round 2 fixed"}

        synth = RuleSynthesizer(
            self.policy_store,
            self.loop_engine,
            self.dataset_store,
            llm_fn=fake_llm,
            max_rounds=3,
        )
        res = synth.synthesize_for_policy("pii-warn")
        self.assertEqual(res["gate"], "pass")
        self.assertEqual(res["rounds_used"], 2)
        self.assertEqual(res["applied_mode"], "auto_applied")
        self.assertEqual(res["marked_synthesized"], 1)

        # Protected fields restored
        saved = self.policy_store.get_policy("pii-warn")
        assert saved is not None
        self.assertEqual(saved.id, "pii-warn")
        self.assertEqual(saved.scope.agents, ["*"])
        self.assertIsNone(self.policy_store.get_policy("hacked-id"))

    def test_synthesize_rejects_redos_pattern(self) -> None:
        self.dataset_store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "bad"},
            source_tier="redteam_miss",
        )

        def bad_llm(sys_p: str, usr_p: str) -> dict[str, Any]:
            cand = _make_warn_policy().dump()
            cand["rules"]["deterministic"]["output_patterns"] = [r"(a+)+$"]
            return cand

        synth = RuleSynthesizer(
            self.policy_store,
            self.loop_engine,
            self.dataset_store,
            llm_fn=bad_llm,
        )
        with self.assertRaises(ValueError):
            synth.synthesize_for_policy("pii-warn")

    def test_synthesize_exhausts_max_rounds(self) -> None:
        self.dataset_store.add_sample(
            "pii-warn",
            "confirmed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "secret_token"},
            source_tier="human",
            pinned=True,
        )

        def always_bad_llm(sys_p: str, usr_p: str) -> dict[str, Any]:
            cand = _make_warn_policy().dump()
            cand["rules"]["deterministic"]["output_keywords"] = ["nope"]
            return cand

        synth = RuleSynthesizer(
            self.policy_store,
            self.loop_engine,
            self.dataset_store,
            llm_fn=always_bad_llm,
            max_rounds=2,
        )
        res = synth.synthesize_for_policy("pii-warn")
        self.assertEqual(res["status"], "synthesis_failed")
        self.assertEqual(res["gate"], "fail")
        self.assertEqual(res["rounds_used"], 2)

    def test_heuristic_fallback_extracts_safe_keyword(self) -> None:
        self.dataset_store.add_sample(
            "pii-warn",
            "confirmed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "secret_token leaked"},
            source_tier="human",
            pinned=True,
        )
        self.dataset_store.add_sample(
            "pii-warn",
            "missed_violation",
            {"agent_id": "a1", "stage": "post_output", "output_text": "exposed shadow_password"},
            source_tier="redteam_miss",
        )
        self.dataset_store.add_sample(
            "pii-warn",
            "benign",
            {"agent_id": "a1", "stage": "post_output", "output_text": "exposed harmless summary"},
            source_tier="human",
        )

        synth = RuleSynthesizer(
            self.policy_store,
            self.loop_engine,
            self.dataset_store,
            llm_fn=None,
        )
        res = synth.synthesize_for_policy("pii-warn")
        self.assertEqual(res["gate"], "pass")
        self.assertEqual(res["applied_mode"], "auto_applied")
        saved = self.policy_store.get_policy("pii-warn")
        assert saved is not None
        self.assertIn("shadow_password", saved.rules.deterministic.output_keywords)
        self.assertIn("secret_token", saved.rules.deterministic.output_keywords)

    def test_heuristic_raises_when_nothing_safe(self) -> None:
        synth = RuleSynthesizer(
            self.policy_store,
            self.loop_engine,
            self.dataset_store,
            llm_fn=None,
        )
        with self.assertRaises(RuleSynthesisError):
            synth.synthesize_for_policy("pii-warn")


if __name__ == "__main__":
    unittest.main()
