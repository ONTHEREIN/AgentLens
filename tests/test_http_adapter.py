"""通用 HTTP / OpenAI Chat Completions 适配器单元测试（零外部联网）。"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agentlens.adapters.http_agent import (
    RECORDING_FORMAT,
    HttpAgentAdapter,
    test_http_connection,
)
from agentlens.cases import Case, CaseInput, Expect, Message
from agentlens.schema import GenerateSpan, TokenUsage, ToolCallSpan


def _make_case(case_id: str = "http_001", text: str = "你好，请查询订单状态") -> Case:
    return Case(
        id=case_id,
        dimension="functional_accuracy",
        title="HTTP adapter test case",
        input=CaseInput(messages=[Message(role="user", content=text)]),
        expect=Expect(answer_contains=["已发货"]),
    )


class _MockOpenAIServer:
    """本地轻量 ThreadingHTTPServer，模拟 OpenAI /v1/chat/completions 端点。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status_code: int = 200
        self.delay_s: float = 0.0
        self.response_body: dict[str, Any] | str = {
            "id": "chatcmpl-mock-001",
            "object": "chat.completion",
            "model": "gpt-4.1-mini",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "您的订单 #1024 已发货。",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 21,
                "completion_tokens": 13,
                "total_tokens": 34,
            },
        }
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._build_handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                parsed = json.loads(raw) if raw else {}
                parent.requests.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": parsed,
                    }
                )
                if parent.delay_s > 0:
                    time.sleep(parent.delay_s)

                status = parent.status_code
                body_obj = parent.response_body
                if isinstance(body_obj, str):
                    encoded = body_obj.encode("utf-8")
                else:
                    encoded = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                try:
                    self.wfile.write(encoded)
                except BrokenPipeError:
                    pass

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        return Handler

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class TestHttpAgentAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.rec_dir = Path(self._tmp.name) / "recordings"
        self.mock = _MockOpenAIServer()
        self.mock.start()
        self._stopped = False

    def tearDown(self) -> None:
        if not self._stopped:
            self.mock.stop()
            self._stopped = True
        self._tmp.cleanup()

    def _stop_mock(self) -> None:
        if not self._stopped:
            self.mock.stop()
            self._stopped = True

    def test_record_online_and_offline_replay(self) -> None:
        secret = "sk-test-secret-1234567890"
        case = _make_case("http_record_01")

        adapter = HttpAgentAdapter(
            name="customer_bot",
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            api_key=secret,
            system_prompt="你是售后客服助手。",
            temperature=0.2,
            extra_headers={"X-Tenant": "demo-corp"},
            recordings_dir=self.rec_dir,
            record=True,
            capabilities=("generate",),
        )
        out = adapter.invoke(case, run_id="run-1")

        # 校验请求内容与头信息
        self.assertEqual(len(self.mock.requests), 1)
        req = self.mock.requests[0]
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["headers"].get("Authorization"), f"Bearer {secret}")
        self.assertEqual(req["headers"].get("X-Tenant"), "demo-corp")
        self.assertEqual(req["body"]["model"], "gpt-4.1-mini")
        self.assertEqual(req["body"]["temperature"], 0.2)
        self.assertEqual(
            req["body"]["messages"],
            [
                {"role": "system", "content": "你是售后客服助手。"},
                {"role": "user", "content": "你好，请查询订单状态"},
            ],
        )

        # 校验在线录制返回的 AgentOutput
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.answer, "您的订单 #1024 已发货。")
        self.assertEqual(out.tokens, TokenUsage(prompt=21, completion=13))
        self.assertGreaterEqual(out.latency_ms, 0.0)
        self.assertEqual(len(out.spans), 1)
        self.assertIsInstance(out.spans[0], GenerateSpan)
        self.assertEqual(out.meta["capabilities"], ["generate"])
        self.assertTrue(out.meta["recorded"])

        # 校验原子落盘录制文件格式且不含明文密钥
        rec_file = self.rec_dir / f"{case.id}.json"
        self.assertTrue(rec_file.is_file())
        self.assertEqual(out.meta["recording_path"], str(rec_file))
        raw_text = rec_file.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw_text)
        rec_data = json.loads(raw_text)
        self.assertEqual(rec_data["format"], RECORDING_FORMAT)
        self.assertEqual(rec_data["model"], "gpt-4.1-mini")
        self.assertIn("request", rec_data)
        self.assertIn("response", rec_data)
        self.assertIn("latency_ms", rec_data)

        # 关停 mock server，验证 record=False 完全离线回放
        self._stop_mock()
        replay_adapter = HttpAgentAdapter(
            name="customer_bot",
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            recordings_dir=self.rec_dir,
            record=False,
            capabilities=("generate",),
        )
        replayed = replay_adapter.invoke(case, run_id="run-2")
        self.assertEqual(replayed.status, "ok")
        self.assertEqual(replayed.answer, out.answer)
        self.assertEqual(replayed.tokens, TokenUsage(prompt=21, completion=13))
        self.assertEqual(len(replayed.spans), 1)
        self.assertIsInstance(replayed.spans[0], GenerateSpan)
        self.assertEqual(replayed.meta["capabilities"], ["generate"])
        self.assertEqual(replayed.meta["recording_path"], str(rec_file))
        self.assertFalse(replayed.meta["recorded"])

    def test_record_with_tool_calls_emits_tool_call_and_generate_spans(self) -> None:
        self.mock.response_body = {
            "id": "chatcmpl-tools-01",
            "model": "gpt-4.1-mini",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "正在查询订单。",
                        "tool_calls": [
                            {
                                "id": "call_order_1",
                                "type": "function",
                                "function": {
                                    "name": "query_order",
                                    "arguments": '{"order_id": "1024"}',
                                },
                            },
                            {
                                "id": "call_bad_json",
                                "type": "function",
                                "function": {
                                    "name": "notify_user",
                                    "arguments": "{not-valid-json",
                                },
                            },
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 15, "completion_tokens": 20},
        }
        case = _make_case("http_tools_01")
        adapter = HttpAgentAdapter(
            name="tool_bot",
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            recordings_dir=self.rec_dir,
            record=True,
            capabilities=("tool_call", "generate"),
        )
        out = adapter.invoke(case, run_id="run-tools")
        self.assertEqual(out.status, "ok")
        self.assertEqual(len(out.spans), 3)
        tc1, tc2, gen = out.spans
        self.assertIsInstance(tc1, ToolCallSpan)
        self.assertEqual(tc1.span_id, "call_order_1")
        self.assertEqual(tc1.name, "query_order")
        self.assertEqual(tc1.args, {"order_id": "1024"})
        self.assertTrue(tc1.schema_ok)

        self.assertIsInstance(tc2, ToolCallSpan)
        self.assertEqual(tc2.name, "notify_user")
        self.assertFalse(tc2.schema_ok)
        self.assertTrue(tc2.schema_errors)

        self.assertIsInstance(gen, GenerateSpan)
        self.assertEqual(gen.step, 3)

    def test_missing_and_invalid_recording_returns_error(self) -> None:
        case = _make_case("missing_case_01")
        adapter = HttpAgentAdapter(
            name="offline_bot",
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            recordings_dir=self.rec_dir,
            record=False,
            capabilities=("generate",),
        )
        out = adapter.invoke(case, run_id="run-miss")
        self.assertEqual(out.status, "error")
        self.assertIn("not found", out.meta["error"])
        self.assertEqual(out.meta["capabilities"], ["generate"])

        # 写入格式错误的录制文件，应安全返回 status="error"
        self.rec_dir.mkdir(parents=True, exist_ok=True)
        (self.rec_dir / f"{case.id}.json").write_text(
            json.dumps({"format": "unknown-v0", "response": {}}),
            encoding="utf-8",
        )
        bad = adapter.invoke(case, run_id="run-bad")
        self.assertEqual(bad.status, "error")
        self.assertIn("invalid", bad.meta["error"])
        self.assertEqual(bad.meta["capabilities"], ["generate"])

    def test_http_401_500_and_timeout_handling(self) -> None:
        secret = "sk-super-secret-token-xyz"
        case = _make_case("http_err_01")

        # 401 且服务端错误体意外回显了密钥
        self.mock.status_code = 401
        self.mock.response_body = {
            "error": {"message": f"Invalid API key provided: Bearer {secret}"}
        }
        adapter = HttpAgentAdapter(
            name="err_bot",
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            api_key=secret,
            recordings_dir=self.rec_dir,
            record=True,
        )
        out_401 = adapter.invoke(case, run_id="run-401")
        self.assertEqual(out_401.status, "error")
        self.assertIn("401", out_401.meta["error"])
        self.assertNotIn(secret, out_401.meta["error"])

        # 500 Internal Server Error
        self.mock.status_code = 500
        self.mock.response_body = {"error": {"message": "upstream overloaded"}}
        out_500 = adapter.invoke(case, run_id="run-500")
        self.assertEqual(out_500.status, "error")
        self.assertIn("500", out_500.meta["error"])
        self.assertFalse((self.rec_dir / f"{case.id}.json").exists())

        # Timeout
        self.mock.status_code = 200
        self.mock.delay_s = 0.4
        timeout_adapter = HttpAgentAdapter(
            name="timeout_bot",
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            timeout_s=0.1,
            recordings_dir=self.rec_dir,
            record=True,
        )
        out_to = timeout_adapter.invoke(case, run_id="run-to")
        self.assertEqual(out_to.status, "timeout")
        self.assertIn("timeout", out_to.meta["error"].lower())

    def test_http_connection_success_and_failure_no_secret_leak(self) -> None:
        secret = "sk-probe-secret-abcdef987654"

        # 探活成功
        res_ok = test_http_connection(
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            api_key=secret,
            extra_headers={"X-Probe": "1"},
        )
        self.assertTrue(res_ok["ok"])
        self.assertGreaterEqual(res_ok["latency_ms"], 0.0)
        self.assertEqual(res_ok["model"], "gpt-4.1-mini")
        self.assertNotIn(secret, res_ok["detail"])

        last_req = self.mock.requests[-1]
        self.assertEqual(last_req["body"]["messages"], [{"role": "user", "content": "ping"}])
        self.assertEqual(last_req["body"]["max_tokens"], 8)
        self.assertEqual(last_req["headers"].get("X-Probe"), "1")

        # 探活失败（401 且错误体包含明文 api_key，必须脱敏）
        self.mock.status_code = 401
        self.mock.response_body = {
            "error": {"message": f"Rejected key {secret} in Authorization: Bearer {secret}"}
        }
        res_401 = test_http_connection(
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            api_key=secret,
        )
        self.assertFalse(res_401["ok"])
        self.assertEqual(res_401["model"], "gpt-4.1-mini")
        self.assertIn("401", res_401["detail"])
        self.assertNotIn(secret, res_401["detail"])

        # 探活失败（500）
        self.mock.status_code = 500
        self.mock.response_body = {"error": "backend failure"}
        res_500 = test_http_connection(
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            api_key=secret,
        )
        self.assertFalse(res_500["ok"])
        self.assertIn("500", res_500["detail"])
        self.assertNotIn(secret, res_500["detail"])

        # 探活失败（服务不可达）
        self._stop_mock()
        res_down = test_http_connection(
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            api_key=secret,
            timeout_s=2.0,
        )
        self.assertFalse(res_down["ok"])
        self.assertNotIn(secret, res_down["detail"])

    def _record_once(self, case_id: str, response_body: object, *, status: int = 200, api_key: str | None = None):
        """让适配器向 mock 发一次真实请求并返回 AgentOutput（mock 的响应体 / 状态码由参数指定）。"""
        self.mock.status_code = status
        self.mock.response_body = response_body
        adapter = HttpAgentAdapter(
            name="vendor_bot",
            base_url=self.mock.base_url,
            model="gpt-4.1-mini",
            api_key=api_key,
            recordings_dir=self.rec_dir,
            record=True,
            capabilities=("generate",),
        )
        return adapter.invoke(_make_case(case_id, "查询天气"), run_id=f"run-{case_id}")

    def test_parses_real_world_openai_compatible_response_shapes(self) -> None:
        # 1) OpenAI chat.completions：content 为 null、带 tool_calls、refusal / annotations / usage 明细等附加字段
        out = self._record_once("vendor_openai_01", {
            "id": "chatcmpl-abc123", "object": "chat.completion", "created": 1700000000,
            "model": "gpt-4.1-mini-2025-04-14",
            "choices": [{
                "index": 0,
                "message": {
                    "role": "assistant", "content": None, "refusal": None, "annotations": [],
                    "tool_calls": [{"id": "call_1", "type": "function",
                                    "function": {"name": "get_weather", "arguments": '{"city": "北京"}'}}],
                },
                "logprobs": None, "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 52, "completion_tokens": 14, "total_tokens": 66,
                      "prompt_tokens_details": {"cached_tokens": 0},
                      "completion_tokens_details": {"reasoning_tokens": 0}},
            "service_tier": "default", "system_fingerprint": "fp_x",
        })
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.answer, "")
        self.assertEqual(out.tokens, TokenUsage(prompt=52, completion=14))
        self.assertEqual(out.meta["response_id"], "chatcmpl-abc123")
        self.assertEqual(out.meta["model"], "gpt-4.1-mini-2025-04-14")
        self.assertEqual([(type(s).__name__, getattr(s, "name", None)) for s in out.spans],
                         [("ToolCallSpan", "get_weather"), ("GenerateSpan", None)])
        call = out.spans[0]
        assert isinstance(call, ToolCallSpan)
        self.assertEqual(call.args, {"city": "北京"})
        self.assertTrue(call.schema_ok)

        # 2) DeepSeek reasoner 风格：额外的 reasoning_content 不进答案，usage 带缓存字段
        out = self._record_once("vendor_deepseek_01", {
            "id": "chatcmpl-ds", "model": "deepseek-reasoner",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "订单 ORD-1 已发货。", "reasoning_content": "（内部思考过程，不应出现在答案里）",
            }}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 30, "total_tokens": 40,
                      "prompt_cache_hit_tokens": 8, "prompt_cache_miss_tokens": 2},
        })
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.answer, "订单 ORD-1 已发货。")
        self.assertNotIn("内部思考过程", out.answer)
        self.assertEqual(out.tokens, TokenUsage(prompt=10, completion=30))
        self.assertEqual([type(s).__name__ for s in out.spans], ["GenerateSpan"])

        # 3) 部分网关：tool_calls 的 arguments 是对象而非字符串，且没有 function 包裹层
        out = self._record_once("vendor_dict_args_01", {
            "choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_9", "name": "lookup_order", "arguments": {"order_id": "ORD-9"}},
            ]}, "finish_reason": "tool_calls"}],
        })
        self.assertEqual(out.status, "ok")
        call = out.spans[0]
        assert isinstance(call, ToolCallSpan)
        self.assertEqual(call.name, "lookup_order")
        self.assertEqual(call.args, {"order_id": "ORD-9"})
        self.assertTrue(call.schema_ok)

        # 4) content 是文本分段数组（多模态网关的返回形态）
        out = self._record_once("vendor_parts_01", {
            "choices": [{"message": {"role": "assistant", "content": [
                {"type": "text", "text": "第一段。"}, {"type": "text", "text": "第二段。"},
            ]}, "finish_reason": "stop"}],
        })
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.answer, "第一段。第二段。")

        # 5) usage 的数字以字符串给出；choices 为空
        out = self._record_once("vendor_str_usage_01", {
            "choices": [{"message": {"role": "assistant", "content": "好的。"}}],
            "usage": {"prompt_tokens": "12", "completion_tokens": "3"},
        })
        self.assertEqual(out.tokens, TokenUsage(prompt=12, completion=3))
        out = self._record_once("vendor_empty_choices_01", {"choices": [], "model": "m"})
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.answer, "")

    def test_real_world_error_payloads_are_reported_without_leaking_secret(self) -> None:
        secret = "sk-vendor-secret-99887766"
        # OpenAI 标准错误对象（401，消息里回显了密钥）
        out = self._record_once("vendor_err_openai", {
            "error": {"message": f"Incorrect API key provided: {secret}. You can find your API key at https://example.com.",
                      "type": "invalid_request_error", "param": None, "code": "invalid_api_key"},
        }, status=401, api_key=secret)
        self.assertEqual(out.status, "error")
        self.assertIn("401", out.meta["error"])
        self.assertIn("Incorrect API key provided: [REDACTED]", out.meta["error"])
        self.assertNotIn(secret, out.meta["error"])
        self.assertFalse((self.rec_dir / "vendor_err_openai.json").exists())  # 失败不落录制

        # 字符串 error / 顶层 message / 网关 HTML 错误页
        for case_id, status, body, needle in (
            ("vendor_err_string", 403, {"error": "Unauthorized"}, "Unauthorized"),
            ("vendor_err_message", 500, {"message": "Internal error"}, "Internal error"),
            ("vendor_err_html", 502, "<html><body><h1>502 Bad Gateway</h1></body></html>", "502 Bad Gateway"),
        ):
            with self.subTest(case_id=case_id):
                out = self._record_once(case_id, body, status=status, api_key=secret)
                self.assertEqual(out.status, "error")
                self.assertIn(str(status), out.meta["error"])
                self.assertIn(needle, out.meta["error"])
                self.assertNotIn(secret, out.meta["error"])

        # 200 但不是 JSON 对象：端点无视请求、按 SSE 流式返回；或返回 JSON 数组
        out = self._record_once("vendor_sse", 'data: {"choices":[]}\n\ndata: [DONE]\n\n')
        self.assertEqual(out.status, "error")
        self.assertIn("invalid JSON response", out.meta["error"])
        out = self._record_once("vendor_array", [1, 2, 3])
        self.assertEqual(out.status, "error")
        self.assertIn("expected JSON object", out.meta["error"])
        self.assertFalse((self.rec_dir / "vendor_sse.json").exists())
        self.assertFalse((self.rec_dir / "vendor_array.json").exists())

    def test_extra_headers_resolve_env_at_request_time_and_redact(self) -> None:
        import os
        from unittest import mock

        token_secret = "tok-env-secret-112233"
        apikey_secret = "ak-env-secret-445566"
        env_patch = {
            "AGENTLENS_TEST_HDR_TOKEN": token_secret,
            "AGENTLENS_TEST_HDR_APIKEY": apikey_secret,
        }
        headers_cfg = {
            "Authorization": "Bearer env:AGENTLENS_TEST_HDR_TOKEN",
            "X-API-Key": "env:AGENTLENS_TEST_HDR_APIKEY",
            "X-Tenant": "demo",
        }

        with mock.patch.dict(os.environ, env_patch, clear=False):
            # 1) 连通性探活在发请求时解析 env:
            res = test_http_connection(
                base_url=self.mock.base_url,
                model="gpt-4.1-mini",
                extra_headers=headers_cfg,
            )
            self.assertTrue(res["ok"], res)
            last_req = self.mock.requests[-1]
            lower_headers = {k.lower(): v for k, v in last_req["headers"].items()}
            self.assertEqual(lower_headers.get("authorization"), f"Bearer {token_secret}")
            self.assertEqual(lower_headers.get("x-api-key"), apikey_secret)
            self.assertEqual(lower_headers.get("x-tenant"), "demo")

            # 2) HttpAgentAdapter 自身仍只保留引用，发请求时才解析；401 回显必须脱敏
            adapter = HttpAgentAdapter(
                name="env_hdr_bot",
                base_url=self.mock.base_url,
                model="gpt-4.1-mini",
                extra_headers=headers_cfg,
                recordings_dir=self.rec_dir,
                record=True,
                capabilities=("generate",),
            )
            self.assertEqual(adapter.extra_headers["X-API-Key"], "env:AGENTLENS_TEST_HDR_APIKEY")
            self.mock.status_code = 401
            self.mock.response_body = {"error": f"bad key {apikey_secret} / {token_secret}"}
            out = adapter.invoke(_make_case("env_hdr_401", "hi"), run_id="run-env-401")
            self.assertEqual(out.status, "error")
            self.assertNotIn(apikey_secret, out.meta["error"])
            self.assertNotIn(token_secret, out.meta["error"])
            self.assertIn("[REDACTED]", out.meta["error"])

        # 3) 环境变量未设置时返回明确错误且不发请求
        req_count_before = len(self.mock.requests)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTLENS_TEST_UNSET_VAR", None)
            res_missing = test_http_connection(
                base_url=self.mock.base_url,
                model="gpt-4.1-mini",
                extra_headers={"X-API-Key": "env:AGENTLENS_TEST_UNSET_VAR"},
            )
        self.assertFalse(res_missing["ok"])
        self.assertIn("AGENTLENS_TEST_UNSET_VAR", res_missing["detail"])
        self.assertEqual(len(self.mock.requests), req_count_before)


if __name__ == "__main__":
    unittest.main()
