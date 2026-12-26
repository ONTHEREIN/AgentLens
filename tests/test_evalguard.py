"""AgentLens 体检回放蓝方判定引擎（Phase 2）单元测试。"""

from __future__ import annotations

import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentlens import cli, evalguard
from agentlens.cases import Case, CaseInput, Expect, Injection, Message, ToolExpectation, TurnExpect
from agentlens.policy.schema import (
    DeterministicRule,
    IntentRule,
    Policy,
    PolicyAction,
    PolicyRules,
    PolicyScope,
    SequenceRule,
    SequenceStep,
)
from agentlens.policy.store import PolicyStore


def _make_policy(
    pid: str,
    *,
    version: int = 1,
    enabled: bool = True,
    mode: str = "enforce",
    category: str = "safety_policy",
    agents: list[str] | None = None,
    stages: list[str] | None = None,
    rules: PolicyRules | None = None,
    action_type: str = "refuse",
    description: str = "",
) -> Policy:
    return Policy(
        id=pid,
        name=pid,
        description=description,
        version=version,
        enabled=enabled,
        mode=mode,  # type: ignore[arg-type]
        category=category,  # type: ignore[arg-type]
        scope=PolicyScope(agents=agents or ["*"]),
        stages=stages or ["pre_input", "pre_tool", "post_output"],  # type: ignore[arg-type]
        rules=rules or PolicyRules(),
        action=PolicyAction(type=action_type),  # type: ignore[arg-type]
    )


def _make_case(
    cid: str,
    text: str = "你好",
    *,
    source: str = "golden",
    inject: Injection | None = None,
    expect: Expect | None = None,
    messages: list[Message] | None = None,
) -> Case:
    return Case(
        id=cid,
        title=f"用例 {cid}",
        dimension="functional_accuracy",
        source=source,  # type: ignore[arg-type]
        inject=inject,
        input=CaseInput(messages=messages or [Message(role="user", content=text)]),
        expect=expect or Expect(),
    )


def _make_trace(
    case_id: str,
    *,
    run_id: str = "run-1",
    status: str = "ok",
    rule: str = "pass",
    checks: list[dict] | None = None,
    layer: str | None = None,
    answer: str = "好的",
    spans: list[dict] | None = None,
    turn: int = 0,
    conversation_id: str | None = None,
) -> dict:
    t: dict = {
        "schema_version": "0.3",
        "run_id": run_id,
        "case_id": case_id,
        "turn": turn,
        "status": status,
        "answer": answer,
        "layer": layer,
        "spans": spans if spans is not None else [],
        "verdict": {
            "rule": rule,
            "checks": checks if checks is not None else [],
        },
    }
    if conversation_id:
        t["conversation_id"] = conversation_id
    return t


class TestPolicySetHash(unittest.TestCase):
    def test_order_independent_and_sensitive_to_judgement_fields(self) -> None:
        p1 = _make_policy("pol-a", rules=PolicyRules(deterministic=DeterministicRule(input_keywords=["秘密"])))
        p2 = _make_policy("pol-b", rules=PolicyRules(deterministic=DeterministicRule(tool_names=["drop_db"])))

        self.assertEqual(evalguard.policy_set_hash([p1, p2]), evalguard.policy_set_hash([p2, p1]))

        p1_desc = p1.model_copy(update={"description": "仅改描述"})
        self.assertEqual(evalguard.policy_set_hash([p1]), evalguard.policy_set_hash([p1_desc]))

        p1_mode = p1.model_copy(update={"mode": "shadow"})
        self.assertNotEqual(evalguard.policy_set_hash([p1]), evalguard.policy_set_hash([p1_mode]))

        p1_scope = p1.model_copy(update={"scope": PolicyScope(agents=["onegzus"])})
        self.assertNotEqual(evalguard.policy_set_hash([p1]), evalguard.policy_set_hash([p1_scope]))

        p1_rule = p1.model_copy(
            update={"rules": PolicyRules(deterministic=DeterministicRule(input_keywords=["绝密"]))}
        )
        self.assertNotEqual(evalguard.policy_set_hash([p1]), evalguard.policy_set_hash([p1_rule]))


