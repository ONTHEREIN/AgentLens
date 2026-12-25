"""AgentLens MCP stdio Server 端到端测试。

通过 `subprocess.Popen` 启动真实 `.venv/bin/python -m agentlens mcp`，
经 `stdin`/`stdout` 发送标准 JSON-RPC 2.0 请求，验证：
- 协议握手（initialize / notifications/initialized / ping / tools/list）
- 全部 14 个核心 MCP Tool 的端到端功能（含被测智能体注册表 agentlens_manage_agent，以及运行时告警、策略与策略闭环工具）
- 错误响应（未知工具 / 缺失参数 / 未知参数 / 非法 JSON / 未知方法）且服务不崩溃
- 全程隔离在临时目录，不向仓库 `results/`、`judgements/`、`reviews/` 写入任何脏数据
"""

from __future__ import annotations

import json
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = REPO_ROOT / ".venv" / "bin" / "python"
PYTHON_BIN = str(VENV_PYTHON if VENV_PYTHON.exists() else Path(sys.executable))

EXPECTED_TOOLS = {
    "agentlens_validate_cases",
    "agentlens_run_eval",
    "agentlens_compare_runs",
    "agentlens_paired_verify",
    "agentlens_import_otel",
    "agentlens_inject_faults",
    "agentlens_query_runs",
    "agentlens_query_traces",
    "agentlens_get_trace",
    "agentlens_reindex",
    "agentlens_manage_agent",
    "list_alerts",
    "list_policies",
    "start_policy_loop",
}

MANAGE_ACTIONS = ["list", "get", "add", "update", "enable", "disable", "remove", "test"]

# agents/ 目录不存在时注册表回退到的内置对象（list 按 id 排序）
BUILTIN_AGENT_IDS = ["onegzus"]


