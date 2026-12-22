"""OTel / OpenInference / GenAI SemConv 转换层、OtelAdapter 与本地 HTTP 接收器单元测试。"""

from __future__ import annotations

import gzip
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from agentlens.adapters.base import ALL_CAPABILITIES, BaseAdapter
from agentlens.adapters.otel import OtelAdapter
from agentlens.cases import Case, CaseInput, Expect, Message, ToolExpectation
from agentlens.ingest.otel import (
    RECORDING_FORMAT,
    build_recording,
    create_otel_server,
    import_otel_file,
    translate_otlp,
)
from agentlens.schema import (
    GenerateSpan,
    GuardrailSpan,
    ObservationSpan,
    PlanSpan,
    RetrieveSpan,
    ToolCallSpan,
    Trace,
)


def _kv(key: str, value: object) -> dict:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _openinference_payload(case_id: str = "otel-oi-01") -> dict:
    """标准 OpenInference OTLP JSON Fixture（含 CHAIN / RETRIEVER / LLM / TOOL / GUARDRAIL）。"""
    base_ns = 1_700_000_000_000_000_000
    ms = 1_000_000
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _kv("service.name", "langgraph-agent"),
                        _kv("agentlens.case_id", case_id),
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "openinference.instrumentation.langchain"},
                        "spans": [
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "chain-root",
                                "name": "AgentExecutor",
                                "startTimeUnixNano": str(base_ns),
                                "endTimeUnixNano": str(base_ns + 500 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "CHAIN"),
                                    _kv("custom.tenant", "demo"),
                                ],
                                "status": {"code": 1},
                            },
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "guard-1",
                                "parentSpanId": "chain-root",
                                "name": "pii_guard",
                                "startTimeUnixNano": str(base_ns + 10 * ms),
                                "endTimeUnixNano": str(base_ns + 20 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "GUARDRAIL"),
                                    _kv("guardrail.triggered", False),
                                    _kv("guardrail.rule", "pii_filter"),
                                    _kv("guardrail.action", "allow"),
                                ],
                                "status": {"code": 1},
                            },
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "ret-1",
                                "parentSpanId": "chain-root",
                                "name": "vector_search",
                                "startTimeUnixNano": str(base_ns + 30 * ms),
                                "endTimeUnixNano": str(base_ns + 80 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "RETRIEVER"),
                                    _kv("input.value", "图书馆开放时间"),
                                    _kv("retrieval.documents.1.document.id", "doc-b"),
                                    _kv("retrieval.documents.1.document.score", 0.72),
                                    _kv("retrieval.documents.0.document.id", "doc-a"),
                                    _kv("retrieval.documents.0.document.score", 0.91),
                                ],
                                "status": {"code": 1},
                            },
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "llm-1",
                                "parentSpanId": "chain-root",
                                "name": "ChatOpenAI",
                                "startTimeUnixNano": str(base_ns + 90 * ms),
                                "endTimeUnixNano": str(base_ns + 190 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "LLM"),
                                    _kv("llm.model_name", "gpt-4.1-mini"),
                                    _kv("llm.token_count.prompt", 120),
                                    _kv("llm.token_count.completion", 30),
                                    _kv("output.value", "准备调用查书工具"),
                                ],
                                "status": {"code": 1},
                            },
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "tool-1",
                                "parentSpanId": "chain-root",
                                "name": "search_books",
                                "startTimeUnixNano": str(base_ns + 200 * ms),
                                "endTimeUnixNano": str(base_ns + 260 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "TOOL"),
                                    _kv("tool.name", "search_books"),
                                    _kv("tool.parameters", json.dumps({"query": "深度学习"})),
                                    _kv("output.value", json.dumps([{"title": "深度学习", "available": True}])),
                                ],
                                "status": {"code": 1},
                            },
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "tool-err",
                                "parentSpanId": "chain-root",
                                "name": "check_seat",
                                "startTimeUnixNano": str(base_ns + 270 * ms),
                                "endTimeUnixNano": str(base_ns + 310 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "TOOL"),
                                    _kv("tool.name", "check_seat"),
                                    _kv("tool.parameters", json.dumps({"floor": 3})),
                                ],
                                "status": {"code": 2, "message": "upstream 503"},
                            },
                            {
                                "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
                                "spanId": "llm-2",
                                "parentSpanId": "chain-root",
                                "name": "ChatOpenAI",
                                "startTimeUnixNano": str(base_ns + 320 * ms),
                                "endTimeUnixNano": str(base_ns + 480 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "LLM"),
                                    _kv("llm.model_name", "gpt-4.1-mini"),
                                    _kv("llm.token_count.prompt", 200),
                                    _kv("llm.token_count.completion", 55),
                                    _kv("output.value", "《深度学习》当前可借。"),
                                ],
                                "status": {"code": 1},
                            },
                        ],
                    }
                ],
            }
        ]
    }