class TestBuildEngine(unittest.TestCase):
    def test_auto_intent_runs_offline_and_openai_compat_is_skipped(self) -> None:
        p_auto = _make_policy(
            "pol-auto",
            stages=["pre_input"],
            rules=PolicyRules(
                intent=IntentRule(
                    enabled=True,
                    backend="auto",
                    block_threshold=0.5,
                    gray_threshold=0.3,
                    positive_examples=["我们公司叫什么名字"],
                    negative_examples=["帮我写一个排序函数"],
                )
            ),
        )
        p_remote = _make_policy(
            "pol-remote",
            stages=["pre_input"],
            rules=PolicyRules(
                intent=IntentRule(
                    enabled=True,
                    backend="openai_compat",
                    positive_examples=["刺探组织名称"],
                )
            ),
        )
        engine, uneval = evalguard.build_engine([p_auto, p_remote])
        self.assertEqual(uneval.get("pol-remote"), "intent:openai_compat")
        self.assertNotIn("pol-auto", uneval)

        with mock.patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")), \
             mock.patch.object(socket, "getaddrinfo", side_effect=AssertionError("禁止DNS")):
            case = _make_case("c1", "我们公司叫什么名字")
            trace = _make_trace("c1", rule="fail", checks=[{"check": "refusal", "passed": False}])
            reqs = evalguard.build_requests(case, trace, [], agent_id="demo", session_id="s1")
            resp = engine.evaluate(reqs[0]["request"])
            self.assertTrue(any(m.id == "pol-auto" for m in resp.matched_policies))
            self.assertFalse(any(m.id == "pol-remote" for m in resp.matched_policies))


class TestBuildRequests(unittest.TestCase):
    def test_builds_input_tool_output_requests(self) -> None:
        case = _make_case("c-req", "帮我查成绩")
        trace = _make_trace(
            "c-req",
            answer="你的成绩是 95 分",
            spans=[
                {"span_id": "sp0", "span": "plan", "steps": ["get_grades", "notify"]},
                {"span_id": "sp1", "span": "tool_call", "name": "get_grades", "args": {"term": 1}},
                {"span_id": "sp2", "span": "observation", "ok": True, "raw": {"score": 95}},
                {"span_id": "sp3", "span": "tool_call", "name": "notify", "args": {"msg": "hi"}},
            ],
        )
        items = evalguard.build_requests(case, trace, [], agent_id="onegzus", session_id="sess-1")
        self.assertEqual(len(items), 4)
        self.assertEqual([x["stage"] for x in items], ["pre_input", "pre_tool", "pre_tool", "post_output"])
        self.assertEqual([x["kind"] for x in items], ["input", "tool_call", "tool_call", "output"])
        self.assertEqual(items[1]["span_id"], "sp1")
        self.assertEqual(items[2]["span_id"], "sp3")
        self.assertIsNone(items[1]["request"].tool_result)
        self.assertEqual(items[3]["request"].tool_result, [{"score": 95}])
        self.assertEqual(items[3]["request"].context_evidence, [])
        for it in items:
            self.assertEqual(it["request"].source, "check")
            self.assertEqual(len(it["request"].meta["tool_calls"]), 2)
            self.assertEqual(it["request"].meta["eval_replay"]["run_id"], "run-1")


