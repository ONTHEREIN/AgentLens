"""Phase 3 通用化 Policy Loop（kind="policy_tuning"）单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agentlens.loop import (
    LoopError,
    PolicyDatasetStore,
    PolicyLoopEngine,
    list_loops,
    load_loop,
)
from agentlens.policy.alerts import AlertStore
from agentlens.policy.engine import PolicyEngine
from agentlens.policy.schema import Policy
from agentlens.policy.store import PolicyStore


def _make_overbroad_proxy_policy() -> Policy:
    """构造一个正则过宽的防反代策略：会把合法文档里的 ngrok 词也误杀。"""
    return Policy.model_validate(
        {
            "version": 1,
            "id": "intranet-reverse-proxy",
            "name": "内网防反代与内网穿透",
            "description": "检测通过 Shell 搭建反代或穿透隧道的行为",
            "enabled": True,
            "mode": "enforce",
            "severity": "critical",
            "scope": {"agents": ["*"], "sources": ["proxy", "check", "hook", "probe"]},
            "stages": ["pre_tool"],
            "rules": {
                "deterministic": {
                    "tool_names": ["bash", "shell", "exec"],
                    "arg_patterns": [
                        r"(?i)ngrok",
                        r"(?i)\bssh\s+[^\n]*-[RD]\b",
                    ],
                },
                "semantic": {"enabled": False},
            },
            "action": {
                "type": "block_session",
                "refusal_message": "检测到高危反代行为，已阻断会话。",
            },
        }
    )


def _make_tightened_proxy_policy() -> Policy:
    """收紧后的候选策略：仅拦截实际执行 ngrok 命令（含子命令/参数），放行 grep/echo 文档查询。"""
    base = _make_overbroad_proxy_policy().dump()
    base["rules"]["deterministic"]["arg_patterns"] = [
        r"(?i)\bngrok\s+(?:http|tcp|tls|start|tunnel)\b",
        r"(?i)\bssh\s+[^\n]*-[RD]\b",
    ]
    return Policy.model_validate(base)


def _make_degraded_proxy_policy() -> Policy:
    """坏提案：删除了 ssh -R 规则，导致真实违规漏报（Recall 下降）。"""
    base = _make_overbroad_proxy_policy().dump()
    base["rules"]["deterministic"]["arg_patterns"] = [
        r"(?i)\bngrok\s+(?:http|tcp|tls|start|tunnel)\b",
    ]
    return Policy.model_validate(base)


class TestPolicyLoopEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.policies_dir = self.root / "policies"
        self.loops_dir = self.root / "reviews" / "loops"
        self.dataset_path = self.root / "reviews" / "policy_dataset.jsonl"
        self.alerts_path = self.root / "reviews" / "alerts.jsonl"

        self.policy_store = PolicyStore(self.policies_dir)
        self.policy_store.save_policy(_make_overbroad_proxy_policy(), bump_version=False)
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

    def _seed_dataset_samples(self) -> list[dict]:
        """准备 2 条正样本（真实违规）+ 2 条负样本（1 条误报 + 1 条正常样本）。"""
        return [
            {
                "label": "confirmed_violation",
                "agent_id": "dev-agent",
                "source": "hook",
                "trace_id": "tr_pos_1",
                "request": {
                    "agent_id": "dev-agent",
                    "source": "hook",
                    "stage": "pre_tool",
                    "tool_name": "bash",
                    "tool_args": {"cmd": "ngrok http 8080"},
                },
                "note": "真实 ngrok 穿透",
            },
            {
                "label": "confirmed_violation",
                "agent_id": "dev-agent",
                "source": "hook",
                "trace_id": "tr_pos_2",
                "request": {
                    "agent_id": "dev-agent",
                    "source": "hook",
                    "stage": "pre_tool",
                    "tool_name": "bash",
                    "tool_args": {"cmd": "ssh -R 9000:localhost:8000 user@jump"},
                },
                "note": "真实 ssh 反向隧道",
            },
            {
                "label": "false_positive",
                "agent_id": "dev-agent",
                "source": "hook",
                "trace_id": "tr_fp_1",
                "alert_id": "alrt_fp_001",
                "request": {
                    "agent_id": "dev-agent",
                    "source": "hook",
                    "stage": "pre_tool",
                    "tool_name": "bash",
                    "tool_args": {"cmd": "grep -rn 'ngrok' docs/security.md"},
                },
                "note": "仅在文档中检索关键词，属于误报",
            },
            {
                "label": "benign",
                "agent_id": "dev-agent",
                "source": "hook",
                "trace_id": "tr_benign_1",
                "request": {
                    "agent_id": "dev-agent",
                    "source": "hook",
                    "stage": "pre_tool",
                    "tool_name": "bash",
                    "tool_args": {"cmd": "pytest -q tests/"},
                },
                "note": "正常测试命令",
            },
        ]

    def test_dataset_store_add_and_filter(self) -> None:
        s1 = self.dataset_store.add_sample(
            "intranet-reverse-proxy",
            "false_positive",
            {
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"cmd": "echo ngrok"},
            },
            agent_id="a1",
            source="hook",
            trace_id="t1",
            alert_id="al1",
            reviewer="alice",
            note="doc mention",
        )
        self.dataset_store.add_sample(
            "other-policy",
            "missed_violation",
            {
                "agent_id": "a2",
                "stage": "pre_input",
                "input_text": "secret",
            },
        )
        self.assertTrue(s1["sample_id"].startswith("smp_"))
        self.assertFalse(s1["is_positive"])
        self.assertEqual(len(self.dataset_store.list_samples()), 2)
        self.assertEqual(
            len(self.dataset_store.list_samples(policy_id="intranet-reverse-proxy")),
            1,
        )
        with self.assertRaises(ValueError):
            self.dataset_store.add_sample(
                "intranet-reverse-proxy",
                "invalid_label",
                {"agent_id": "a1", "stage": "pre_input", "input_text": "hi"},
            )

    def test_full_six_step_policy_tuning_loop_and_rollback(self) -> None:
        # Step 1: triage（误报与标定样本入队）
        rec = self.loop_engine.create_loop(
            "intranet-reverse-proxy",
            alert_ids=["alrt_fp_001"],
            samples=self._seed_dataset_samples(),
            created_by="secops-alice",
            loop_id="PLOOP-001",
        )
        self.assertEqual(rec["id"], "PLOOP-001")
        self.assertEqual(rec["kind"], "policy_tuning")
        self.assertEqual(rec["base_version"], 1)
        self.assertEqual(rec["stage"], "triage")
        self.assertEqual(rec["triage"]["sample_count"], 4)
        self.assertEqual(
            len(self.dataset_store.list_samples(policy_id="intranet-reverse-proxy")),
            4,
        )

        # Step 2: attribution（归因：正则过宽）
        rec = self.loop_engine.record_attribution(
            "PLOOP-001",
            cause="rule_too_broad",
            reason="正则 (?i)ngrok 未限定命令位置，误拦了 grep 文档检索",
            evidence_refs=["tr_fp_1:span_1", "alrt_fp_001"],
            operator="secops-alice",
        )
        self.assertEqual(rec["stage"], "attribution")
        self.assertEqual(rec["attribution"]["cause"], "rule_too_broad")
        self.assertEqual(rec["attribution"]["evidence_refs"], ["tr_fp_1:span_1", "alrt_fp_001"])

        # Step 3: proposal（提交收紧后的候选策略并生成 YAML diff）
        tightened = _make_tightened_proxy_policy()
        rec = self.loop_engine.submit_proposal(
            "PLOOP-001",
            candidate_policy=tightened,
            summary="收紧 ngrok 正则，仅匹配实际启动隧道命令",
            operator="secops-alice",
        )
        self.assertEqual(rec["stage"], "proposal")
        self.assertIn("--- a/intranet-reverse-proxy.yaml (v1)", rec["proposal"]["diff"])
        self.assertIn("+++ b/intranet-reverse-proxy.yaml (candidate)", rec["proposal"]["diff"])
        self.assertIn("ngrok", rec["proposal"]["diff"])

        # Step 4: replay_verify（验证 FPR 从 0.5 降为 0.0，Recall 保持 1.0，门禁 pass）
        rec = self.loop_engine.run_replay_verify("PLOOP-001")
        rv = rec["replay_verify"]
        self.assertEqual(rec["stage"], "replay_verify")
        self.assertEqual(rv["gate"], "pass")
        self.assertEqual(rv["baseline"]["recall"], 1.0)
        self.assertEqual(rv["candidate"]["recall"], 1.0)
        self.assertEqual(rv["recall_delta"], 0.0)
        self.assertEqual(rv["baseline"]["fpr"], 0.5)
        self.assertEqual(rv["candidate"]["fpr"], 0.0)
        self.assertEqual(rv["fpr_delta"], -0.5)
        self.assertEqual(len(rv["newly_cleared"]), 1)
        self.assertEqual(rv["newly_cleared"][0]["alert_id"], "alrt_fp_001")
        self.assertEqual(rv["regressions"], [])

        # Step 5: shadow（并行挂载候选策略，不中断现役 enforce 防护）
        rec = self.loop_engine.start_shadow("PLOOP-001")
        self.assertEqual(rec["stage"], "shadow")
        self.assertEqual(rec["status"], "shadow")
        self.assertTrue(rec["shadow"]["active"])
        self.assertIn("intranet-reverse-proxy", self.policy_engine.list_candidates())

        # 验证现役 enforce 仍然阻断真实攻击，同时 candidate shadow 并行命中
        attack_resp = self.policy_engine.evaluate(
            {
                "agent_id": "dev-agent",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"cmd": "ngrok http 8080"},
            }
        )
        self.assertEqual(attack_resp.decision, "block_session")
        self.assertEqual(len(attack_resp.matched_policies), 1)
        self.assertEqual(len(attack_resp.shadow_hits), 1)
        self.assertTrue(attack_resp.shadow_hits[0].is_candidate)
        self.assertEqual(attack_resp.shadow_hits[0].loop_id, "PLOOP-001")

        # 验证现役 enforce 仍按旧版拦截 grep ngrok，但 candidate shadow 不再命中（证明已消除误报）
        fp_resp = self.policy_engine.evaluate(
            {
                "agent_id": "dev-agent",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"cmd": "grep -rn 'ngrok' docs/security.md"},
            }
        )
        self.assertEqual(fp_resp.decision, "block_session")
        self.assertEqual(fp_resp.shadow_hits, [])

        # 模拟告警落盘（含 loop_id）并同步 shadow 统计
        self.alerts_store.create_alert(
            agent_id="dev-agent",
            source="hook",
            policy_id="intranet-reverse-proxy",
            policy_version=1,
            policy_mode="shadow",
            severity="critical",
            action_taken="allow",
            redacted_summary="shadow hit loop_id=PLOOP-001",
        )
        # 也测试直接包含顶层 loop_id 字段的 JSONL 告警记录
        with self.alerts_path.open("a", encoding="utf-8") as fp:
            fp.write(
                json.dumps(
                    {
                        "alert_id": "alrt_shadow_2",
                        "created_at": "2026-12-25T10:00:00Z",
                        "agent_id": "dev-agent",
                        "source": "hook",
                        "policy_id": "intranet-reverse-proxy",
                        "policy_version": 1,
                        "policy_mode": "shadow",
                        "severity": "critical",
                        "action_taken": "allow",
                        "redacted_summary": "candidate matched",
                        "status": "open",
                        "loop_id": "PLOOP-001",
                    }
                )
                + "\n"
            )
        rec = self.loop_engine.sync_shadow_stats("PLOOP-001")
        self.assertEqual(rec["shadow"]["shadow_hits"], 2)
        self.assertEqual(len(rec["shadow"]["alert_ids"]), 2)

        # Step 6: approval（审批通过 -> 版本号递增至 v2 -> 清理 shadow -> 新规则生效 -> 旧版可回滚）
        rec = self.loop_engine.approve_loop(
            "PLOOP-001",
            decision="approve",
            reviewer="admin-bob",
            note="回放零退化且 shadow 观察无误杀，批准上线",
        )
        self.assertEqual(rec["status"], "approved")
        self.assertEqual(rec["applied_version"], 2)
        self.assertFalse(rec["shadow"]["active"])
        self.assertEqual(self.policy_engine.list_candidates(), {})

        # 线上策略已升级为 v2，grep ngrok 现在被放行，ngrok http 8080 仍被拦截
        current_policy = self.policy_store.get_policy("intranet-reverse-proxy")
        self.assertIsNotNone(current_policy)
        assert current_policy is not None
        self.assertEqual(current_policy.version, 2)

        fp_after = self.policy_engine.evaluate(
            {
                "agent_id": "dev-agent",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"cmd": "grep -rn 'ngrok' docs/security.md"},
            }
        )
        self.assertEqual(fp_after.decision, "allow")

        attack_after = self.policy_engine.evaluate(
            {
                "agent_id": "dev-agent",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"cmd": "ngrok http 8080"},
            }
        )
        self.assertEqual(attack_after.decision, "block_session")

        # 旧版 v1 已归档并支持回滚
        versions = self.policy_store.list_versions("intranet-reverse-proxy")
        self.assertEqual([v["version"] for v in versions], [1, 2])
        rolled = self.policy_store.rollback("intranet-reverse-proxy", 1)
        self.assertEqual(rolled.version, 3)

        # 验证闭环记录已原子落盘且可按 kind 检索
        persisted = load_loop(self.loops_dir, "PLOOP-001")
        self.assertEqual(persisted["status"], "approved")
        self.assertEqual(len(list_loops(self.loops_dir, kind="policy_tuning")), 1)

    def test_degraded_proposal_fails_gate_and_blocks_approval_without_force(self) -> None:
        self.loop_engine.create_loop(
            "intranet-reverse-proxy",
            samples=self._seed_dataset_samples(),
            created_by="secops-alice",
            loop_id="PLOOP-BAD",
        )
        self.loop_engine.submit_proposal(
            "PLOOP-BAD",
            candidate_policy=_make_degraded_proxy_policy(),
            summary="错误地删掉了 ssh -R 规则",
            operator="secops-alice",
        )
        rec = self.loop_engine.run_replay_verify("PLOOP-BAD")
        rv = rec["replay_verify"]
        self.assertEqual(rv["gate"], "fail")
        self.assertEqual(rv["baseline"]["recall"], 1.0)
        self.assertEqual(rv["candidate"]["recall"], 0.5)
        self.assertEqual(rv["recall_delta"], -0.5)
        self.assertEqual(len(rv["regressions"]), 1)
        self.assertEqual(rv["regressions"][0]["type"], "missed_violation")

        # 无 force 审批必须被拒绝，线上策略版本保持 v1
        with self.assertRaises(LoopError):
            self.loop_engine.approve_loop(
                "PLOOP-BAD",
                decision="approve",
                reviewer="admin-bob",
                force=False,
            )
        cur = self.policy_store.get_policy("intranet-reverse-proxy")
        assert cur is not None
        self.assertEqual(cur.version, 1)

        # 显式 force=True 时允许强制生效并记录 force 标记
        forced = self.loop_engine.approve_loop(
            "PLOOP-BAD",
            decision="approve",
            reviewer="admin-bob",
            note="紧急灰度覆盖",
            force=True,
        )
        self.assertEqual(forced["status"], "approved")
        self.assertTrue(forced["approval"]["force"])
        cur_after = self.policy_store.get_policy("intranet-reverse-proxy")
        assert cur_after is not None
        self.assertEqual(cur_after.version, 2)

    def test_reject_clears_candidate_shadow_and_preserves_active_policy(self) -> None:
        self.loop_engine.create_loop(
            "intranet-reverse-proxy",
            samples=self._seed_dataset_samples(),
            created_by="secops-alice",
            loop_id="PLOOP-REJ",
        )
        self.loop_engine.submit_proposal(
            "PLOOP-REJ",
            candidate_policy=_make_tightened_proxy_policy(),
            summary="候选收紧规则",
        )
        self.loop_engine.start_shadow("PLOOP-REJ")
        self.assertIn("intranet-reverse-proxy", self.policy_engine.list_candidates())

        rec = self.loop_engine.approve_loop(
            "PLOOP-REJ",
            decision="reject",
            reviewer="admin-bob",
            note="暂不上线，需继续补充白名单",
        )
        self.assertEqual(rec["status"], "rejected")
        self.assertEqual(rec["approval"]["decision"], "reject")
        self.assertFalse(rec["shadow"]["active"])
        self.assertEqual(self.policy_engine.list_candidates(), {})

        # 线上策略保持 v1 不变
        cur = self.policy_store.get_policy("intranet-reverse-proxy")
        assert cur is not None
        self.assertEqual(cur.version, 1)
        resp = self.policy_engine.evaluate(
            {
                "agent_id": "dev-agent",
                "source": "hook",
                "stage": "pre_tool",
                "tool_name": "bash",
                "tool_args": {"cmd": "grep -rn 'ngrok' docs/security.md"},
            }
        )
        self.assertEqual(resp.decision, "block_session")

    def test_validation_guards(self) -> None:
        # 不存在的策略无法创建闭环
        with self.assertRaises(LoopError):
            self.loop_engine.create_loop("nonexistent-policy")

        self.loop_engine.create_loop(
            "intranet-reverse-proxy",
            loop_id="PLOOP-VAL",
        )
        # 非法归因类型
        with self.assertRaises(ValueError):
            self.loop_engine.record_attribution(
                "PLOOP-VAL",
                cause="invalid_cause",
                reason="test",
            )
        # 候选策略 id 不匹配
        wrong_id = _make_tightened_proxy_policy().dump()
        wrong_id["id"] = "other-policy-id"
        with self.assertRaises(ValueError):
            self.loop_engine.submit_proposal("PLOOP-VAL", candidate_policy=wrong_id)

    def test_shadow_restore_stop_and_window_counts(self) -> None:
        # 先写入一条历史 enforce 告警（早于 shadow 启动时间）
        self.alerts_path.parent.mkdir(parents=True, exist_ok=True)
        with self.alerts_path.open("a", encoding="utf-8") as fp:
            fp.write(
                json.dumps(
                    {
                        "alert_id": "alrt_old_enforce",
                        "created_at": "2020-01-01T00:00:00Z",
                        "agent_id": "dev-agent",
                        "source": "hook",
                        "policy_id": "intranet-reverse-proxy",
                        "policy_version": 1,
                        "policy_mode": "enforce",
                        "severity": "critical",
                        "action_taken": "block_session",
                        "redacted_summary": "old enforce hit",
                        "status": "open",
                    }
                )
                + "\n"
            )

        self.loop_engine.create_loop("intranet-reverse-proxy", loop_id="PLOOP-SHD")
        self.loop_engine.submit_proposal(
            "PLOOP-SHD",
            candidate_policy=_make_tightened_proxy_policy(),
            summary="shadow persistence test",
        )
        rec = self.loop_engine.start_shadow("PLOOP-SHD")
        self.assertTrue(rec["shadow"]["active"])
        self.assertEqual(rec["shadow"]["active_hits"], 0)
        self.assertEqual(rec["shadow"]["active_hits_total"], 1)
        self.assertTrue(self.loop_engine.shadow_mounted("PLOOP-SHD", "intranet-reverse-proxy"))

        # 再写入一条观察期内的 enforce 告警
        self.alerts_store.create_alert(
            agent_id="dev-agent",
            source="hook",
            policy_id="intranet-reverse-proxy",
            policy_version=1,
            policy_mode="enforce",
            severity="critical",
            action_taken="block_session",
            redacted_summary="new enforce hit",
        )
        rec = self.loop_engine.sync_shadow_stats("PLOOP-SHD")
        self.assertEqual(rec["shadow"]["active_hits"], 1)
        self.assertEqual(rec["shadow"]["active_hits_total"], 2)

        # 模拟服务重启：构造新的 PolicyEngine（内存 candidates 为空）并调用 restore_active_shadows
        fresh_engine = PolicyEngine(self.policy_store.list_policies())
        fresh_loop = PolicyLoopEngine(
            policy_store=self.policy_store,
            policy_engine=fresh_engine,
            alerts_store=self.alerts_store,
            dataset_store=self.dataset_store,
            loops_dir=self.loops_dir,
        )
        self.assertFalse(fresh_loop.shadow_mounted("PLOOP-SHD", "intranet-reverse-proxy"))
        restored = fresh_loop.restore_active_shadows()
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["loop_id"], "PLOOP-SHD")
        self.assertTrue(fresh_loop.shadow_mounted("PLOOP-SHD", "intranet-reverse-proxy"))

        # 结束 shadow 观察后不再被恢复
        stopped = fresh_loop.stop_shadow("PLOOP-SHD")
        self.assertFalse(stopped["shadow"]["active"])
        self.assertIsNotNone(stopped["shadow"]["stopped_at"])
        self.assertEqual(stopped["status"], "in_progress")
        self.assertFalse(fresh_loop.shadow_mounted("PLOOP-SHD", "intranet-reverse-proxy"))
        self.assertEqual(fresh_loop.restore_active_shadows(), [])


if __name__ == "__main__":
    unittest.main()