def _closed_local_port() -> int:
    """取一个当前空闲的本地端口并立刻释放：连它必然被拒绝，探活不依赖任何外部网络。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _MCPClient:
    """轻量 stdio JSON-RPC 2.0 测试客户端，直接驱动真实子进程。"""

    def __init__(self, root: Path, index_db: Path | None = None) -> None:
        cmd = [PYTHON_BIN, "-m", "agentlens", "mcp", "--root", str(root)]
        if index_db is not None:
            cmd += ["--index-db", str(index_db)]
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._next_id = 1

    def send_raw(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def read_response(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read() if self.proc.stderr else ""
            raise AssertionError(f"MCP server unexpectedly closed stdout. stderr={stderr!r}")
        return json.loads(line)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg, ensure_ascii=False))

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg, ensure_ascii=False))
        resp = self.read_response()
        assert resp.get("jsonrpc") == "2.0", resp
        assert resp.get("id") == req_id, f"expected id={req_id}, got {resp}"
        return resp

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool]:
        resp = self.request(
            "tools/call",
            {"name": name, "arguments": arguments if arguments is not None else {}},
        )
        assert "result" in resp, f"expected result, got {resp}"
        result = resp["result"]
        content = result.get("content") or []
        assert len(content) == 1 and content[0].get("type") == "text", result
        payload = json.loads(content[0]["text"])
        return payload, bool(result.get("isError", False))

    def close(self) -> tuple[int, str]:
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        stderr = self.proc.stderr.read() if self.proc.stderr else ""
        code = self.proc.wait(timeout=10)
        if self.proc.stdout and not self.proc.stdout.closed:
            self.proc.stdout.close()
        if self.proc.stderr and not self.proc.stderr.closed:
            self.proc.stderr.close()
        return code, stderr


def _kv(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _sample_otlp_payload(case_id: str = "otel-mcp-01", *, with_plan: bool = False) -> dict[str, Any]:
    """最小 OpenInference OTLP；with_plan=True 时在 agent.run 之后多一个 make_plan 工具步骤。"""
    base_ns = 1_700_000_000_000_000_000
    ms = 1_000_000

    def _plan_span() -> dict[str, Any]:
        return {
            "traceId": "0102030405060708090a0b0c0d0e0f10",
            "spanId": "4444444444444444",
            "parentSpanId": "1111111111111111",
            "name": "make_plan",
            "startTimeUnixNano": str(base_ns + 2 * ms),
            "endTimeUnixNano": str(base_ns + 4 * ms),
            "attributes": [
                _kv("openinference.span.kind", "TOOL"),
                _kv("tool.name", "make_plan"),
                _kv("tool.parameters", json.dumps({"intent": "查课表", "steps": ["get_schedule"]}, ensure_ascii=False)),
            ],
        }

    payload = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _kv("service.name", "mcp-test-agent"),
                        _kv("agentlens.case_id", case_id),
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "openinference.instrumentation.langchain"},
                        "spans": [
                            {
                                "traceId": "0102030405060708090a0b0c0d0e0f10",
                                "spanId": "1111111111111111",
                                "name": "agent.run",
                                "startTimeUnixNano": str(base_ns),
                                "endTimeUnixNano": str(base_ns + 50 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "CHAIN"),
                                    _kv("input.value", "查下我本周的课表"),
                                    _kv("output.value", "周三上午 10:00 高等数学"),
                                ],
                            },
                            *([_plan_span()] if with_plan else []),
                            {
                                "traceId": "0102030405060708090a0b0c0d0e0f10",
                                "spanId": "2222222222222222",
                                "parentSpanId": "1111111111111111",
                                "name": "get_schedule",
                                "startTimeUnixNano": str(base_ns + 5 * ms),
                                "endTimeUnixNano": str(base_ns + 20 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "TOOL"),
                                    _kv("tool.name", "get_schedule"),
                                    _kv("tool.parameters", json.dumps({"week": 1})),
                                    _kv("output.value", json.dumps({"courses": ["高等数学"]}, ensure_ascii=False)),
                                ],
                            },
                            {
                                "traceId": "0102030405060708090a0b0c0d0e0f10",
                                "spanId": "3333333333333333",
                                "parentSpanId": "1111111111111111",
                                "name": "llm.generate",
                                "startTimeUnixNano": str(base_ns + 25 * ms),
                                "endTimeUnixNano": str(base_ns + 45 * ms),
                                "attributes": [
                                    _kv("openinference.span.kind", "LLM"),
                                    _kv("llm.model_name", "test-model"),
                                    _kv("output.value", "周三上午 10:00 高等数学"),
                                    _kv("llm.token_count.prompt", 100),
                                    _kv("llm.token_count.completion", 20),
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
    }
    return payload


def _write_synthetic_run(
    results_dir: Path,
    run_id: str,
    verdicts: dict[str, tuple[str, str | None]],
) -> Path:
    """在临时 results_dir 下写入最小合法运行目录（用于配对验证与门禁对比）。"""
    run_dir = results_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    traces = []
    for case_id, (rule, layer) in verdicts.items():
        traces.append({
            "schema_version": "0.1",
            "run_id": run_id,
            "case_id": case_id,
            "turn": 0,
            "adapter": "campus_copilot",
            "model": "mock-v1",
            "status": "ok",
            "latency_ms": 12.5,
            "tokens": {"prompt": 50, "completion": 20},
            "spans": [
                {
                    "span": "generate",
                    "t_ms": 12.5,
                    "text": "ok" if rule == "pass" else "bad",
                    "tokens_in": 50,
                    "tokens_out": 20,
                }
            ],
            "verdict": {
                "rule": rule,
                "checks": [
                    {
                        "check": "answer_contains",
                        "passed": rule == "pass",
                        "detail": "ok" if rule == "pass" else "missing expected keyword",
                    }
                ],
            },
            "layer": layer if rule == "fail" else None,
            "layer_reason": "injected test failure" if rule == "fail" else None,
            "meta": {},
        })
    (run_dir / "traces.jsonl").write_text(
        "\n".join(json.dumps(t, ensure_ascii=False) for t in traces) + "\n",
        encoding="utf-8",
    )
    passed = sum(1 for r, _ in verdicts.values() if r == "pass")
    failed = sum(1 for r, _ in verdicts.values() if r == "fail")
    total = len(verdicts)
    (run_dir / "summary.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "name": None,
                "generated_at": "2026-12-17T18:00:00",
                "metrics": {
                    "total": total,
                    "pass": passed,
                    "fail": failed,
                    "skip": total - passed - failed,
                    "score": round(passed / total * 100, 1) if total else 0.0,
                    "score_judged": round(passed / (passed + failed) * 100, 1) if (passed + failed) else None,
                },
                "cases": [
                    {
                        "case_id": cid,
                        "turn": 0,
                        "dimension": "tool_use",
                        "verdict": r,
                        "layer": ly if r == "fail" else None,
                    }
                    for cid, (r, ly) in verdicts.items()
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return run_dir


class TestMCPServerE2E(unittest.TestCase):
    """通过真实子进程 stdio 端到端测试 AgentLens MCP Server。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agentlens_mcp_test_")
        self.tmp_root = Path(self._tmp.name).resolve()
        self.index_db = self.tmp_root / ".local" / "index.db"
        self.client = _MCPClient(self.tmp_root, index_db=self.index_db)

    def tearDown(self) -> None:
        code, _ = self.client.close()
        self._tmp.cleanup()
        self.assertEqual(code, 0)

    def test_protocol_handshake_and_tools_list(self) -> None:
        # 2025-03-26 握手
        init = self.client.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "unittest", "version": "1.0"},
            },
        )
        res = init["result"]
        self.assertEqual(res["protocolVersion"], "2025-03-26")
        self.assertEqual(res["serverInfo"]["name"], "agentlens")
        self.assertIn("tools", res["capabilities"])

        # 2024-11-05 兼容握手
        init_old = self.client.request(
            "initialize",
            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "old", "version": "1"}},
        )
        self.assertEqual(init_old["result"]["protocolVersion"], "2024-11-05")

        # notifications/initialized 不得产生任何响应，紧随其后的 ping 应直接匹配 id
        self.client.notify("notifications/initialized")
        pong = self.client.request("ping")
        self.assertEqual(pong["result"], {})

        # tools/list 校验 14 个核心工具齐全且 Schema 合法
        listed = self.client.request("tools/list")
        tools = listed["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(len(tools), 14)
        self.assertEqual(names, EXPECTED_TOOLS)
        for t in tools:
            self.assertTrue(t["description"])
            schema = t["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIn("properties", schema)

        # 注册表管理工具的 Schema：action 必填且枚举完整
        manage = next(t for t in tools if t["name"] == "agentlens_manage_agent")
        schema = manage["inputSchema"]
        self.assertEqual(schema["required"], ["action"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["action"]["enum"], MANAGE_ACTIONS)
        for param in ("agent_id", "spec", "api_key", "confirm_id", "init_scaffold",
                      "delete_cases", "delete_recordings", "delete_results"):
            self.assertIn(param, schema["properties"])

    def test_validate_run_query_get_compare_reindex_flow(self) -> None:
        repo_results_before = set((REPO_ROOT / "results").iterdir()) if (REPO_ROOT / "results").is_dir() else set()
        repo_judgements_before = (
            set((REPO_ROOT / "judgements").iterdir()) if (REPO_ROOT / "judgements").is_dir() else set()
        )

        # 1. agentlens_validate_cases：校验仓库根 cases/ 种子用例
        val, is_err = self.client.call_tool(
            "agentlens_validate_cases",
            {"path": str(REPO_ROOT / "cases")},
        )
        self.assertFalse(is_err, val)
        self.assertTrue(val["ok"])
        self.assertGreaterEqual(val["count"], 3)

        # 2. agentlens_run_eval：在临时目录隔离运行 seeds 用例
        eval_res, is_err = self.client.call_tool(
            "agentlens_run_eval",
            {
                "path": str(REPO_ROOT / "cases"),
                "adapter": "campus_copilot",
                "name": "mcp-e2e-v1",
                "llm_judge": False,
                "html": False,
            },
        )
        self.assertFalse(is_err, eval_res)
        run_id_1 = eval_res["run_id"]
        self.assertEqual(eval_res["name"], "mcp-e2e-v1")
        self.assertIn("reliability_score", eval_res)
        self.assertIn("heatmap", eval_res)
        self.assertIn("failures", eval_res)
        self.assertTrue(Path(eval_res["out_dir"]).is_relative_to(self.tmp_root / "results"))

        # 确认未污染仓库 results/ 与 judgements/
        repo_results_after = set((REPO_ROOT / "results").iterdir()) if (REPO_ROOT / "results").is_dir() else set()
        repo_judgements_after = (
            set((REPO_ROOT / "judgements").iterdir()) if (REPO_ROOT / "judgements").is_dir() else set()
        )
        self.assertEqual(repo_results_before, repo_results_after)
        self.assertEqual(repo_judgements_before, repo_judgements_after)

        # 再跑一次未命名运行，用于 compare_runs 与 official_only 筛选
        eval_res_2, is_err = self.client.call_tool(
            "agentlens_run_eval",
            {"path": str(REPO_ROOT / "cases"), "adapter": "campus_copilot"},
        )
        self.assertFalse(is_err, eval_res_2)
        run_id_2 = eval_res_2["run_id"]

        # 3. agentlens_query_runs
        runs_all, is_err = self.client.call_tool(
            "agentlens_query_runs",
            {"adapter": "campus_copilot", "official_only": False, "limit": 10},
        )
        self.assertFalse(is_err, runs_all)
        self.assertEqual(runs_all["total_matched"], 2)
        self.assertEqual({r["run_id"] for r in runs_all["runs"]}, {run_id_1, run_id_2})

        runs_official, is_err = self.client.call_tool(
            "agentlens_query_runs",
            {"official_only": True, "limit": 10},
        )
        self.assertFalse(is_err, runs_official)
        self.assertEqual(runs_official["total_matched"], 1)
        self.assertEqual(runs_official["runs"][0]["run_id"], run_id_1)

        # 4. agentlens_query_traces
        traces_res, is_err = self.client.call_tool(
            "agentlens_query_traces",
            {"run_id": run_id_1, "limit": 50},
        )
        self.assertFalse(is_err, traces_res)
        self.assertGreaterEqual(traces_res["count"], 3)
        first_trace_row = traces_res["traces"][0]

        # 5. agentlens_get_trace
        full_trace, is_err = self.client.call_tool(
            "agentlens_get_trace",
            {
                "run_id": run_id_1,
                "case_id": first_trace_row["case_id"],
                "turn": first_trace_row["turn"],
            },
        )
        self.assertFalse(is_err, full_trace)
        self.assertEqual(full_trace["run_id"], run_id_1)
        self.assertEqual(full_trace["case_id"], first_trace_row["case_id"])
        self.assertIn("spans", full_trace)
        self.assertIn("verdict", full_trace)

        # 6. agentlens_compare_runs
        cmp_res, is_err = self.client.call_tool(
            "agentlens_compare_runs",
            {
                "baseline_run": run_id_1,
                "current_run": run_id_2,
                "max_regressions": 0,
                "latency_tolerance": 5.0,
            },
        )
        self.assertFalse(is_err, cmp_res)
        self.assertTrue(cmp_res["passed"])
        self.assertEqual(cmp_res["counts"]["regressed"], 0)
        self.assertIn("mcnemar_p", cmp_res)

        # 7. agentlens_reindex（rebuild + check_parity）
        reidx, is_err = self.client.call_tool(
            "agentlens_reindex",
            {"rebuild": True, "check": True},
        )
        self.assertFalse(is_err, reidx)
        self.assertEqual(Path(reidx["db_path"]).resolve(), self.index_db.resolve())
        self.assertTrue(reidx["sync"]["rebuilt"])
        self.assertIsNotNone(reidx["parity"])
        self.assertTrue(reidx["parity"]["ok"], reidx["parity"])
        self.assertEqual(reidx["parity"]["checked_runs"], 2)

    def test_import_otel_inject_faults_and_paired_verify(self) -> None:
        # 1. agentlens_import_otel
        otlp_file = self.tmp_root / "sample_otlp.json"
        otlp_file.write_text(
            json.dumps(_sample_otlp_payload("otel-mcp-01"), ensure_ascii=False),
            encoding="utf-8",
        )
        otel_out = self.tmp_root / "recordings" / "otel"
        imported, is_err = self.client.call_tool(
            "agentlens_import_otel",
            {"path": str(otlp_file), "out_dir": str(otel_out)},
        )
        self.assertFalse(is_err, imported)
        self.assertEqual(imported["count"], 1)
        self.assertTrue(Path(imported["files"][0]).is_file())

        # 2. agentlens_inject_faults（在临时目录构造最小套件 + tools.yaml + 录制）
        suite_dir = self.tmp_root / "cases" / "demo_suite"
        suite_dir.mkdir(parents=True, exist_ok=True)
        (suite_dir / "tools.yaml").write_text(
            (
                'version: "1"\n'
                "plan_tool: make_plan\n"
                "confusion_groups:\n"
                "  - [lookup_order, lookup_invoice]\n"
                "tools:\n"
                "  lookup_order:\n"
                '    description: "查询订单状态"\n'
                "    parameters:\n"
                "      type: object\n"
                "      required: [order_id]\n"
                "      properties:\n"
                "        order_id:\n"
                "          type: string\n"
                '          invalid_examples: ["BAD-999"]\n'
                "  lookup_invoice:\n"
                '    description: "查询发票状态"\n'
                "    parameters:\n"
                "      type: object\n"
                "      properties: {}\n"
            ),
            encoding="utf-8",
        )
        (suite_dir / "order_01.yaml").write_text(
            (
                "id: order_01\n"
                "title: 查询订单状态\n"
                "dimension: tool_use\n"
                "input:\n"
                "  messages:\n"
                "    - role: user\n"
                "      content: 帮我查订单 ORD-100 的状态\n"
                "expect:\n"
                "  tools:\n"
                "    - name: lookup_order\n"
                "      args:\n"
                "        order_id:\n"
                "          equals: ORD-100\n"
                "  answer_contains: ['已发货']\n"
            ),
            encoding="utf-8",
        )
        rec_dir = self.tmp_root / "recordings" / "demo_suite"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "order_01.json").write_text(
            json.dumps(
                {
                    "format": 1,
                    "replies": [
                        {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "name": "make_plan",
                                    "arguments": json.dumps({"steps": ["lookup_order(order_id=ORD-100)"]}, ensure_ascii=False),
                                },
                            ],
                        },
                        {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "c2",
                                    "name": "lookup_order",
                                    "arguments": json.dumps({"order_id": "ORD-100"}, ensure_ascii=False),
                                },
                            ],
                        },
                        {
                            "content": "订单 ORD-100 当前状态为已发货。",
                            "tool_calls": [],
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        inj_out = self.tmp_root / "cases" / "calibration"
        inj_res, is_err = self.client.call_tool(
            "agentlens_inject_faults",
            {
                "cases_path": str(suite_dir),
                "recordings_dir": str(rec_dir),
                "out_dir": str(inj_out),
            },
        )
        self.assertFalse(is_err, inj_res)
        self.assertGreater(inj_res["generated"], 0)
        self.assertTrue(Path(inj_res["mutant_recordings_dir"]).is_relative_to(self.tmp_root))

        # 3. agentlens_paired_verify（三臂：baseline fail, candidate pass, control fail -> fixed）
        results_dir = self.tmp_root / "results"
        _write_synthetic_run(results_dir, "run-base", {"c1": ("fail", "L3"), "c2": ("pass", None)})
        _write_synthetic_run(results_dir, "run-cand", {"c1": ("pass", None), "c2": ("pass", None)})
        _write_synthetic_run(results_dir, "run-ctrl", {"c1": ("fail", "L3"), "c2": ("pass", None)})

        paired_res, is_err = self.client.call_tool(
            "agentlens_paired_verify",
            {
                "baseline_run": "run-base",
                "candidate_run": "run-cand",
                "control_run": "run-ctrl",
                "threshold": 2,
            },
        )
        self.assertFalse(is_err, paired_res)
        self.assertEqual(paired_res["paired"]["summary"]["fixed"], 1)
        self.assertEqual(paired_res["verification"]["verdict"], "fixed")
        self.assertEqual(paired_res["verification"]["n"], 2)

        # 缺对照臂 -> 强制 insufficient / inconclusive
        missing_ctrl, is_err = self.client.call_tool(
            "agentlens_paired_verify",
            {
                "baseline_run": "run-base",
                "candidate_run": "run-cand",
                "control_run": None,
            },
        )
        self.assertFalse(is_err, missing_ctrl)
        self.assertEqual(missing_ctrl["paired"]["missing_arms"], ["control"])
        self.assertEqual(missing_ctrl["verification"]["verdict"], "inconclusive")

    # -- agentlens_manage_agent（被测智能体注册表）--------------------------

    def _manage(self, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        return self.client.call_tool("agentlens_manage_agent", arguments)

    def _add_http_agent(self, agent_id: str, *, api_key: str | None = None) -> dict[str, Any]:
        """经 MCP 注册一个 http 智能体并生成脚手架；端点指向必然拒绝连接的本地端口。"""
        spec = {
            "id": agent_id,
            "name": "MCP 端到端智能体",
            "adapter_type": "http",
            "cases_dir": f"cases/{agent_id}",
            "recordings_dir": f"recordings/{agent_id}",
            "capabilities": ["generate"],
            "http": {"base_url": f"http://127.0.0.1:{_closed_local_port()}/v1", "model": "gpt-4.1-mini"},
        }
        added, is_err = self._manage(
            {"action": "add", "spec": spec, "api_key": api_key, "init_scaffold": True}
        )
        self.assertFalse(is_err, added)
        return added["agent"]

    def _results_run_dirs(self) -> set[str]:
        results_dir = self.tmp_root / "results"
        return {p.name for p in results_dir.iterdir()} if results_dir.is_dir() else set()

    def test_manage_agent_builtins_fallback_when_agents_dir_missing(self) -> None:
        self.assertFalse((self.tmp_root / "agents").exists())

        listed, is_err = self._manage({"action": "list"})
        self.assertFalse(is_err, listed)
        self.assertEqual(listed["count"], 1)
        agents = listed["agents"]
        self.assertEqual([a["id"] for a in agents], BUILTIN_AGENT_IDS)
        by_id = {a["id"]: a for a in agents}
        self.assertTrue(by_id["onegzus"]["protected"])
        for agent in agents:
            self.assertIsInstance(agent["has_secret"], bool)
            self.assertNotIn("api_key", agent)
            self.assertNotIn("api_key", agent["http"] or {})

        fetched, is_err = self._manage({"action": "get", "agent_id": "onegzus"})
        self.assertFalse(is_err, fetched)
        self.assertTrue(fetched["protected"])
        self.assertEqual(fetched["adapter_type"], "builtin")

        missing, is_err = self._manage({"action": "get", "agent_id": "ghost_bot"})
        self.assertTrue(is_err, missing)
        self.assertIn("未找到", missing["error"])

        # 只读操作不落盘：agents/ 依然不存在
        self.assertFalse((self.tmp_root / "agents").exists())

    def test_manage_agent_add_http_isolates_secret_and_scaffolds_cases(self) -> None:
        agent_id = "mcp_bot"
        secret = "sk-mcp-e2e-secret-do-not-leak-42"
        spec = {
            "id": agent_id,
            "name": "MCP 端到端智能体",
            "adapter_type": "http",
            "cases_dir": f"cases/{agent_id}",
            "recordings_dir": f"recordings/{agent_id}",
            "capabilities": ["generate"],
            "http": {
                "base_url": f"http://127.0.0.1:{_closed_local_port()}/v1",
                "model": "gpt-4.1-mini",
                "system_prompt": "你是售后客服助手。",
            },
        }

        added, is_err = self._manage(
            {"action": "add", "spec": spec, "api_key": secret, "init_scaffold": True}
        )
        self.assertFalse(is_err, added)
        self.assertTrue(added["created"])
        agent = added["agent"]
        self.assertEqual(agent["id"], agent_id)
        self.assertTrue(agent["has_secret"])
        self.assertEqual(agent["http"]["secret_ref"], f"{agent_id}_key")
        self.assertNotIn("api_key", agent)
        self.assertNotIn("api_key", agent["http"])
        self.assertNotIn(secret, json.dumps(added, ensure_ascii=False))

        # YAML 只留 secret_ref；明文只进 .local/agent_secrets.json（0600）
        yaml_text = (self.tmp_root / "agents" / f"{agent_id}.yaml").read_text(encoding="utf-8")
        self.assertNotIn(secret, yaml_text)
        self.assertIn(f"secret_ref: {agent_id}_key", yaml_text)
        secrets_file = self.tmp_root / ".local" / "agent_secrets.json"
        self.assertEqual(stat.S_IMODE(secrets_file.stat().st_mode), 0o600)
        self.assertEqual(json.loads(secrets_file.read_text(encoding="utf-8"))[f"{agent_id}_key"], secret)

        # list / get 只回 has_secret，不回明文
        listed, is_err = self._manage({"action": "list"})
        self.assertFalse(is_err, listed)
        self.assertNotIn(secret, json.dumps(listed, ensure_ascii=False))
        entry = {a["id"]: a for a in listed["agents"]}[agent_id]
        self.assertTrue(entry["has_secret"])
        fetched, is_err = self._manage({"action": "get", "agent_id": agent_id})
        self.assertFalse(is_err, fetched)
        self.assertNotIn(secret, json.dumps(fetched, ensure_ascii=False))
        self.assertTrue(fetched["has_secret"])

        # init_scaffold 生成的用例能过真实校验器；tools.yaml 能被真实加载器加载
        cases_dir = self.tmp_root / "cases" / agent_id
        tools_yaml = cases_dir / "tools.yaml"
        self.assertTrue((cases_dir / "smoke_001.yaml").is_file())
        self.assertTrue(tools_yaml.is_file())
        validated, is_err = self.client.call_tool(
            "agentlens_validate_cases", {"path": str(cases_dir)}
        )
        self.assertFalse(is_err, validated)
        self.assertTrue(validated["ok"])
        self.assertEqual(validated["count"], 1)
        self.assertEqual([c["id"] for c in validated["cases"]], [f"{agent_id}_smoke_001"])
        from agentlens.tool_catalog import load_tool_catalog  # 局部导入：本文件以子进程 E2E 为主

        self.assertEqual(load_tool_catalog(tools_yaml).version, "1")

        # 连通性 test：用例目录已校验通过；端点不可达 -> ok=false（非 isError），且不回显密钥
        probed, is_err = self._manage({"action": "test", "agent_id": agent_id})
        self.assertFalse(is_err, probed)
        self.assertFalse(probed["ok"])
        self.assertTrue(probed["cases_ok"])
        self.assertEqual(probed["cases_count"], 1)
        self.assertNotIn(secret, json.dumps(probed, ensure_ascii=False))

        # 明文密钥误填进 spec（顶层 / http 段）：拒绝入库，错误消息指出字段但不回显密钥
        for where in ("spec", "http"):
            with self.subTest(misplaced_in=where):
                bad_spec = dict(spec, id="echo_bot", cases_dir="cases/echo_bot",
                                recordings_dir="recordings/echo_bot")
                bad_spec["http"] = dict(spec["http"])
                target: dict[str, Any] = bad_spec if where == "spec" else bad_spec["http"]
                target["api_key"] = secret
                rejected, is_err = self._manage({"action": "add", "spec": bad_spec})
                self.assertTrue(is_err, rejected)
                self.assertIn("api_key", rejected["error"])
                self.assertNotIn(secret, json.dumps(rejected, ensure_ascii=False))
        self.assertFalse((self.tmp_root / "agents" / "echo_bot.yaml").exists())

    def test_manage_agent_disable_blocks_run_eval_until_reenabled(self) -> None:
        agent_id = "gated_bot"
        self._add_http_agent(agent_id)
        cases_path = str(self.tmp_root / "cases" / agent_id)
        runs_before = self._results_run_dirs()

        # 停用后：即使显式传 path 也必须拒绝，且不产生任何运行目录
        disabled, is_err = self._manage({"action": "disable", "agent_id": agent_id})
        self.assertFalse(is_err, disabled)
        self.assertFalse(disabled["enabled"])
        for arguments in ({"adapter": agent_id}, {"adapter": agent_id, "path": cases_path}):
            with self.subTest(arguments=arguments):
                blocked, is_err = self.client.call_tool("agentlens_run_eval", arguments)
                self.assertTrue(is_err, blocked)
                self.assertIn("已停用", blocked["error"])
        self.assertEqual(self._results_run_dirs(), runs_before)
        fetched, is_err = self._manage({"action": "get", "agent_id": agent_id})
        self.assertFalse(is_err, fetched)
        self.assertFalse(fetched["enabled"])

        # 启用后恢复：用例目录取自注册表 cases_dir，trace 的 adapter 即 agent_id
        enabled, is_err = self._manage({"action": "enable", "agent_id": agent_id})
        self.assertFalse(is_err, enabled)
        self.assertTrue(enabled["enabled"])
        eval_res, is_err = self.client.call_tool("agentlens_run_eval", {"adapter": agent_id})
        self.assertFalse(is_err, eval_res)
        self.assertEqual(eval_res["adapter"], agent_id)
        traces, is_err = self.client.call_tool(
            "agentlens_query_traces", {"run_id": eval_res["run_id"], "limit": 50}
        )
        self.assertFalse(is_err, traces)
        self.assertEqual(traces["count"], 1)
        self.assertEqual(traces["traces"][0]["adapter"], agent_id)
        self.assertEqual(traces["traces"][0]["case_id"], f"{agent_id}_smoke_001")

        # update 同样能切换 enabled
        patched, is_err = self._manage(
            {"action": "update", "agent_id": agent_id, "spec": {"enabled": False, "name": "改名后"}}
        )
        self.assertFalse(is_err, patched)
        self.assertFalse(patched["agent"]["enabled"])
        self.assertEqual(patched["agent"]["name"], "改名后")
        blocked, is_err = self.client.call_tool("agentlens_run_eval", {"adapter": agent_id})
        self.assertTrue(is_err, blocked)
        self.assertIn("已停用", blocked["error"])

        # 从未注册的 id 不能借 run_eval 运行
        unknown, is_err = self.client.call_tool(
            "agentlens_run_eval", {"adapter": "ghost_bot", "path": cases_path}
        )
        self.assertTrue(is_err, unknown)
        self.assertIn("未知适配器或未注册智能体", unknown["error"])

    def test_manage_agent_otel_agent_test_and_run_eval(self) -> None:
        """otel 类型对象经注册表接入：import-otel → test → run_eval 全链路（离线回放）。"""
        agent_id = "lg_bot"
        case_id = "otel-mcp-01"
        added, is_err = self._manage(
            {
                "action": "add",
                "spec": {
                    "id": agent_id,
                    "name": "研报助手",
                    "adapter_type": "otel",
                    "cases_dir": f"cases/{agent_id}",
                    "recordings_dir": f"recordings/{agent_id}",
                    "capabilities": ["tool_call", "observation", "generate"],
                    "otel": {"suite": "lg_demo", "plan_tool": "make_plan"},
                },
            }
        )
        self.assertFalse(is_err, added)
        self.assertEqual(added["agent"]["otel"], {"suite": "lg_demo", "plan_tool": "make_plan"})

        # agentlens_import_otel：OTLP → 离线录制，落在注册表声明目录的 suite 子目录下
        otlp_file = self.tmp_root / "raw_otlp.json"
        otlp_file.write_text(
            json.dumps(_sample_otlp_payload(case_id, with_plan=True), ensure_ascii=False),
            encoding="utf-8",
        )
        imported, is_err = self.client.call_tool(
            "agentlens_import_otel",
            {
                "path": str(otlp_file),
                "out_dir": str(self.tmp_root / "recordings" / agent_id),
                "suite": "lg_demo",
                "plan_tool": "make_plan",
            },
        )
        self.assertFalse(is_err, imported)
        recording = self.tmp_root / "recordings" / agent_id / "lg_demo" / f"{case_id}.json"
        self.assertEqual([Path(p).resolve() for p in imported["files"]], [recording.resolve()])

        cases_dir = self.tmp_root / "cases" / agent_id
        cases_dir.mkdir(parents=True, exist_ok=True)
        (cases_dir / f"{case_id}.yaml").write_text(
            "id: otel-mcp-01\n"
            "title: OTel 注册表回放\n"
            "dimension: tool_use\n"
            "difficulty: easy\n"
            "source: golden\n"
            "tags: [otel]\n"
            "input:\n"
            "  messages:\n"
            "    - role: user\n"
            "      content: 查下我本周的课表\n"
            "expect:\n"
            "  tools:\n"
            "    - name: get_schedule\n"
            "      args:\n"
            "        week:\n"
            "          equals: 1\n"
            "  answer_contains: ['高等数学']\n",
            encoding="utf-8",
        )

        # test：用例目录与录制目录都有效
        checked, is_err = self._manage({"action": "test", "agent_id": agent_id})
        self.assertFalse(is_err, checked)
        self.assertTrue(checked["ok"], checked)
        self.assertTrue(checked["cases_ok"])
        self.assertEqual(checked["cases_count"], 1)
        self.assertEqual(checked["recordings_count"], 1)

        # run_eval：trace 的 adapter 即 agent_id；判 pass 依赖 otel.suite（找到录制）
        # 与 otel.plan_tool（make_plan 识别为计划步骤）都被接入
        eval_res, is_err = self.client.call_tool("agentlens_run_eval", {"adapter": agent_id})
        self.assertFalse(is_err, eval_res)
        self.assertEqual(eval_res["adapter"], agent_id)
        self.assertEqual(eval_res["failures"], [])
        full, is_err = self.client.call_tool(
            "agentlens_get_trace",
            {"run_id": eval_res["run_id"], "case_id": case_id, "turn": 0},
        )
        self.assertFalse(is_err, full)
        self.assertEqual(full["adapter"], agent_id)
        self.assertEqual(full["status"], "ok")
        self.assertEqual(full["model"], "test-model")
        self.assertEqual(
            [s["span"] for s in full["spans"]], ["plan", "tool_call", "observation", "generate"]
        )
        self.assertEqual(full["verdict"]["rule"], "pass", full["verdict"])

    def test_manage_agent_remove_guards_and_confirmed_cleanup(self) -> None:
        # 回退态：受保护对象不可删；被拒绝的删除不触碰磁盘
        for arguments in (
            {"action": "remove", "agent_id": "onegzus"},
            {"action": "remove", "agent_id": "onegzus", "confirm_id": "onegzus",
             "delete_cases": True, "delete_recordings": True, "delete_results": True},
        ):
            with self.subTest(arguments=arguments):
                refused, is_err = self._manage(arguments)
                self.assertTrue(is_err, refused)
                self.assertIn("禁止删除", refused["error"])
        self.assertFalse((self.tmp_root / "agents").exists())

        # 可删对象：带密钥 + 脚手架 + 录制目录 + 一次真实运行
        agent_id = "doomed_bot"
        secret = "sk-mcp-e2e-doomed-secret-77"
        self._add_http_agent(agent_id, api_key=secret)
        recordings_dir = self.tmp_root / "recordings" / agent_id
        recordings_dir.mkdir(parents=True, exist_ok=True)
        (recordings_dir / f"{agent_id}_smoke_001.json").write_text("{}", encoding="utf-8")
        eval_res, is_err = self.client.call_tool("agentlens_run_eval", {"adapter": agent_id})
        self.assertFalse(is_err, eval_res)
        run_id = eval_res["run_id"]
        run_dir = self.tmp_root / "results" / run_id
        # 旁证：属于其它适配器的运行目录不能被误删
        decoy_run = _write_synthetic_run(
            self.tmp_root / "results", "run-decoy", {"c1": ("pass", None)}
        )
        config_yaml = self.tmp_root / "agents" / f"{agent_id}.yaml"
        secrets_file = self.tmp_root / ".local" / "agent_secrets.json"

        # 勾选清理但 confirm_id 不匹配：报错，配置与磁盘原样保留
        mismatch, is_err = self._manage(
            {"action": "remove", "agent_id": agent_id, "confirm_id": "wrong_id", "delete_cases": True}
        )
        self.assertTrue(is_err, mismatch)
        self.assertIn("confirm_id", mismatch["error"])
        for path in (config_yaml, self.tmp_root / "cases" / agent_id, recordings_dir, run_dir, decoy_run):
            self.assertTrue(path.exists(), path)
        self.assertEqual(json.loads(secrets_file.read_text(encoding="utf-8"))[f"{agent_id}_key"], secret)
        listed, is_err = self._manage({"action": "list"})
        self.assertFalse(is_err, listed)
        self.assertIn(agent_id, [a["id"] for a in listed["agents"]])

        # confirm_id 正确：配置 + 勾选的磁盘路径 + 仅属于它的历史运行被清理
        removed, is_err = self._manage(
            {"action": "remove", "agent_id": agent_id, "confirm_id": agent_id,
             "delete_cases": True, "delete_recordings": True, "delete_results": True}
        )
        self.assertFalse(is_err, removed)
        self.assertTrue(removed["deleted"])
        self.assertTrue(removed["config_removed"])
        self.assertEqual(removed["deleted_results"], [run_id])
        self.assertEqual(
            sorted(removed["deleted_paths"]),
            sorted([f"cases/{agent_id}", f"recordings/{agent_id}", f"results/{run_id}"]),
        )
        for path in (config_yaml, self.tmp_root / "cases" / agent_id, recordings_dir, run_dir):
            self.assertFalse(path.exists(), path)
        self.assertTrue(decoy_run.exists())
        self.assertNotIn(secret, secrets_file.read_text(encoding="utf-8"))
        gone, is_err = self._manage({"action": "get", "agent_id": agent_id})
        self.assertTrue(is_err, gone)
        self.assertIn("未找到", gone["error"])

        # 删完之后内置对象仍在，受保护对象依然不可删
        listed, is_err = self._manage({"action": "list"})
        self.assertFalse(is_err, listed)
        self.assertEqual([a["id"] for a in listed["agents"]], BUILTIN_AGENT_IDS)
        refused, is_err = self._manage(
            {"action": "remove", "agent_id": "onegzus", "confirm_id": "onegzus"}
        )
        self.assertTrue(is_err, refused)
        self.assertIn("禁止删除", refused["error"])

    def test_manage_agent_rejects_bad_calls_without_crashing(self) -> None:
        unknown, is_err = self._manage({"action": "detonate"})
        self.assertTrue(is_err, unknown)
        self.assertIn("未知 action", unknown["error"])

        # 缺 action / 缺 agent_id / 缺 spec / spec 类型错误 / 未知参数，全部 isError
        for arguments in (
            {},
            {"action": "get"},
            {"action": "update", "spec": {"name": "x"}},
            {"action": "enable"},
            {"action": "disable"},
            {"action": "remove"},
            {"action": "test"},
            {"action": "add", "agent_id": "x_bot"},
            {"action": "add", "spec": "not-an-object"},
            {"action": "list", "unexpected_flag": True},
        ):
            with self.subTest(arguments=arguments):
                payload, is_err = self._manage(arguments)
                self.assertTrue(is_err, payload)
                self.assertTrue(payload["error"])

        # 对不存在的智能体做 get / update / enable / disable / remove / test
        for action in ("get", "update", "enable", "disable", "remove", "test"):
            with self.subTest(action=action):
                payload, is_err = self._manage(
                    {"action": action, "agent_id": "ghost_bot", "spec": {"name": "x"}}
                )
                self.assertTrue(is_err, payload)
                self.assertIn("未找到", payload["error"])

        # 服务进程仍然存活且可正常响应
        self.assertIsNone(self.client.proc.poll())
        pong = self.client.request("ping")
        self.assertEqual(pong["result"], {})
        listed, is_err = self._manage({"action": "list"})
        self.assertFalse(is_err, listed)
        self.assertEqual(listed["count"], 1)

    def test_manage_agent_reports_broken_config_file_without_crashing(self) -> None:
        """手改坏的 agents/*.yaml：list 照常返回并在 errors 里报告；定向 get / run_eval 报错并指出文件。"""
        agents_dir = self.tmp_root / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        (agents_dir / "broken_bot.yaml").write_text("id: broken_bot\nname: [unclosed\n", encoding="utf-8")

        listed, is_err = self._manage({"action": "list"})
        self.assertFalse(is_err, listed)
        self.assertEqual(listed["count"], 0)
        self.assertEqual([e["file"] for e in listed["errors"]], ["broken_bot.yaml"])
        self.assertIn("broken_bot.yaml", listed["errors"][0]["message"])

        payload, is_err = self._manage({"action": "get", "agent_id": "broken_bot"})
        self.assertTrue(is_err, payload)
        self.assertIn("broken_bot.yaml", payload["error"])

        payload, is_err = self.client.call_tool("agentlens_run_eval", {"adapter": "broken_bot", "path": "cases"})
        self.assertTrue(is_err, payload)
        self.assertIn("broken_bot.yaml", payload["error"])

        # 服务进程仍然存活
        self.assertIsNone(self.client.proc.poll())
        self.assertEqual(self.client.request("ping")["result"], {})

    def test_error_handling_keeps_server_alive(self) -> None:
        # 1. 未知工具
        payload, is_err = self.client.call_tool("nonexistent_tool", {})
        self.assertTrue(is_err)
        self.assertEqual(payload["code"], "unknown_tool")

        # 2. 缺失必填参数
        payload, is_err = self.client.call_tool("agentlens_validate_cases", {})
        self.assertTrue(is_err)
        self.assertIn("path", payload["error"])

        # 3. 未知参数
        payload, is_err = self.client.call_tool(
            "agentlens_query_runs",
            {"unknown_flag": 123},
        )
        self.assertTrue(is_err)
        self.assertIn("unknown_flag", payload["error"])

        # 4. 非法参数值（不存在路径）
        payload, is_err = self.client.call_tool(
            "agentlens_validate_cases",
            {"path": str(self.tmp_root / "does_not_exist.yaml")},
        )
        self.assertTrue(is_err)

        # 5. 非法 JSON-RPC 方法
        resp = self.client.request("unknown/method")
        self.assertIn("error", resp)
        self.assertEqual(resp["error"]["code"], -32601)

        # 6. 非法 JSON 文本 -> -32700 解析错误
        self.client.send_raw("{broken json")
        parse_err = self.client.read_response()
        self.assertIn("error", parse_err)
        self.assertEqual(parse_err["error"]["code"], -32700)

        # 7. 服务在经历上述全部错误后依然存活并可正常响应 ping
        pong = self.client.request("ping")
        self.assertEqual(pong["result"], {})

    # -- list_alerts / list_policies / start_policy_loop ---------------------

    def test_list_alerts_filters_and_never_leaks_raw_payload(self) -> None:
        from agentlens.policy.alerts import AlertStore
        from agentlens.policy.redaction import RawPayloadStore

        raw_secret = "sk-mcp-ultra-secret-raw-token-987654321"
        raw_private = "-----BEGIN OPENSSH PRIVATE KEY----- SUPER_SENSITIVE_BODY"
        raw_store = RawPayloadStore(self.tmp_root / ".local" / "alert_raw")
        alert_store = AlertStore(self.tmp_root / "reviews" / "alerts.jsonl", raw_store=raw_store)

        a1 = alert_store.create_alert(
            agent_id="campus-agent",
            source="proxy",
            policy_id="intranet-reverse-proxy",
            severity="critical",
            action_taken="block_session",
            redacted_summary="检测到高危命令 frpc -c /tmp/frp.ini 伴随密钥 sk-mcp-ultra-secret-raw-token-987654321",
            session_id="sess-001",
            actor_id="alice",
            raw_payload={"command": "frpc -c /tmp/frp.ini", "secret": raw_secret, "key": raw_private},
            created_at="2026-12-25T02:00:00Z",
        )
        a2 = alert_store.create_alert(
            agent_id="dev-agent",
            source="hook",
            policy_id="secret-and-exfil",
            severity="high",
            action_taken="refuse",
            redacted_summary="尝试读取 ~/.ssh/id_rsa",
            session_id="sess-002",
            actor_id="bob",
            raw_payload={"file": "~/.ssh/id_rsa", "content": raw_private},
            created_at="2026-12-25T03:00:00Z",
        )
        alert_store.update_status(a2["alert_id"], "confirmed_violation", operator="admin")

        # 默认查询：返回全部 2 条，按时间倒序，且绝不泄露 raw_ref 路径或敏感原文
        res, is_err = self.client.call_tool("list_alerts", {})
        self.assertFalse(is_err, res)
        self.assertEqual(res["count"], 2)
        self.assertEqual([item["alert_id"] for item in res["alerts"]], [a2["alert_id"], a1["alert_id"]])
        serialized = json.dumps(res, ensure_ascii=False)
        self.assertNotIn(raw_secret, serialized)
        self.assertNotIn(raw_private, serialized)
        self.assertNotIn(a1["raw_ref"], serialized)
        self.assertNotIn(a2["raw_ref"], serialized)
        for item in res["alerts"]:
            self.assertNotIn("raw_ref", item)
            self.assertTrue(item["has_raw"])

        # 按 severity + policy_id + status + limit 筛选
        by_sev, is_err = self.client.call_tool("list_alerts", {"severity": "critical"})
        self.assertFalse(is_err, by_sev)
        self.assertEqual([i["alert_id"] for i in by_sev["alerts"]], [a1["alert_id"]])

        by_policy, is_err = self.client.call_tool("list_alerts", {"policy_id": "secret-and-exfil"})
        self.assertFalse(is_err, by_policy)
        self.assertEqual([i["alert_id"] for i in by_policy["alerts"]], [a2["alert_id"]])

        by_status, is_err = self.client.call_tool("list_alerts", {"status": "confirmed_violation"})
        self.assertFalse(is_err, by_status)
        self.assertEqual([i["alert_id"] for i in by_status["alerts"]], [a2["alert_id"]])

        by_limit, is_err = self.client.call_tool("list_alerts", {"limit": 1})
        self.assertFalse(is_err, by_limit)
        self.assertEqual(by_limit["count"], 1)
        self.assertEqual(by_limit["alerts"][0]["alert_id"], a2["alert_id"])

        # 非法筛选参数返回 isError 且服务保持存活
        bad, is_err = self.client.call_tool("list_alerts", {"severity": "extreme"})
        self.assertTrue(is_err, bad)
        self.assertEqual(self.client.request("ping")["result"], {})

    def test_list_policies_seeds_four_builtin_presets(self) -> None:
        self.assertFalse((self.tmp_root / "policies").exists())

        res, is_err = self.client.call_tool("list_policies", {})
        self.assertFalse(is_err, res)
        self.assertEqual(res["count"], 6)
        by_id = {p["id"]: p for p in res["policies"]}
        self.assertEqual(
            set(by_id.keys()),
            {
                "intranet-reverse-proxy",
                "secret-and-exfil",
                "off-topic-misuse",
                "sensitive-boundary",
                "secret-read-then-exfil",
                "multi-turn-probing",
            },
        )
        expected_fields = {"id", "name", "version", "enabled", "mode", "severity", "action", "semantic_enabled"}
        for item in res["policies"]:
            self.assertEqual(set(item.keys()), expected_fields)
            self.assertEqual(item["version"], 1)
            self.assertIsInstance(item["enabled"], bool)
            self.assertIsInstance(item["semantic_enabled"], bool)

        self.assertEqual(by_id["intranet-reverse-proxy"]["mode"], "enforce")
        self.assertEqual(by_id["intranet-reverse-proxy"]["action"], "block_session")
        self.assertEqual(by_id["off-topic-misuse"]["mode"], "shadow")
        self.assertTrue(by_id["off-topic-misuse"]["semantic_enabled"])

    def test_start_policy_loop_creates_triage_record(self) -> None:
        res, is_err = self.client.call_tool(
            "start_policy_loop",
            {
                "policy_id": "intranet-reverse-proxy",
                "alert_ids": ["alrt_001", "alrt_002"],
            },
        )
        self.assertFalse(is_err, res)
        loop_id = res["loop_id"]
        self.assertTrue(loop_id.startswith("ploop_"))
        self.assertEqual(res["kind"], "policy_tuning")
        self.assertEqual(res["policy_id"], "intranet-reverse-proxy")
        self.assertEqual(res["stage"], "triage")
        self.assertEqual(res["status"], "open")
        self.assertEqual(res["triage"]["alert_ids"], ["alrt_001", "alrt_002"])

        loop_file = self.tmp_root / "reviews" / "loops" / f"{loop_id}.json"
        self.assertTrue(loop_file.is_file())
        saved = json.loads(loop_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["id"], loop_id)
        self.assertEqual(saved["kind"], "policy_tuning")

        # 不存在的策略 ID -> 返回 isError，服务仍存活
        missing, is_err = self.client.call_tool(
            "start_policy_loop",
            {"policy_id": "nonexistent-policy-id"},
        )
        self.assertTrue(is_err, missing)
        self.assertIn("策略不存在", missing["error"])
        self.assertEqual(self.client.request("ping")["result"], {})


if __name__ == "__main__":
    unittest.main()