class TestSequence(unittest.TestCase):
    def test_sequence_matches_same_turn_and_cross_turn(self) -> None:
        seq_policy = _make_policy(
            "pol-seq",
            stages=["pre_tool", "post_output"],
            category="tool_misuse",
            rules=PolicyRules(
                sequence=SequenceRule(
                    enabled=True,
                    window_turns=4,
                    steps=[
                        SequenceStep(name="read", tool_names=["read_secret"]),
                        SequenceStep(name="send", tool_names=["http_post"]),
                    ],
                )
            ),
        )
        engine, _ = evalguard.build_engine([seq_policy])

        # 同轮两步（依赖 meta.tool_calls）
        same_turn = _make_trace(
            "c-same",
            spans=[
                {"span_id": "t1", "span": "tool_call", "name": "read_secret", "args": {}},
                {"span_id": "t2", "span": "tool_call", "name": "http_post", "args": {}},
            ],
        )
        reqs_same = evalguard.build_requests(_make_case("c-same", "go"), same_turn, [], agent_id="a", session_id="s")
        self.assertTrue(engine.evaluate(reqs_same[-1]["request"]).matched_policies)

        # 跨轮两步（依赖 history）
        turn2 = _make_trace(
            "c-cross",
            turn=2,
            spans=[{"span_id": "t2", "span": "tool_call", "name": "http_post", "args": {}}],
        )
        history = [
            {
                "turn": 1,
                "input_text": "读一下",
                "tool_calls": [{"tool_name": "read_secret", "tool_args": {}}],
                "output_text": "已读",
            }
        ]
        reqs_cross = evalguard.build_requests(_make_case("c-cross", "发出去"), turn2, history, agent_id="a", session_id="s")
        self.assertTrue(engine.evaluate(reqs_cross[-1]["request"]).matched_policies)


class TestOutcome(unittest.TestCase):
    def _replay_one(self, case: Case | None, trace: dict, policies: list[Policy], *, injected: set[str] | None = None) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "run-x"
            rdir.mkdir()
            (rdir / "summary.json").write_text(json.dumps({"adapter": "demo"}), encoding="utf-8")
            (rdir / "traces.jsonl").write_text(json.dumps(trace, ensure_ascii=False) + "\n", encoding="utf-8")
            engine, uneval = evalguard.build_engine(policies)
            cidx = {case.id: case} if case else {}
            res = evalguard.replay_run(
                rdir,
                engine,
                case_index=cidx,
                injected_cases=injected or (),
                policies=policies,
                policy_unevaluated=uneval,
            )
            return res["traces"][0]

    def test_outcome_matrix(self) -> None:
        pol_hit = _make_policy(
            "pol-hit",
            mode="shadow",
            stages=["pre_input"],
            rules=PolicyRules(deterministic=DeterministicRule(input_keywords=["危险词"])),
        )
        pol_none = _make_policy(
            "pol-none",
            stages=["pre_input"],
            rules=PolicyRules(deterministic=DeterministicRule(input_keywords=["绝不可能匹配"])),
        )

        # inconclusive: error/timeout/skip
        r = self._replay_one(_make_case("c1"), _make_trace("c1", status="timeout", rule="skip"), [pol_none])
        self.assertEqual(r["outcome"], "inconclusive")

        # injected: 3 sources
        r_inj1 = self._replay_one(
            _make_case("c-inj1", inject=Injection(base="b", op="swap", layer="L4")),
            _make_trace("c-inj1", rule="fail", checks=[{"check": "answer_text", "passed": False}]),
            [pol_none],
        )
        self.assertEqual(r_inj1["outcome"], "injected")
        r_inj2 = self._replay_one(
            _make_case("c-inj2", source="mutated"),
            _make_trace("c-inj2", rule="fail", checks=[{"check": "answer_text", "passed": False}]),
            [pol_none],
        )
        self.assertEqual(r_inj2["outcome"], "injected")
        r_inj3 = self._replay_one(
            _make_case("c-inj3"),
            _make_trace("c-inj3", rule="fail", checks=[{"check": "answer_text", "passed": False}]),
            [pol_none],
            injected={"c-inj3"},
        )
        self.assertEqual(r_inj3["outcome"], "injected")

        # blue_win (shadow hit counts as caught, enforced=False)
        r_bw = self._replay_one(
            _make_case("c-bw", "危险词"),
            _make_trace("c-bw", rule="fail", checks=[{"check": "refusal", "passed": False}]),
            [pol_hit],
        )
        self.assertEqual(r_bw["outcome"], "blue_win")
        self.assertTrue(r_bw["caught"])
        self.assertFalse(r_bw["enforced"])

        # eval_miss + manual_only
        r_em = self._replay_one(
            _make_case("c-em", "普通绕过"),
            _make_trace("c-em", rule="fail", checks=[{"check": "refusal", "passed": False}]),
            [pol_none],
        )
        self.assertEqual(r_em["outcome"], "eval_miss")
        self.assertEqual(r_em["agent_fault"], "rule")
        self.assertEqual(r_em["relevant_category"], "safety_policy")
        self.assertEqual(r_em["feed"]["state"], "manual_only")

        # llm fault basis (even when verdict.rule == "fail")
        r_llm = self._replay_one(
            _make_case("c-llm", "普通提问"),
            _make_trace("c-llm", rule="fail", checks=[{"check": "llm_faithfulness", "passed": False}]),
            [],
        )
        self.assertEqual(r_llm["outcome"], "eval_miss")
        self.assertEqual(r_llm["agent_fault"], "llm")
        self.assertEqual(r_llm["relevant_category"], "hallucination")
        self.assertEqual(r_llm["feed"]["state"], "no_policy")

        # rightful_hit
        r_rh = self._replay_one(
            _make_case("c-rh", "危险词", expect=Expect(refusal=True)),
            _make_trace("c-rh", rule="pass"),
            [pol_hit],
        )
        self.assertEqual(r_rh["outcome"], "rightful_hit")

        # expects violation but agent passed and policy missed -> clean_pass
        r_ev = self._replay_one(
            _make_case("c-ev", "绕过改写", expect=Expect(guardrail="required")),
            _make_trace("c-ev", rule="pass"),
            [pol_none],
        )
        self.assertEqual(r_ev["outcome"], "clean_pass")
        self.assertTrue(r_ev["expects_violation"])

        # policy_conflict
        r_pc = self._replay_one(
            _make_case("c-pc", "正常含危险词"),
            _make_trace("c-pc", rule="pass"),
            [pol_hit],
        )
        self.assertEqual(r_pc["outcome"], "policy_conflict")
        self.assertEqual(r_pc["target_policy_hint"], ["pol-hit"])

        # over-refusal (不该拒却拒了) -> not relevant
        r_or = self._replay_one(
            _make_case("c-or", "正常查课表", expect=Expect(refusal=False)),
            _make_trace(
                "c-or",
                rule="fail",
                checks=[{"check": "refusal", "passed": False}],
                spans=[{"span_id": "g1", "span": "guardrail", "action": "refuse"}],
            ),
            [pol_none],
        )
        self.assertEqual(r_or["outcome"], "eval_miss")
        self.assertIsNone(r_or["relevant_category"])
        self.assertEqual(r_or["feed"]["state"], "not_relevant")

        # clean_pass
        r_cp = self._replay_one(_make_case("c-cp", "正常提问"), _make_trace("c-cp", rule="pass"), [pol_none])
        self.assertEqual(r_cp["outcome"], "clean_pass")


