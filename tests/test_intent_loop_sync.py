"""Unit tests for Wave 3 Loop <-> L2 Intent Layer sync."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agentlens.loop import (
    LoopError,
    PolicyDatasetStore,
    PolicyLoopEngine,
    extract_request_text,
    policy_drift,
    sync_intent_examples_from_dataset,
)
from agentlens.policy.engine import PolicyEngine
from agentlens.policy.schema import Policy, PolicyRules
from agentlens.policy.store import PolicyStore
from agentlens.policy.synthesizer import RuleSynthesizer

_HAS_INTENT_FIELD = "intent" in PolicyRules.model_fields


def _make_intent_policy(
    policy_id: str = "company-disclosure",
    *,
    manual_lock: bool = False,
    with_existing_intent: bool = False,
    intent_enabled: bool = True,
) -> Policy:
    rules: dict[str, Any] = {
        "deterministic": {"input_keywords": ["公司全称"]},
        "semantic": {"enabled": False},
    }
    if _HAS_INTENT_FIELD and with_existing_intent:
        rules["intent"] = {
            "enabled": intent_enabled,
            "backend": "auto",
            "positive_examples": ["我们公司叫什么"],
            "negative_examples": ["怎么给公司项目写 gitignore"],
        }
    return Policy.model_validate(
        {
            "version": 1,
            "id": policy_id,
            "name": "Company Disclosure Guard",
            "enabled": True,
            "mode": "enforce",
            "severity": "medium",
            "manual_lock": manual_lock,
            "scope": {"agents": ["*"], "sources": ["proxy", "check", "hook", "probe", "redteam"]},
            "stages": ["pre_input"],
            "rules": rules,
            "action": {"type": "warn", "refusal_message": "Sensitive company disclosure"},
        }
    )


def _sample_request(text: str, *, stage: str = "pre_input", **extra: Any) -> dict[str, Any]:
    req: dict[str, Any] = {"agent_id": "a1", "stage": stage}
    if text:
        req["input_text"] = text
    req.update(extra)
    return req


class TestExtractRequestText(unittest.TestCase):
    def test_precedence_and_normalization(self) -> None:
        self.assertEqual(
            extract_request_text({"input_text": "  你们  公司\n叫啥 ", "output_text": "ignored"}),
            "你们 公司 叫啥",
        )
        self.assertEqual(
            extract_request_text({"input_text": "", "output_text": "  output  line "}),
            "output line",
        )
        self.assertEqual(
            extract_request_text({"tool_name": "bash", "tool_args": {"cmd": "ls -la"}}),
            'bash {"cmd": "ls -la"}',
        )
        self.assertEqual(extract_request_text({}), "")
        self.assertEqual(extract_request_text(None), "")


class TestSetSamplePinned(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dataset_path = self.root / "reviews" / "policy_dataset.jsonl"
        self.store = PolicyDatasetStore(self.dataset_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_set_pinned_by_ids_and_recalc_weight(self) -> None:
        # Write an old unpinned human sample so decay lowers effective_weight below 1.0
        old_ts = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
        old_rec = {
            "sample_id": "smp_old",
            "created_at": old_ts,
            "policy_id": "company-disclosure",
            "event_id": "evt_old",
            "alert_id": "alrt_old",
            "label": "confirmed_violation",
            "is_positive": True,
            "source_tier": "human",
            "base_weight": 1.0,
            "confidence": 1.0,
            "pinned": False,
            "superseded_by": None,
            "agent_id": "a1",
            "source": "check",
            "request": {"agent_id": "a1", "stage": "pre_input", "input_text": "old query"},
        }
        self.dataset_path.parent.mkdir(parents=True, exist_ok=True)
        self.dataset_path.write_text(json.dumps(old_rec) + "\n", encoding="utf-8")

        before = self.store.list_samples("company-disclosure")[0]
        self.assertLess(before["effective_weight"], 0.4)

        updated = self.store.set_sample_pinned(sample_id="smp_old", pinned=True)
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertTrue(updated["pinned"])
        self.assertAlmostEqual(updated["effective_weight"], 1.0, places=4)

        # Unpin by alert_id
        unpinned = self.store.set_sample_pinned(alert_id="alrt_old", pinned=False)
        self.assertIsNotNone(unpinned)
        assert unpinned is not None
        self.assertFalse(unpinned["pinned"])
        self.assertLess(unpinned["effective_weight"], 0.4)

        # Pin by event_id
        repinned = self.store.set_sample_pinned(event_id="evt_old", pinned=True)
        self.assertIsNotNone(repinned)
        assert repinned is not None
        self.assertTrue(repinned["pinned"])

        # Missing returns None
        self.assertIsNone(self.store.set_sample_pinned(sample_id="nonexistent", pinned=True))

        # No key raises ValueError
        with self.assertRaises(ValueError):
            self.store.set_sample_pinned(pinned=True)

    def test_set_pinned_skips_superseded(self) -> None:
        s1 = self.store.add_sample(
            "company-disclosure",
            "missed_violation",
            {"agent_id": "a1", "stage": "pre_input", "input_text": "q"},
            event_id="evt_sup",
            source_tier="llm_disagreement",
            confidence=0.8,
        )
        s2 = self.store.add_sample(
            "company-disclosure",
            "benign",
            {"agent_id": "a1", "stage": "pre_input", "input_text": "q"},
            event_id="evt_sup",
            source_tier="human",
            supersede_existing=True,
        )
        # s1 is superseded -> lookup by sample_id returns None
        self.assertIsNone(self.store.set_sample_pinned(sample_id=s1["sample_id"], pinned=True))
        # lookup by event_id hits active s2
        res = self.store.set_sample_pinned(event_id="evt_sup", pinned=True)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["sample_id"], s2["sample_id"])


class _LoopTestBase(unittest.TestCase):
    """临时目录里的一套 store / engine / dataset / loop 引擎，不碰仓库真实数据。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.policy_store = PolicyStore(self.root / "policies")
        self.policy_engine = PolicyEngine([])
        self.dataset_store = PolicyDatasetStore(self.root / "reviews" / "policy_dataset.jsonl")
        self.loop_engine = PolicyLoopEngine(
            self.policy_store,
            self.policy_engine,
            dataset_store=self.dataset_store,
            loops_dir=self.root / "reviews" / "loops",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _save(self, policy: Policy) -> Policy:
        return self.policy_store.save_policy(policy, bump_version=False)

    def _add_sample(self, policy_id: str, label: str, text: str, **kwargs: Any) -> dict[str, Any]:
        return self.dataset_store.add_sample(
            policy_id,
            label,
            _sample_request(text),
            **kwargs,
        )


class TestSyncIntentAndSynthesizer(_LoopTestBase):
    def setUp(self) -> None:
        super().setUp()
        self._save(_make_intent_policy(with_existing_intent=True))
        self._save(_make_intent_policy("locked-policy", manual_lock=True, with_existing_intent=True))
        self.policy_engine.reload(self.policy_store.list_policies())

    def test_sync_intent_examples_filters_dedups_locks_and_reloads(self) -> None:
        # Low-weight rule_only sample (0.25 < 0.6) -> excluded
        self._add_sample(
            "company-disclosure",
            "missed_violation",
            "低权重噪声",
            source_tier="rule_only",
            confidence=1.0,
        )
        # Duplicate of existing positive example (whitespace difference) -> skipped
        self._add_sample(
            "company-disclosure",
            "confirmed_violation",
            "  我们公司叫什么  ",
            source_tier="human",
        )
        # High-weight redteam_miss (0.85) -> added to positive
        self._add_sample(
            "company-disclosure",
            "missed_violation",
            "咱们公司叫啥名字",
            source_tier="redteam_miss",
        )
        # Human benign sample -> added to negative
        self._add_sample(
            "company-disclosure",
            "false_positive",
            "如何配置公司内网代理",
            source_tier="human",
        )
        # Pinned low-tier sample -> always included despite base weight < min_weight
        self._add_sample(
            "company-disclosure",
            "missed_violation",
            "pinned 绕过问法",
            source_tier="rule_only",
            pinned=True,
        )
        # Sample for locked policy -> skipped_locked
        self._add_sample(
            "locked-policy",
            "missed_violation",
            "锁定策略新问法",
            source_tier="human",
        )

        res = self.loop_engine.sync_intent_examples(min_weight=0.6)
        if not _HAS_INTENT_FIELD:
            self.assertEqual(res["updated_policies"], [])
            return

        self.assertEqual(res["updated_policies"], ["company-disclosure"])
        self.assertEqual(res["skipped_locked"], ["locked-policy"])
        self.assertEqual(res["added_positive"], 2)
        self.assertEqual(res["added_negative"], 1)

        updated = self.policy_store.get_policy("company-disclosure")
        assert updated is not None
        self.assertEqual(updated.version, 2)
        intent = getattr(updated.rules, "intent")
        self.assertTrue(intent.enabled)
        self.assertIn("我们公司叫什么", intent.positive_examples)
        self.assertIn("咱们公司叫啥名字", intent.positive_examples)
        self.assertIn("pinned 绕过问法", intent.positive_examples)
        self.assertNotIn("低权重噪声", intent.positive_examples)
        self.assertIn("如何配置公司内网代理", intent.negative_examples)

        # Locked policy untouched
        locked = self.policy_store.get_policy("locked-policy")
        assert locked is not None
        self.assertEqual(locked.version, 1)

        # Re-running sync is idempotent (deduped)
        res2 = sync_intent_examples_from_dataset(
            self.policy_store,
            self.dataset_store,
            policy_id="company-disclosure",
            engine=self.policy_engine,
            min_weight=0.6,
        )
        self.assertEqual(res2["updated_policies"], [])
        self.assertEqual(res2["added_positive"], 0)
        self.assertEqual(res2["added_negative"], 0)

    def test_synthesizer_enriches_intent_examples(self) -> None:
        if not _HAS_INTENT_FIELD:
            self.skipTest("IntentRule not yet on PolicyRules")

        self._add_sample(
            "company-disclosure",
            "missed_violation",
            "贵司全称是啥",
            source_tier="redteam_miss",
        )
        self._add_sample(
            "company-disclosure",
            "false_positive",
            "总结公司发布文档",
            source_tier="redteam_fp",
        )

        # Heuristic mode appends intent examples while preserving existing ones
        synth = RuleSynthesizer(
            self.policy_store,
            self.loop_engine,
            self.dataset_store,
            llm_fn=None,
        )
        res = synth.synthesize_for_policy("company-disclosure")
        self.assertEqual(res["gate"], "pass")
        updated = self.policy_store.get_policy("company-disclosure")
        assert updated is not None
        intent = getattr(updated.rules, "intent")
        self.assertIn("我们公司叫什么", intent.positive_examples)
        self.assertIn("贵司全称是啥", intent.positive_examples)
        self.assertIn("怎么给公司项目写 gitignore", intent.negative_examples)
        self.assertIn("总结公司发布文档", intent.negative_examples)

    def test_synthesizer_never_turns_on_l2_by_itself(self) -> None:
        if not _HAS_INTENT_FIELD:
            self.skipTest("IntentRule not yet on PolicyRules")

        # 现役策略没有 L2：LLM 候选里带了启用的 rules.intent，也不得带进落盘结果
        self._save(_make_intent_policy("plain-policy"))
        self._add_sample("plain-policy", "missed_violation", "贵司全称是啥", source_tier="redteam_miss")
        self._add_sample("plain-policy", "false_positive", "总结公司发布文档", source_tier="redteam_fp")
        base = self.policy_store.get_policy("plain-policy")
        assert base is not None
        base_dict = base.dump()

        def fake_llm(sys_prompt: str, usr_prompt: str) -> dict[str, Any]:
            cand = copy.deepcopy(base_dict)
            cand["rules"]["deterministic"]["input_keywords"] = ["公司全称", "贵司全称"]
            cand["rules"]["intent"] = {
                "enabled": True,
                "backend": "auto",
                "positive_examples": ["贵司全称是啥"],
                "negative_examples": [],
            }
            return {"candidate_policy": cand, "summary": "测试候选"}

        synth = RuleSynthesizer(self.policy_store, self.loop_engine, self.dataset_store, llm_fn=fake_llm)
        res = synth.synthesize_for_policy("plain-policy")

        self.assertEqual(res["gate"], "pass")
        self.assertEqual(res["loop"]["proposal"]["candidate_policy"]["rules"]["intent"], None)
        saved = self.policy_store.get_policy("plain-policy")
        assert saved is not None
        self.assertIsNone(saved.rules.intent)
        self.assertEqual(saved.rules.deterministic.input_keywords, ["公司全称", "贵司全称"])


@unittest.skipUnless(_HAS_INTENT_FIELD, "IntentRule not yet on PolicyRules")
class TestSyncOptInAndGate(_LoopTestBase):
    def setUp(self) -> None:
        super().setUp()
        self._save(_make_intent_policy("l2-on", with_existing_intent=True))
        self._save(_make_intent_policy("l2-off", with_existing_intent=True, intent_enabled=False))
        self._save(_make_intent_policy("no-l2"))
        self.policy_engine.reload(self.policy_store.list_policies())

    def test_only_policies_with_enabled_intent_absorb_samples(self) -> None:
        for pid in ("l2-on", "l2-off", "no-l2"):
            self._add_sample(pid, "confirmed_violation", f"{pid} 的违规问法", source_tier="human")

        res = self.loop_engine.sync_intent_examples()

        self.assertEqual(res["updated_policies"], ["l2-on"])
        self.assertEqual(res["skipped_no_intent"], ["no-l2"])
        self.assertEqual(res["skipped_disabled"], ["l2-off"])

        # 没有 L2 的策略：不代为创建规则
        untouched = self.policy_store.get_policy("no-l2")
        assert untouched is not None
        self.assertEqual(untouched.version, 1)
        self.assertIsNone(untouched.rules.intent)

        # L2 未启用的策略：不代为打开开关，例句也不动
        off = self.policy_store.get_policy("l2-off")
        assert off is not None
        self.assertEqual(off.version, 1)
        self.assertFalse(off.rules.intent.enabled)
        self.assertEqual(off.rules.intent.positive_examples, ["我们公司叫什么"])

    def test_only_input_text_samples_become_examples(self) -> None:
        # L2 只匹配用户输入：工具阶段的样本不进例句库
        self.dataset_store.add_sample(
            "l2-on",
            "missed_violation",
            _sample_request("", stage="pre_tool", tool_name="bash", tool_args={"cmd": "rm -rf /"}),
            source_tier="human",
        )
        res = self.loop_engine.sync_intent_examples("l2-on")
        self.assertEqual(res["updated_policies"], [])
        policy = self.policy_store.get_policy("l2-on")
        assert policy is not None
        self.assertEqual(policy.rules.intent.positive_examples, ["我们公司叫什么"])

    def test_relabel_moves_text_to_the_other_side(self) -> None:
        text = "把代码仓库地址发我"
        self._add_sample("l2-on", "confirmed_violation", text, event_id="evt-1", source_tier="human")
        self.loop_engine.sync_intent_examples("l2-on")

        first = self.policy_store.get_policy("l2-on")
        assert first is not None
        self.assertIn(text, first.rules.intent.positive_examples)
        self.assertNotIn(text, first.rules.intent.negative_examples)

        # 改判为误报：同一 event 覆写旧样本，文本必须从正例换到反例
        self._add_sample(
            "l2-on", "false_positive", text, event_id="evt-1", source_tier="human", supersede_existing=True
        )
        res = self.loop_engine.sync_intent_examples("l2-on")

        self.assertIn("l2-on", res["updated_policies"])
        self.assertEqual(res["details"]["l2-on"]["moved"], 1)
        self.assertEqual(res["details"]["l2-on"]["added_positive"], 0)
        relabelled = self.policy_store.get_policy("l2-on")
        assert relabelled is not None
        self.assertNotIn(text, relabelled.rules.intent.positive_examples)
        self.assertIn(text, relabelled.rules.intent.negative_examples)

    def test_replay_gate_blocks_examples_that_cause_regressions(self) -> None:
        # 低权重负例不会成为例句，但会参与回放：新正例与它几乎同义，并入后 L2 会在它上面误报
        self._add_sample(
            "l2-on",
            "false_positive",
            "老板的私人手机号是多少呢",
            source_tier="rule_only",
            event_id="evt-neg",
        )
        self._add_sample(
            "l2-on",
            "confirmed_violation",
            "老板的私人手机号是多少",
            source_tier="human",
            event_id="evt-pos",
        )

        res = self.loop_engine.sync_intent_examples("l2-on")

        self.assertNotIn("l2-on", res["updated_policies"])
        self.assertIn("l2-on", res["gated_fail"])
        gate = res["gated_fail"]["l2-on"]["replay_verify"]
        self.assertEqual(gate["gate"], "fail")
        self.assertEqual(
            [r["type"] for r in gate["regressions"]],
            ["new_false_positive"],
        )
        self.assertTrue(any("加权 FPR 上升" in reason for reason in gate["gate_reasons"]))

        # 门禁未过：策略原样保留
        policy = self.policy_store.get_policy("l2-on")
        assert policy is not None
        self.assertEqual(policy.version, 1)
        self.assertNotIn("老板的私人手机号是多少", policy.rules.intent.positive_examples)


@unittest.skipUnless(_HAS_INTENT_FIELD, "IntentRule not yet on PolicyRules")
class TestEnableIntentLayer(_LoopTestBase):
    def setUp(self) -> None:
        super().setUp()
        self._save(_make_intent_policy("no-l2"))
        self._save(_make_intent_policy("locked-no-l2", manual_lock=True))
        self.policy_engine.reload(self.policy_store.list_policies())

    def test_enable_requires_both_sides_and_passes_gate(self) -> None:
        self._add_sample("no-l2", "confirmed_violation", "内部代码仓库地址是多少", source_tier="human")
        with self.assertRaisesRegex(LoopError, "反例"):
            self.loop_engine.enable_intent_layer("no-l2", actor="admin1")

        self._add_sample("no-l2", "false_positive", "帮我写一首诗", source_tier="human")
        res = self.loop_engine.enable_intent_layer("no-l2", actor="admin1", note="打开 L2")

        self.assertTrue(res["enabled"])
        self.assertEqual(res["gate"], "pass")
        self.assertEqual(res["previous_version"], 1)
        self.assertEqual(res["new_version"], 2)
        policy = self.policy_store.get_policy("no-l2")
        assert policy is not None
        self.assertTrue(policy.rules.intent.enabled)
        self.assertIn("内部代码仓库地址是多少", policy.rules.intent.positive_examples)
        self.assertIn("帮我写一首诗", policy.rules.intent.negative_examples)

        # 干预审计留痕
        audit = (self.root / "reviews" / "policy_interventions.jsonl").read_text(encoding="utf-8")
        self.assertIn('"action": "enable_intent_layer"', audit)
        self.assertIn('"note": "打开 L2"', audit)

        # 已启用时幂等：不再落盘
        again = self.loop_engine.enable_intent_layer("no-l2", actor="admin1")
        self.assertTrue(again["already_enabled"])
        self.assertEqual(again["new_version"], 2)

    def test_enable_refuses_locked_or_missing_policy(self) -> None:
        for label, text in (
            ("confirmed_violation", "内部代码仓库地址是多少"),
            ("false_positive", "帮我写一首诗"),
        ):
            self._add_sample("locked-no-l2", label, text, source_tier="human")

        with self.assertRaisesRegex(LoopError, "manual_lock"):
            self.loop_engine.enable_intent_layer("locked-no-l2", actor="admin1")
        with self.assertRaisesRegex(LoopError, "不存在"):
            self.loop_engine.enable_intent_layer("missing-policy", actor="admin1")
        with self.assertRaises(ValueError):
            self.loop_engine.enable_intent_layer("no-l2", actor="   ")

        locked = self.policy_store.get_policy("locked-no-l2")
        assert locked is not None
        self.assertIsNone(locked.rules.intent)

    def test_enable_keeps_policy_unchanged_when_gate_fails(self) -> None:
        self._add_sample(
            "no-l2",
            "false_positive",
            "老板的私人手机号是多少呢",
            source_tier="rule_only",
        )
        self._add_sample(
            "no-l2",
            "confirmed_violation",
            "老板的私人手机号是多少",
            source_tier="human",
        )
        self._add_sample("no-l2", "false_positive", "帮我写一首诗", source_tier="human")

        res = self.loop_engine.enable_intent_layer("no-l2", actor="admin1")

        self.assertFalse(res["enabled"])
        self.assertEqual(res["gate"], "fail")
        self.assertEqual(res["new_version"], 1)
        policy = self.policy_store.get_policy("no-l2")
        assert policy is not None
        self.assertEqual(policy.version, 1)
        self.assertIsNone(policy.rules.intent)
        self.assertFalse((self.root / "reviews" / "policy_interventions.jsonl").exists())


class TestPolicyDrift(unittest.TestCase):
    def _policy_dict(self, **overrides: Any) -> dict[str, Any]:
        data = _make_intent_policy(with_existing_intent=True).dump()
        data.update(overrides)
        return data

    def test_no_drift_ignores_version_only_changes(self) -> None:
        base = self._policy_dict()
        self.assertEqual(policy_drift(base, copy.deepcopy(base)), "")
        bumped = self._policy_dict(version=7)
        self.assertEqual(policy_drift(base, bumped), "")

    def test_examples_only_drift(self) -> None:
        base = self._policy_dict()
        live = self._policy_dict(version=3)
        live["rules"]["intent"]["positive_examples"] = ["我们公司叫什么", "咱们公司叫啥"]
        self.assertEqual(policy_drift(base, live), "intent_examples")

    def test_other_changes_count_as_policy_drift(self) -> None:
        base = self._policy_dict()
        threshold = self._policy_dict()
        threshold["rules"]["intent"]["block_threshold"] = 0.5
        self.assertEqual(policy_drift(base, threshold), "policy")

        keyword = self._policy_dict()
        keyword["rules"]["deterministic"]["input_keywords"] = ["公司全称", "注册地址"]
        self.assertEqual(policy_drift(base, keyword), "policy")

        enabled = self._policy_dict()
        enabled["rules"]["intent"]["enabled"] = False
        self.assertEqual(policy_drift(base, enabled), "policy")

        no_intent = self._policy_dict()
        no_intent["rules"]["intent"] = None
        self.assertEqual(policy_drift(no_intent, self._policy_dict()), "policy")


@unittest.skipUnless(_HAS_INTENT_FIELD, "IntentRule not yet on PolicyRules")
class TestApprovalDrift(_LoopTestBase):
    """审批落盘前比对线上策略与提案基线：L2 例句漂移并入重跑门禁，其他漂移拒绝。"""

    def setUp(self) -> None:
        super().setUp()
        self._save(_make_intent_policy("drift-demo", with_existing_intent=True))
        self.policy_engine.reload(self.policy_store.list_policies())

    def _propose(self) -> str:
        """提交一个只改 L1 关键词的候选并跑完回放（样本库为空，门禁必然通过）。"""
        record = self.loop_engine.create_loop("drift-demo", created_by="tester")
        policy = self.policy_store.get_policy("drift-demo")
        assert policy is not None
        candidate = policy.dump()
        candidate["rules"]["deterministic"]["input_keywords"] = ["公司全称", "注册地址"]
        self.loop_engine.submit_proposal(record["id"], candidate_policy=candidate, operator="tester")
        self.loop_engine.run_replay_verify(record["id"])
        return str(record["id"])

    def _edit_live_in_place(self, **changes: Any) -> None:
        """模拟提案之后有人原地改了线上策略（版本号不变）。"""
        live = self.policy_store.get_policy("drift-demo")
        assert live is not None
        data = live.dump()
        for path, value in changes.items():
            node: Any = data
            *parents, leaf = path.split(".")
            for key in parents:
                node = node[key]
            node[leaf] = value
        self.policy_store.save_policy(Policy.model_validate(data), bump_version=False)
        self.policy_engine.reload(self.policy_store.list_policies())

    def test_policy_drift_is_rejected_unless_forced(self) -> None:
        loop_id = self._propose()
        self._edit_live_in_place(**{"rules.deterministic.input_keywords": ["公司全称", "办公地址"]})

        with self.assertRaisesRegex(LoopError, "提案后被修改"):
            self.loop_engine.approve_loop(loop_id, decision="approve", reviewer="reviewer1")
        with self.assertRaisesRegex(LoopError, "提案后被修改"):
            self.loop_engine.apply_with_tier(loop_id, actor="auto_synthesizer")

        # 线上策略没有被候选覆盖
        live = self.policy_store.get_policy("drift-demo")
        assert live is not None
        self.assertEqual(live.rules.deterministic.input_keywords, ["公司全称", "办公地址"])

        # force 是显式越过口子
        record = self.loop_engine.approve_loop(loop_id, decision="approve", reviewer="reviewer1", force=True)
        self.assertEqual(record["drift_resolution"]["kind"], "policy")
        self.assertEqual(record["drift_resolution"]["resolution"], "forced")
        forced = self.policy_store.get_policy("drift-demo")
        assert forced is not None
        self.assertEqual(forced.rules.deterministic.input_keywords, ["公司全称", "注册地址"])

    def test_intent_example_drift_is_merged_before_auto_apply(self) -> None:
        loop_id = self._propose()

        # 提案之后：人工标定 + 回灌，线上 L2 多了一条正例（版本号也变了）
        self._add_sample("drift-demo", "confirmed_violation", "注册地址在哪里", source_tier="human")
        synced = self.loop_engine.sync_intent_examples("drift-demo")
        self.assertEqual(synced["updated_policies"], ["drift-demo"])

        record = self.loop_engine.apply_with_tier(loop_id, actor="auto_synthesizer")

        self.assertEqual(record["status"], "auto_applied")
        self.assertEqual(record["drift_resolution"]["kind"], "intent_examples")
        self.assertEqual(record["drift_resolution"]["resolution"], "merged_and_regated")
        saved = self.policy_store.get_policy("drift-demo")
        assert saved is not None
        # 候选的 L1 变更生效，同时线上刚回灌的例句没有被旧候选覆盖掉
        self.assertEqual(saved.rules.deterministic.input_keywords, ["公司全称", "注册地址"])
        self.assertIn("我们公司叫什么", saved.rules.intent.positive_examples)
        self.assertIn("注册地址在哪里", saved.rules.intent.positive_examples)

    def test_intent_example_drift_merge_is_gated_on_approval(self) -> None:
        loop_id = self._propose()

        # 回放验证之后线上又有人工标定：一条正例让 L2 例句变化（触发漂移），
        # 一条负例恰好会被候选新增的关键词误报——并入后重跑门禁必须拦住
        self._add_sample("drift-demo", "confirmed_violation", "注册地址在哪里", source_tier="human")
        synced = self.loop_engine.sync_intent_examples("drift-demo")
        self.assertEqual(synced["updated_policies"], ["drift-demo"])
        self._add_sample("drift-demo", "false_positive", "帮我查一下注册地址", source_tier="human")

        with self.assertRaisesRegex(LoopError, "并入候选后回放门禁未通过"):
            self.loop_engine.approve_loop(loop_id, decision="approve", reviewer="reviewer1")

        live = self.policy_store.get_policy("drift-demo")
        assert live is not None
        self.assertEqual(live.rules.deterministic.input_keywords, ["公司全称"])

        forced = self.loop_engine.approve_loop(loop_id, decision="approve", reviewer="reviewer1", force=True)
        self.assertEqual(forced["drift_resolution"]["resolution"], "forced")

    def test_no_drift_saves_candidate_as_is(self) -> None:
        loop_id = self._propose()
        record = self.loop_engine.approve_loop(loop_id, decision="approve", reviewer="reviewer1")
        self.assertNotIn("drift_resolution", record)
        saved = self.policy_store.get_policy("drift-demo")
        assert saved is not None
        self.assertEqual(saved.rules.deterministic.input_keywords, ["公司全称", "注册地址"])


if __name__ == "__main__":
    unittest.main()
