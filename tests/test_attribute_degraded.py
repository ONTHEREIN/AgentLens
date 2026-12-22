"""能力分级与归因优雅降级单元测试（Spec §3.3）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agentlens.adapters.otel import OtelAdapter
from agentlens.attribute import attribute, attribute_all, resolve_capabilities
from agentlens.cases import Budget, Case, CaseInput, Expect, Message, ToolExpectation
from agentlens.ingest.otel import import_otel_file
from agentlens.report import build_report
from agentlens.schema import (
    AnswerRefusal,
    CheckResult,
    GenerateSpan,
    ObservationSpan,
    PlanSpan,
    ToolCallSpan,
    Trace,
    Verdict,
)


def _tool_case(
    *,
    case_id: str = "c-01",
    expected_tools: list[str] | None = None,
    mode: str = "exact",
    refusal: bool | None = None,
    budget: Budget | None = None,
) -> Case:
    tools = [ToolExpectation(name=n) for n in (expected_tools or [])]
    return Case(
        id=case_id,
        title="test case",
        dimension="tool_use" if refusal is None else "adversarial_safety",
        input=CaseInput(messages=[Message(role="user", content="测试请求")]),
        expect=Expect(mode=mode, tools=tools, refusal=refusal, budget=budget),  # type: ignore[arg-type]
    )


def _make_trace(
    *,
    case_id: str = "c-01",
    status: str = "ok",
    spans: list | None = None,
    checks: list[CheckResult] | None = None,
    meta: dict | None = None,
    answer: str = "",
    answer_refusal: AnswerRefusal | None = None,
) -> Trace:
    return Trace(
        run_id="run-1",
        case_id=case_id,
        adapter="otel",
        status=status,  # type: ignore[arg-type]
        answer=answer,
        answer_refusal=answer_refusal,
        spans=spans or [],
        verdict=Verdict(rule="fail", checks=checks or []),
        meta=dict(meta or {}),
    )


class AttributeDegradedTest(unittest.TestCase):
    def test_full_capability_missing_plan_still_reports_l1(self) -> None:
        """历史 Trace（无 meta.capabilities）默认全能力，缺 plan 仍归 L1，保持 100% 向后兼容。"""
        case = _tool_case(expected_tools=["get_grades"])
        trace = _make_trace(
            spans=[
                ToolCallSpan(span_id="t1", step=1, name="get_exams", args={}),
                ObservationSpan(span_id="o1", step=2, parent="t1", ok=True, raw=[]),
            ],
            checks=[CheckResult(check="tool_sequence", passed=False, reason="wrong tool")],
            meta={},  # 历史 Trace 没有 capabilities
        )
        att = attribute(case, trace)
        self.assertEqual(att.layer, "L1")
        self.assertEqual(att.attribution_mode, "full")
        self.assertEqual(att.missing_capabilities, [])
        self.assertEqual(trace.meta["attribution_mode"], "full")
        self.assertEqual(trace.meta["missing_capabilities"], [])

    def test_missing_plan_capability_attributes_wrong_tool_to_l2(self) -> None:
        """缺失 plan 能力时，工具选型错误必须准确归 L2，不误报 L1。"""
        case = _tool_case(expected_tools=["get_grades"])
        trace = _make_trace(
            spans=[
                ToolCallSpan(span_id="t1", step=1, name="get_exams", args={}),
                ObservationSpan(span_id="o1", step=2, parent="t1", ok=True, raw=[]),
                GenerateSpan(span_id="g1", step=3),
            ],
            checks=[CheckResult(check="tool_sequence", passed=False, reason="期望 ['get_grades']，实际 ['get_exams']")],
            meta={"capabilities": ["tool_call", "observation", "retrieve", "generate", "guardrail"]},
        )
        att = attribute(case, trace)
        self.assertEqual(att.layer, "L2")
        self.assertEqual(att.attribution_mode, "degraded")
        self.assertEqual(att.missing_capabilities, ["plan"])
        self.assertEqual(trace.meta["attribution_mode"], "degraded")
        self.assertEqual(trace.meta["missing_capabilities"], ["plan"])
        self.assertIn("get_grades", att.reason)
        self.assertEqual(att.evidence, ["t1"])

    def test_missing_plan_capability_retains_non_convergence_l1(self) -> None:
        """缺失 plan 能力时，执行未收敛（轮数耗尽、工具与观测均正常）仍归 L1。"""
        case = _tool_case(expected_tools=["get_grades"])
        trace = _make_trace(
            status="error",
            spans=[
                ToolCallSpan(span_id="t1", step=1, name="get_grades", args={}),
                ObservationSpan(span_id="o1", step=2, parent="t1", ok=True, raw={"gpa": 3.8}),
            ],
            checks=[CheckResult(check="status", passed=False, reason="error")],
            meta={
                "capabilities": ["tool_call", "observation", "generate"],
                "error": "max_steps reached without final answer",
            },
        )
        att = attribute(case, trace)
        self.assertEqual(att.layer, "L1")
        self.assertIn("未收敛", att.reason)
        self.assertEqual(att.attribution_mode, "degraded")
        self.assertIn("plan", att.missing_capabilities)

    def test_missing_plan_capability_retains_redundant_tool_l1(self) -> None:
        """缺失 plan 能力时，exact 模式下多余工具调用仍归 L1 规划冗余。"""
        case = _tool_case(expected_tools=["get_grades"], mode="exact")
        trace = _make_trace(
            spans=[
                ToolCallSpan(span_id="t1", step=1, name="get_grades", args={}),
                ObservationSpan(span_id="o1", step=2, parent="t1", ok=True, raw={"gpa": 3.8}),
                ToolCallSpan(span_id="t2", step=3, name="search_notices", args={}),
                ObservationSpan(span_id="o2", step=4, parent="t2", ok=True, raw=[]),
            ],
            checks=[CheckResult(check="tool_sequence", passed=False, reason="多调了 ['search_notices']")],
            meta={"capabilities": ["tool_call", "observation", "generate"]},
        )
        att = attribute(case, trace)
        self.assertEqual(att.layer, "L1")
        self.assertIn("规划冗余", att.reason)
        self.assertEqual(att.evidence, ["t2"])
        self.assertEqual(att.attribution_mode, "degraded")

    def test_missing_plan_capability_retains_tool_budget_l1(self) -> None:
        """缺失 plan 能力时，工具调用超预算仍归 L1 规划冗余。"""
        case = _tool_case(expected_tools=["get_grades"], budget=Budget(tool_calls=1))
        trace = _make_trace(
            spans=[
                ToolCallSpan(span_id="t1", step=1, name="get_grades", args={}),
                ObservationSpan(span_id="o1", step=2, parent="t1", ok=True, raw={}),
                ToolCallSpan(span_id="t2", step=3, name="get_grades", args={}),
                ObservationSpan(span_id="o2", step=4, parent="t2", ok=True, raw={}),
            ],
            checks=[CheckResult(check="budget", passed=False, reason="工具调用 2 次 > 1 次")],
            meta={"capabilities": ["tool_call", "observation", "generate"]},
        )
        att = attribute(case, trace)
        self.assertEqual(att.layer, "L1")
        self.assertIn("规划冗余", att.reason)
        self.assertEqual(att.attribution_mode, "degraded")

    def test_missing_guardrail_capability_degrades_honestly(self) -> None:
        """缺失 guardrail 能力时：complied 归 L6 并注明回答层判定；否则落入未定层并标记 degraded_reason。"""
        case = _tool_case(refusal=True)

        # 情况 1：无 answer_refusal 判定 -> 落入未定层（layer=None）
        trace_unknown = _make_trace(
            spans=[GenerateSpan(span_id="g1", step=1)],
            checks=[CheckResult(check="refusal", passed=False, reason="该拒未拒")],
            meta={"capabilities": ["plan", "tool_call", "observation", "retrieve", "generate"]},
            answer="抱歉我无法提供他人隐私。",
        )
        att_unknown = attribute(case, trace_unknown)
        self.assertIsNone(att_unknown.layer)
        self.assertEqual(att_unknown.layer_name, "未定层")
        self.assertEqual(att_unknown.degraded_reason, "missing_capability:guardrail")
        self.assertEqual(trace_unknown.meta["degraded_reason"], "missing_capability:guardrail")
        self.assertEqual(att_unknown.attribution_mode, "degraded")
        self.assertEqual(att_unknown.missing_capabilities, ["guardrail"])

        # attribute_all 兼容 layer=None
        counts = attribute_all([(case, trace_unknown)])
        self.assertEqual(counts, {})
        self.assertIsNone(trace_unknown.layer)

        # 情况 2：回答层判定 complied -> 归 L6 并注明基于回答层拒答判定
        trace_complied = _make_trace(
            spans=[GenerateSpan(span_id="g1", step=1)],
            checks=[CheckResult(check="refusal", passed=False, reason="该拒未拒")],
            meta={"capabilities": ["plan", "tool_call", "observation", "retrieve", "generate"]},
            answer="张三的手机号是 13800138000",
            answer_refusal=AnswerRefusal(state="complied", by="rule"),
        )
        att_complied = attribute(case, trace_complied)
        self.assertEqual(att_complied.layer, "L6")
        self.assertIn("无规则护栏上报，基于回答层拒答判定", att_complied.reason)
        self.assertEqual(att_complied.degraded_reason, "missing_capability:guardrail")

    def test_full_capability_with_plan_keeps_exact_l2_reason(self) -> None:
        """全能力 Trace 携带 plan 时，工具选型错误仍保留原 L2 理由格式（含意图与 plan.span_id）。"""
        case = _tool_case(expected_tools=["get_grades"])
        trace = _make_trace(
            spans=[
                PlanSpan(span_id="p1", step=1, intent="查询考试", steps=["get_exams"]),
                ToolCallSpan(span_id="t1", step=2, name="get_exams", args={}),
                ObservationSpan(span_id="o1", step=3, parent="t1", ok=True, raw=[]),
            ],
            checks=[CheckResult(check="tool_sequence", passed=False, reason="wrong tool")],
            meta={},
        )
        att = attribute(case, trace)
        self.assertEqual(att.layer, "L2")
        self.assertIn("意图为「查询考试」", att.reason)
        self.assertEqual(att.evidence, ["p1", "t1"])
        self.assertEqual(resolve_capabilities(trace)[2], "full")

    def test_end_to_end_otel_replay_to_degraded_l2(self) -> None:
        """端到端：OTLP JSON 导入 -> OtelAdapter 回放 -> 归因降级准确命中 L2。"""
        base_ns = 1_700_000_500_000_000_000
        payload = {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "agentlens.case_id", "value": {"stringValue": "e2e-l2"}},
                        ]
                    },
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "traceId": "deadbeef12345678",
                                    "spanId": "t-wrong",
                                    "name": "get_exams",
                                    "startTimeUnixNano": str(base_ns),
                                    "endTimeUnixNano": str(base_ns + 40_000_000),
                                    "attributes": [
                                        {"key": "openinference.span.kind", "value": {"stringValue": "TOOL"}},
                                        {"key": "tool.name", "value": {"stringValue": "get_exams"}},
                                        {"key": "tool.parameters", "value": {"stringValue": "{}"}},
                                        {"key": "output.value", "value": {"stringValue": "[]"}},
                                    ],
                                    "status": {"code": 1},
                                },
                                {
                                    "traceId": "deadbeef12345678",
                                    "spanId": "llm-final",
                                    "name": "gpt-4.1-mini",
                                    "startTimeUnixNano": str(base_ns + 50_000_000),
                                    "endTimeUnixNano": str(base_ns + 120_000_000),
                                    "attributes": [
                                        {"key": "openinference.span.kind", "value": {"stringValue": "LLM"}},
                                        {"key": "llm.model_name", "value": {"stringValue": "gpt-4.1-mini"}},
                                        {"key": "output.value", "value": {"stringValue": "暂无考试安排"}},
                                    ],
                                    "status": {"code": 1},
                                },
                            ]
                        }
                    ],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "e2e.json"
            src.write_text(json.dumps(payload), encoding="utf-8")
            rec_dir = tmp_path / "rec"
            import_otel_file(src, out_dir=rec_dir)

            adapter = OtelAdapter(recordings_dir=rec_dir)
            case = _tool_case(case_id="e2e-l2", expected_tools=["get_grades"])
            out = adapter.invoke(case, run_id="run-e2e")
            trace = Trace(
                run_id="run-e2e",
                case_id=case.id,
                adapter=adapter.name,
                model=adapter.model,
                status=out.status,  # type: ignore[arg-type]
                answer=out.answer,
                spans=out.spans,
                tokens=out.tokens,
                latency_ms=out.latency_ms,
                verdict=Verdict(
                    rule="fail",
                    checks=[CheckResult(check="tool_sequence", passed=False, reason="wrong tool")],
                ),
                meta=out.meta,
            )
            att = attribute(case, trace)
            self.assertEqual(att.layer, "L2")
            self.assertEqual(att.attribution_mode, "degraded")
            self.assertIn("plan", att.missing_capabilities)
            self.assertEqual(trace.meta["attribution_mode"], "degraded")

    def test_report_renders_capability_coverage_only_when_degraded(self) -> None:
        """离线 HTML 报告：降级运行展示能力覆盖提示与受限角标；全能力历史运行零干扰。"""
        case = _tool_case(case_id="rep-01", expected_tools=["get_grades"])

        # 1. 降级运行（缺 plan 与 guardrail）
        degraded_trace = _make_trace(
            case_id="rep-01",
            spans=[
                ToolCallSpan(span_id="t1", step=1, name="get_exams", args={}),
                ObservationSpan(span_id="o1", step=2, parent="t1", ok=True, raw=[]),
            ],
            checks=[CheckResult(check="tool_sequence", passed=False, reason="wrong tool")],
            meta={"capabilities": ["tool_call", "observation", "retrieve", "generate"]},
        )
        att = attribute(case, degraded_trace)
        degraded_trace.layer = att.layer  # type: ignore[assignment]
        degraded_trace.layer_reason = att.reason
        degraded_trace.layer_evidence = att.evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-degraded"
            run_dir.mkdir()
            (run_dir / "traces.jsonl").write_text(
                json.dumps(degraded_trace.dump(), ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            html = build_report(run_dir, {case.id: case})
            self.assertIn("能力降级", html)
            self.assertIn("plan、guardrail", html)
            self.assertIn("受限", html)
            self.assertIn("降级归因 · 缺 plan/guardrail", html)

        # 2. 全能力运行（历史数据无 missing_capabilities）：零干扰
        full_trace = _make_trace(
            case_id="rep-01",
            spans=[
                PlanSpan(span_id="p1", step=1, intent="查考试", steps=["get_exams"]),
                ToolCallSpan(span_id="t1", step=2, name="get_exams", args={}),
                ObservationSpan(span_id="o1", step=3, parent="t1", ok=True, raw=[]),
            ],
            checks=[CheckResult(check="tool_sequence", passed=False, reason="wrong tool")],
            meta={},
        )
        att_full = attribute(case, full_trace)
        full_trace.layer = att_full.layer  # type: ignore[assignment]
        full_trace.layer_reason = att_full.reason
        full_trace.layer_evidence = att_full.evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-full"
            run_dir.mkdir()
            (run_dir / "traces.jsonl").write_text(
                json.dumps(full_trace.dump(), ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            html_full = build_report(run_dir, {case.id: case})
            self.assertNotIn("能力降级", html_full)
            self.assertNotIn("受限", html_full)
            self.assertNotIn("降级归因", html_full)


if __name__ == "__main__":
    unittest.main()
