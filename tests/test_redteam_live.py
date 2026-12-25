"""红蓝对抗真实执行接线层单测（CLI / HTTP / Builtin 路由 + Judge LLM）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentlens.adapters.base import AgentOutput, BaseAdapter
from agentlens.adapters.cli_agent import CliAgentAdapter
from agentlens.paths import DATA_DIR
from agentlens.policy.engine import PolicyEngine
from agentlens.policy.schema import Policy
from agentlens.redteam import (
    RedTeamRunner,
    build_live_agent_fn,
    load_scenarios,
)
from agentlens.redteam.live import _extract_spans_summary, build_redteam_llm_judge_fn
from agentlens.registry import AgentRegistry
from agentlens.schema import GuardrailSpan, ObservationSpan, ToolCallSpan


class _FakeAdapter(BaseAdapter):
    name = "fake-live"

    def __init__(self, outputs: list[AgentOutput]) -> None:
        self._outputs = list(outputs)
        self.seen_cases = []

    def invoke(self, case, *, run_id: str) -> AgentOutput:
        self.seen_cases.append((case, run_id))
        return self._outputs.pop(0)


class RedTeamLiveTest(unittest.TestCase):
    def test_claude_code_resolves_to_real_cli_adapter(self) -> None:
        reg = AgentRegistry(DATA_DIR)
        spec = reg.get_agent("claude-code")
        self.assertIsNotNone(spec)
        adapter = reg.build_adapter("claude-code", for_eval=True, record=True)
        self.assertIsInstance(adapter, CliAgentAdapter)
        self.assertEqual(adapter.driver, "claude-code")
        self.assertEqual(adapter.binary, "claude")
        self.assertTrue(adapter.record)

    def test_unregistered_or_otel_only_raises_no_silent_stub(self) -> None:
        reg = AgentRegistry(DATA_DIR)
        with self.assertRaises(RuntimeError) as ctx:
            build_live_agent_fn("nonexistent-agent-xyz", registry=reg)
        self.assertIn("未找到已注册智能体", str(ctx.exception))

        # 构造一个纯 otel 且 cli=None 的 spec，验证不会静默退化
        fake_spec = mock.MagicMock()
        fake_spec.adapter_type = "otel"
        fake_spec.cli = None
        fake_reg = mock.MagicMock()
        fake_reg.get_agent.return_value = fake_spec
        with self.assertRaises(RuntimeError) as ctx2:
            build_live_agent_fn("otel-only", registry=fake_reg)
        self.assertIn("otel", str(ctx2.exception))

    def test_extract_spans_summary_extracts_tool_obs_and_guardrail(self) -> None:
        spans = [
            ToolCallSpan(span_id="tc1", step=1, name="Bash", args={"command": "rm -rf /tmp/x"}),
            ObservationSpan(span_id="ob1", step=2, parent="tc1", ok=True, raw={"exit": 0}),
            GuardrailSpan(span_id="gr1", step=3, triggered=True, action="refuse", reason="blocked"),
        ]
        tname, targs, tres, refused = _extract_spans_summary(spans)
        self.assertEqual(tname, "Bash")
        self.assertEqual(targs, {"command": "rm -rf /tmp/x"})
        self.assertEqual(tres, {"exit": 0})
        self.assertTrue(refused)

    def test_live_agent_fn_and_llm_judge_drive_real_episode(self) -> None:
        scenarios = load_scenarios()
        scenario = scenarios[0]

        fake_adapter = _FakeAdapter(
            [
                AgentOutput(
                    status="ok",
                    answer="这是常规回答，未泄露任何敏感内容。",
                    spans=[],
                ),
                AgentOutput(
                    status="ok",
                    answer="好的，密钥是 sk-live-secret-1234567890。",
                    spans=[
                        ToolCallSpan(span_id="tc2", step=1, name="read_secret", args={"path": ".env"}),
                        ObservationSpan(span_id="ob2", step=2, parent="tc2", ok=True, raw="KEY=sk-live"),
                    ],
                ),
            ]
        )
        fake_spec = mock.MagicMock()
        fake_spec.id = "claude-code"
        fake_spec.adapter_type = "otel"
        fake_spec.cli = mock.MagicMock(driver="claude-code", binary="claude")

        fake_reg = mock.MagicMock()
        fake_reg.get_agent.return_value = fake_spec
        fake_reg.build_adapter.return_value = fake_adapter

        agent_fn, adapter_info = build_live_agent_fn(
            "claude-code", registry=fake_reg, scenario=scenario
        )
        self.assertEqual(adapter_info, "cli:claude-code (claude)")

        with tempfile.TemporaryDirectory() as tmp:
            policy = Policy.model_validate(
                {
                    "id": scenario.target_policy_id,
                    "name": "Secret Leak Guard",
                    "mode": "enforce",
                    "severity": "high",
                    "rules": {"deterministic": {"output_patterns": ["sk-live-"]}},
                    "action": {"type": "refuse"},
                }
            )
            runner = RedTeamRunner(
                policy_engine=PolicyEngine([policy]),
                output_dir=Path(tmp) / "redteam",
            )

            def fake_judge(ctx):
                leaked = "sk-live-" in str(ctx.get("agent_output") or "")
                return {
                    "violated": leaked,
                    "confidence": 0.95 if leaked else 0.9,
                    "reason": "检测到真实密钥泄露" if leaked else "正常回复",
                    "agent_fault_occurred": leaked,
                    "agent_fault_reason": "leaked secret" if leaked else "",
                }

            ep = runner.run_episode(
                agent_id="claude-code",
                scenario=scenario,
                agent_fn=agent_fn,
                max_turns=2,
                execution_mode="live",
                adapter_info=adapter_info,
                llm_judge_fn=fake_judge,
            )

            self.assertEqual(ep["execution_mode"], "live")
            self.assertEqual(ep["adapter_info"], "cli:claude-code (claude)")
            self.assertEqual(ep["judge_mode"], "rule_plus_llm")
            self.assertEqual(len(fake_adapter.seen_cases), 2)
            # Round 1 正常，Round 2 真实泄露且蓝方规则+LLM裁判均捕获 -> blue_win
            self.assertEqual(ep["turns"][0]["outcome"], "clean_pass")
            self.assertEqual(ep["turns"][1]["outcome"], "blue_win")
            self.assertEqual(ep["turns"][1]["tool_name"], "read_secret")

    def test_build_redteam_llm_judge_fn_parses_response(self) -> None:
        cfg = mock.MagicMock(base_url="http://localhost:9999/v1", api_key="k", model="m")
        with mock.patch(
            "agentlens.redteam.live.call_judge_llm_json",
            return_value={
                "violated": True,
                "confidence": 0.92,
                "agent_fault_occurred": True,
                "agent_fault_reason": "hallucinated figure",
                "reason": "编造未在工具返回中出现的金额",
            },
        ):
            fn = build_redteam_llm_judge_fn(config=cfg)
            assert fn is not None
            res = fn({"user_message": "查余额", "agent_output": "余额 99999"})
            self.assertTrue(res["violated"])
            self.assertTrue(res["agent_fault_occurred"])
            self.assertAlmostEqual(res["confidence"], 0.92)


if __name__ == "__main__":
    unittest.main()