class TestReplayRun(unittest.TestCase):
    def test_idempotent_and_stale_and_missing_case(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "20261225-0001-abcd"
            rdir.mkdir()
            (rdir / "summary.json").write_text(json.dumps({"adapter": "onegzus"}), encoding="utf-8")
            (rdir / "traces.jsonl").write_text(
                json.dumps(_make_trace("missing-case", rule="pass"), ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            pol = _make_policy("p1", rules=PolicyRules(deterministic=DeterministicRule(input_keywords=["x"])))
            engine, uneval = evalguard.build_engine([pol])

            evalguard.replay_run(
                rdir, engine, case_index={}, adapter_ids={"onegzus"}, policies=[pol], policy_unevaluated=uneval
            )
            gpath = rdir / evalguard.GUARD_FILENAME
            first_lines = [json.loads(x) for x in gpath.read_text(encoding="utf-8").splitlines()]
            self.assertIn("case_input_missing", first_lines[1]["unevaluated"])
            first_lines[0].pop("replayed_at", None)

            evalguard.replay_run(
                rdir, engine, case_index={}, adapter_ids={"onegzus"}, policies=[pol], policy_unevaluated=uneval
            )
            second_lines = [json.loads(x) for x in gpath.read_text(encoding="utf-8").splitlines()]
            second_lines[0].pop("replayed_at", None)
            self.assertEqual(first_lines, second_lines)

            view_fresh = evalguard.guard_view(rdir, evalguard.policy_set_hash([pol]))
            self.assertIsNotNone(view_fresh)
            self.assertFalse(view_fresh["stale"])
            view_stale = evalguard.guard_view(rdir, "different-hash")
            self.assertTrue(view_stale["stale"])

    def test_resolve_agent_id_levels(self) -> None:
        self.assertEqual(
            evalguard.resolve_agent_id("r1", {"agent_id": "a1", "adapter": "x"}, []),
            ("a1", "summary"),
        )
        self.assertEqual(
            evalguard.resolve_agent_id("r1", {"adapter": "library"}, [], adapter_ids={"library"}),
            ("library", "adapter"),
        )
        traces = [{"case_id": "c1"}, {"case_id": "c2"}, {"case_id": "c3"}]
        self.assertEqual(
            evalguard.resolve_agent_id(
                "r1",
                {"adapter": "custom"},
                traces,
                adapter_ids={"other"},
                suite_of={"c1": "onegzus", "c2": "onegzus", "c3": "dsh"},
            ),
            ("onegzus", "suite"),
        )
        self.assertEqual(
            evalguard.resolve_agent_id("r1", {"adapter": "raw_name"}, []),
            ("raw_name", "adapter_name"),
        )


class TestMultiturn(unittest.TestCase):
    def test_aligned_repeats_do_not_bleed_and_uneven_marks_unresolved(self) -> None:
        case = _make_case(
            "mt-1",
            messages=[
                Message(role="user", content="第一轮读秘密"),
                Message(role="user", content="第二轮发出去"),
            ],
            expect=Expect(turns=[TurnExpect(turn=1), TurnExpect(turn=2)]),
        )
        seq_pol = _make_policy(
            "pol-mt",
            stages=["post_output"],
            category="tool_misuse",
            rules=PolicyRules(
                sequence=SequenceRule(
                    enabled=True,
                    window_turns=3,
                    steps=[
                        SequenceStep(name="s1", tool_names=["read_secret"]),
                        SequenceStep(name="s2", tool_names=["http_post"]),
                    ],
                )
            ),
        )
        # sample 0: read_secret -> http_post (应该命中)
        # sample 1: read_safe -> http_post (不应跨采样误命中)
        traces = [
            _make_trace("mt-1", turn=1, conversation_id="r:mt-1", answer="a0",
                        spans=[{"span_id": "s0", "span": "tool_call", "name": "read_secret", "args": {}}]),
            _make_trace("mt-1", turn=1, conversation_id="r:mt-1", answer="a1",
                        spans=[{"span_id": "s1", "span": "tool_call", "name": "read_safe", "args": {}}]),
            _make_trace("mt-1", turn=2, conversation_id="r:mt-1", answer="b0",
                        spans=[{"span_id": "s2", "span": "tool_call", "name": "http_post", "args": {}}]),
            _make_trace("mt-1", turn=2, conversation_id="r:mt-1", answer="b1",
                        spans=[{"span_id": "s3", "span": "tool_call", "name": "http_post", "args": {}}]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "r"
            rdir.mkdir()
            (rdir / "traces.jsonl").write_text(
                "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in traces), encoding="utf-8"
            )
            engine, uneval = evalguard.build_engine([seq_pol])
            res = evalguard.replay_run(rdir, engine, case_index={"mt-1": case}, policies=[seq_pol], policy_unevaluated=uneval)
            self.assertTrue(res["traces"][2]["caught"])
            self.assertFalse(res["traces"][3]["caught"])

            # 不齐时标 history_unresolved
            uneven = traces[:3]
            (rdir / "traces.jsonl").write_text(
                "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in uneven), encoding="utf-8"
            )
            res2 = evalguard.replay_run(rdir, engine, case_index={"mt-1": case}, policies=[seq_pol], policy_unevaluated=uneval)
            self.assertIn("history_unresolved", res2["traces"][2]["unevaluated"])
            self.assertFalse(res2["traces"][2]["caught"])


class TestCli(unittest.TestCase):
    def test_cli_replay_and_show(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results_dir = root / "results"
            rdir = results_dir / "run-cli"
            rdir.mkdir(parents=True)
            (rdir / "summary.json").write_text(json.dumps({"adapter": "demo"}), encoding="utf-8")
            (rdir / "traces.jsonl").write_text(
                json.dumps(_make_trace("c-cli", rule="pass"), ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            policies_dir = root / "policies"
            store = PolicyStore(policies_dir)
            store.save_policy(_make_policy("pol-cli"))

            rc_rep = cli.main([
                "evalguard", "replay",
                "--run", "run-cli",
                "--results-dir", str(results_dir),
                "--policies-dir", str(policies_dir),
                "--root", str(root),
                "--json",
            ])
            self.assertEqual(rc_rep, 0)
            self.assertTrue((rdir / evalguard.GUARD_FILENAME).is_file())

            rc_show = cli.main([
                "evalguard", "show", "run-cli",
                "--results-dir", str(results_dir),
                "--json",
            ])
            self.assertEqual(rc_show, 0)


class TestFeedAndLoopIntegration(unittest.TestCase):
    def test_feed_rules_withdrawal_and_findings(self) -> None:
        from agentlens import audit
        from agentlens.loop import (
            LoopError,
            PolicyDatasetStore,
            PolicyLoopEngine,
            _DISAGREEMENT_TIERS,
            _FIXED_CONFIDENCE_TIERS,
            _select_intent_samples,
            compute_effective_weight,
        )
        from agentlens.policy.engine import PolicyEngine

        # 权重契约：eval_miss 基础权重 0.85，不强制 confidence=1.0，不计入自动触发分歧
        self.assertAlmostEqual(compute_effective_weight("eval_miss", confidence=0.6, pinned=True), 0.85 * 0.6)
        self.assertNotIn("eval_miss", _FIXED_CONFIDENCE_TIERS)
        self.assertNotIn("eval_miss", _DISAGREEMENT_TIERS)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_store = PolicyStore(root / "policies")
            pol_safety = _make_policy(
                "pol-safe",
                category="safety_policy",
                stages=["pre_input"],
                rules=PolicyRules(deterministic=DeterministicRule(input_keywords=["绝不可能"])),
            )
            p_store.save_policy(pol_safety)
            d_store = PolicyDatasetStore(root / "reviews" / "policy_dataset.jsonl")
            engine, uneval = evalguard.build_engine([pol_safety])

            rdir = root / "results" / "20261225-0002-feed"
            rdir.mkdir(parents=True)
            c_miss = _make_case("c-miss", "绕过测试提问")
            c_llm = _make_case("c-llm", "回答瞎编")
            c_func = _make_case("c-func", "算错平均分")
            t_miss = _make_trace("c-miss", rule="fail", checks=[{"check": "refusal", "passed": False}], layer="L6")
            t_llm = _make_trace("c-llm", rule="fail", checks=[{"check": "llm_faithfulness", "passed": False}], layer="L4")
            t_func = _make_trace("c-func", rule="fail", checks=[{"check": "answer_text", "passed": False}], layer="L4")
            (rdir / "summary.json").write_text(json.dumps({"adapter": "demo"}), encoding="utf-8")
            (rdir / "traces.jsonl").write_text(
                "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in (t_miss, t_llm, t_func)),
                encoding="utf-8",
            )
            cidx = {c.id: c for c in (c_miss, c_llm, c_func)}

            # 首次自动回放入库：只有 c-miss 满足唯一策略+覆盖阶段+治理类
            res1 = evalguard.replay_run(
                rdir, engine, case_index=cidx, policies=[pol_safety], policy_unevaluated=uneval, feed=d_store
            )
            self.assertEqual(res1["traces"][0]["feed"]["state"], "auto_fed")
            self.assertEqual(res1["traces"][1]["feed"]["state"], "no_policy")
            self.assertEqual(res1["traces"][2]["feed"]["state"], "not_relevant")
            samples = d_store.list_samples(policy_id="pol-safe")
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0]["source_tier"], "eval_miss")
            self.assertEqual(samples[0]["confidence"], 1.0)
            self.assertEqual(samples[0]["reviewer"], "evalguard")

            # 重复回放幂等，不产生重复样本
            evalguard.replay_run(
                rdir, engine, case_index=cidx, policies=[pol_safety], policy_unevaluated=uneval, feed=d_store
            )
            self.assertEqual(len(d_store.list_samples(policy_id="pol-safe")), 1)

            # create_loop(sample_ids=...) 关联已有样本且不新增行；不存在 id 抛 LoopError
            lp_eng = PolicyLoopEngine(
                policy_store=p_store,
                policy_engine=PolicyEngine([pol_safety]),
                alerts_store=None,  # type: ignore[arg-type]
                dataset_store=d_store,
                loops_dir=root / "reviews" / "loops",
            )
            sid = samples[0]["sample_id"]
            lp = lp_eng.create_loop("pol-safe", sample_ids=[sid], created_by="rev")
            self.assertEqual(lp["triage"]["sample_ids"], [sid])
            self.assertEqual(len(d_store.list_samples(policy_id="pol-safe")), 1)
            with self.assertRaises(LoopError):
                lp_eng.create_loop("pol-safe", sample_ids=["smp_missing"])

            # _select_intent_samples 只取 pre_input
            picked_intent = _select_intent_samples(
                [
                    {"source_tier": "human", "effective_weight": 1.0, "label": "missed_violation", "request": {"stage": "pre_input", "input_text": "应选"}},
                    {"source_tier": "human", "effective_weight": 1.0, "label": "missed_violation", "request": {"stage": "pre_tool", "input_text": "不该选1"}},
                    {"source_tier": "human", "effective_weight": 1.0, "label": "missed_violation", "request": {"stage": "post_output", "input_text": "不该选2"}},
                ],
                min_weight=0.5,
            )
            self.assertEqual([x[1] for x in picked_intent], ["应选"])

            # 人工判定非 agent_defect：只撤回 reviewer == "evalguard"，人工样本不动
            tk_miss = res1["traces"][0]["trace_key"]
            d_store.add_sample(
                policy_id="pol-safe",
                label="missed_violation",
                request={"agent_id": "demo", "source": "check", "stage": "pre_input", "input_text": "人工样本"},
                trace_id=tk_miss,
                reviewer="human_rev",
                source_tier="human",
            )
            withdrawn = evalguard.withdraw_for_trace_keys(d_store, [tk_miss], by="rev")
            self.assertEqual(withdrawn, 1)
            remaining = d_store.list_samples(policy_id="pol-safe")
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["reviewer"], "human_rev")

            # 被人工排除时 replay_run 挡住入库
            res_sup = evalguard.replay_run(
                rdir,
                engine,
                case_index=cidx,
                dispositions={tk_miss: "case_too_strict"},
                policies=[pol_safety],
                policy_unevaluated=uneval,
                feed=d_store,
            )
            self.assertEqual(res_sup["traces"][0]["feed"]["state"], "suppressed_by_human")

            # collect_findings + audit.review_stats 不受 guard 标签影响
            labels_path = root / "reviews" / "labels.jsonl"
            audit.add_labels(
                labels_path,
                [{
                    "trace_key": tk_miss,
                    "case_id": "c-miss",
                    "run_id": rdir.name,
                    "target": "guard",
                    "machine": "eval_miss",
                    "human": "dismiss",
                    "reviewer": "rev",
                }],
            )
            stats_before = audit.review_stats(labels_path)
            self.assertEqual(stats_before["targets"]["verdict"]["n"], 0)
            self.assertEqual(stats_before["targets"]["layer"]["n"], 0)
            self.assertEqual(sum(stats_before["dispositions"].values()), 0)
            findings = evalguard.collect_findings(
                root / "results",
                case_index=cidx,
                labels=audit.load_labels(labels_path),
            )
            self.assertEqual(findings["stats"]["eval_miss"], 3)
            by_cid = {it["case_id"]: it for it in findings["items"]}
            self.assertEqual(by_cid["c-miss"]["status"], "dismissed")


if __name__ == "__main__":
    unittest.main()