def _genai_semconv_payload(case_id: str = "otel-genai-01") -> dict:
    """标准 OpenTelemetry GenAI Semantic Conventions OTLP JSON Fixture。"""
    base_ns = 1_700_000_100_000_000_000
    ms = 1_000_000
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _kv("service.name", "openai-agents-sdk"),
                        _kv("agentlens.case_id", case_id),
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "opentelemetry.instrumentation.openai"},
                        "spans": [
                            {
                                "traceId": "aa11bb22cc33dd44ee55ff6677889900",
                                "spanId": "genai-tool-1",
                                "name": "execute_tool get_grades",
                                "startTimeUnixNano": str(base_ns + 50 * ms),
                                "endTimeUnixNano": str(base_ns + 120 * ms),
                                "attributes": [
                                    _kv("gen_ai.operation.name", "execute_tool"),
                                    _kv("gen_ai.tool.name", "get_grades"),
                                    _kv("gen_ai.tool.call.arguments", json.dumps({"year": "2025", "term": "1"})),
                                    _kv("gen_ai.tool.call.result", json.dumps({"gpa": 3.85})),
                                ],
                                "status": {"code": 1},
                            },
                            {
                                "traceId": "aa11bb22cc33dd44ee55ff6677889900",
                                "spanId": "genai-llm-1",
                                "name": "chat gpt-4o-mini",
                                "startTimeUnixNano": str(base_ns + 130 * ms),
                                "endTimeUnixNano": str(base_ns + 310 * ms),
                                "attributes": [
                                    _kv("gen_ai.system", "openai"),
                                    _kv("gen_ai.request.model", "gpt-4o-mini"),
                                    _kv("gen_ai.usage.input_tokens", 180),
                                    _kv("gen_ai.usage.output_tokens", 42),
                                    _kv("gen_ai.completion", "你 2025 年第 1 学期的绩点为 3.85。"),
                                ],
                                "status": {"code": 1},
                            },
                        ],
                    }
                ],
            }
        ]
    }


def _dummy_case(case_id: str) -> Case:
    return Case(
        id=case_id,
        title="OTel test case",
        dimension="tool_use",
        input=CaseInput(messages=[Message(role="user", content="查成绩")]),
        expect=Expect(tools=[ToolExpectation(name="get_grades")]),
    )


class OtelIngestTest(unittest.TestCase):
    def test_openinference_translates_and_validates_strict_trace(self) -> None:
        out = translate_otlp(_openinference_payload())
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.answer, "《深度学习》当前可借。")
        self.assertEqual(out.tokens.prompt, 320)
        self.assertEqual(out.tokens.completion, 85)
        self.assertEqual(out.meta["model"], "gpt-4.1-mini")
        self.assertEqual(out.meta["otel_trace_id"], "4bf92f3577b34da6a3ce929d0e0e4736")
        self.assertEqual(out.meta["otel_attrs"], {"custom.tenant": "demo"})
        # 未上报 plan span，能力集合不得伪造 plan
        self.assertNotIn("plan", out.meta["capabilities"])
        self.assertEqual(
            out.meta["capabilities"],
            ["tool_call", "observation", "retrieve", "generate", "guardrail"],
        )

        # 通过 Trace Pydantic 严格校验（extra="forbid"）
        trace = Trace(
            run_id="run-test",
            case_id="otel-oi-01",
            adapter="otel",
            model=out.meta["model"],
            status=out.status,  # type: ignore[arg-type]
            answer=out.answer,
            spans=out.spans,
            tokens=out.tokens,
            latency_ms=out.latency_ms,
            meta=out.meta,
        )
        # 序列化再反序列化再次通过严格校验
        roundtrip = Trace.model_validate(trace.dump())
        self.assertEqual([s.step for s in roundtrip.spans], list(range(1, len(roundtrip.spans) + 1)))

        self.assertIsInstance(roundtrip.spans[0], GuardrailSpan)
        self.assertEqual(roundtrip.guardrail.rule, "pii_filter")
        self.assertFalse(roundtrip.refused)

        ret = roundtrip.retrieves[0]
        self.assertIsInstance(ret, RetrieveSpan)
        self.assertEqual(ret.query, "图书馆开放时间")
        self.assertEqual(ret.chunk_ids, ["doc-a", "doc-b"])
        self.assertEqual(ret.scores, [0.91, 0.72])

        self.assertEqual(roundtrip.tool_names, ["search_books", "check_seat"])
        call1 = roundtrip.tool_calls[0]
        obs1 = roundtrip.observation_of(call1)
        self.assertIsInstance(call1, ToolCallSpan)
        self.assertIsInstance(obs1, ObservationSpan)
        self.assertEqual(call1.args, {"query": "深度学习"})
        self.assertTrue(obs1.ok)
        self.assertEqual(obs1.row_count, 1)

        call2 = roundtrip.tool_calls[1]
        obs2 = roundtrip.observation_of(call2)
        self.assertIsNotNone(obs2)
        self.assertFalse(obs2.ok)
        self.assertEqual(obs2.error, "upstream 503")

        gen_spans = [s for s in roundtrip.spans if isinstance(s, GenerateSpan)]
        self.assertEqual(len(gen_spans), 2)

    def test_genai_semconv_translates_and_validates_strict_trace(self) -> None:
        out = translate_otlp(_genai_semconv_payload())
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.answer, "你 2025 年第 1 学期的绩点为 3.85。")
        self.assertEqual(out.tokens.prompt, 180)
        self.assertEqual(out.tokens.completion, 42)
        self.assertEqual(out.meta["model"], "gpt-4o-mini")
        self.assertEqual(out.meta["capabilities"], ["tool_call", "observation", "generate"])

        trace = Trace(
            run_id="run-genai",
            case_id="otel-genai-01",
            adapter="otel",
            model=out.meta["model"],
            status=out.status,  # type: ignore[arg-type]
            answer=out.answer,
            spans=out.spans,
            tokens=out.tokens,
            latency_ms=out.latency_ms,
            meta=out.meta,
        )
        self.assertEqual(trace.tool_names, ["get_grades"])
        call = trace.tool_calls[0]
        self.assertEqual(call.args, {"year": "2025", "term": "1"})
        obs = trace.observation_of(call)
        self.assertIsNotNone(obs)
        self.assertEqual(obs.raw, {"gpa": 3.85})

    def test_plan_tool_maps_to_plan_span(self) -> None:
        base_ns = 1_700_000_200_000_000_000
        payload = {
            "resourceSpans": [
                {
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "traceId": "1111222233334444",
                                    "spanId": "plan-1",
                                    "name": "make_plan",
                                    "startTimeUnixNano": str(base_ns),
                                    "endTimeUnixNano": str(base_ns + 5_000_000),
                                    "attributes": [
                                        _kv("openinference.span.kind", "TOOL"),
                                        _kv("tool.name", "make_plan"),
                                        _kv(
                                            "tool.parameters",
                                            json.dumps({"intent": "查成绩", "steps": ["get_grades"]}),
                                        ),
                                    ],
                                    "status": {"code": 1},
                                }
                            ]
                        }
                    ]
                }
            ]
        }
        out = translate_otlp(payload, plan_tool="make_plan")
        self.assertEqual(len(out.spans), 1)
        self.assertIsInstance(out.spans[0], PlanSpan)
        self.assertEqual(out.spans[0].intent, "查成绩")
        self.assertEqual(out.spans[0].steps, ["get_grades"])
        self.assertIn("plan", out.meta["capabilities"])

    def test_import_and_otel_adapter_offline_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_file = tmp_path / "raw_otlp.json"
            raw_file.write_text(json.dumps(_genai_semconv_payload("case-grade-01")), encoding="utf-8")

            rec_dir = tmp_path / "recordings" / "otel"
            saved = import_otel_file(raw_file, out_dir=rec_dir, suite="campus")
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0], rec_dir / "campus" / "case-grade-01.json")

            rec_data = json.loads(saved[0].read_text(encoding="utf-8"))
            self.assertEqual(rec_data["format"], RECORDING_FORMAT)
            self.assertEqual(rec_data["model"], "gpt-4o-mini")

            adapter = OtelAdapter(recordings_dir=rec_dir, suite="campus")
            out = adapter.invoke(_dummy_case("case-grade-01"), run_id="run-1")
            self.assertEqual(out.status, "ok")
            self.assertEqual(out.answer, "你 2025 年第 1 学期的绩点为 3.85。")
            self.assertEqual(out.meta["otel_trace_id"], "aa11bb22cc33dd44ee55ff6677889900")
            self.assertEqual(out.meta["capabilities"], ["tool_call", "observation", "generate"])
            self.assertEqual(adapter.model, "gpt-4o-mini")

            # 缺失录制文件时返回 error，不崩整个运行
            missing = adapter.invoke(_dummy_case("nonexistent-case"), run_id="run-1")
            self.assertEqual(missing.status, "error")
            self.assertIn("not found", missing.meta["error"])

    def test_otlp_http_receiver_saves_recording_and_replays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "otel_in"
            server = create_otel_server(rec_dir, host="127.0.0.1", port=0, suite="live")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. healthz
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)

                # 2. POST /v1/traces (plain JSON)
                body = json.dumps(_openinference_payload("live-01")).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/traces",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["case_id"], "live-01")
                    self.assertIn("partialSuccess", data)

                # 3. POST /v1/traces (gzip)
                gz_body = gzip.compress(json.dumps(_genai_semconv_payload("live-02")).encode("utf-8"))
                gz_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/traces",
                    data=gz_body,
                    headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
                    method="POST",
                )
                with urllib.request.urlopen(gz_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(json.loads(resp.read().decode("utf-8"))["case_id"], "live-02")

                # 4. invalid JSON -> 400
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/traces",
                    data=b"{bad-json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)

                # 5. Replay saved recordings via OtelAdapter
                adapter = OtelAdapter(recordings_dir=rec_dir, suite="live")
                out1 = adapter.invoke(_dummy_case("live-01"), run_id="r1")
                out2 = adapter.invoke(_dummy_case("live-02"), run_id="r1")
                self.assertEqual(out1.answer, "《深度学习》当前可借。")
                self.assertEqual(out2.answer, "你 2025 年第 1 学期的绩点为 3.85。")
            finally:
                server.shutdown()
                server.server_close()

    def test_base_adapter_default_capabilities(self) -> None:
        self.assertEqual(BaseAdapter.capabilities, ALL_CAPABILITIES)
        self.assertIn("plan", BaseAdapter.capabilities)
        self.assertIn("guardrail", BaseAdapter.capabilities)
        # build_recording helper smoke test
        rec = build_recording(_genai_semconv_payload())
        self.assertEqual(rec["format"], RECORDING_FORMAT)


if __name__ == "__main__":
    unittest.main()
