"""注册表 judge_profile 与 LLM 裁判的联动（CLI / MCP），以及「只查缓存」模式，全程离线。

裁判模型用本地 mock 端点替代（不触网），裁判缓存目录指向临时目录（不写仓库 judgements/）。
「用的是哪个 profile」看两处可观测结果：mock 端点收到的提示词里有没有 campus 独有的时间上下文
规则，以及写出的缓存记录里的 profile 字段。

Web 端（/api/run）的同名断言在 tests/test_agents_api.py 里。
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

import agentlens.judge.llm as judge_llm
import agentlens.runner as runner
from agentlens.cases import load_cases
from agentlens.cli import main as cli_main
from agentlens.mcp_server import AgentLensMCPServer
from agentlens.registry import AgentRegistry

# campus Profile 独有的附加规则；general 没有这一条
CAMPUS_ONLY_RULE = "时间上下文以材料中的"


def _question(agent_id: str) -> str:
    """每个对象用不同的提问，保证不同对象 / 不同 profile 的裁判缓存键互不相同。"""
    return f"{agent_id}：今天的高数课在哪个教室"
CASE_ID = "judge_probe_001"


class _MockJudgeEndpoint:
    """本地最小 OpenAI 兼容裁判端点：记录收到的请求体，固定回复「忠实，5 分」。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                parent.requests.append(json.loads(raw or b"{}"))
                content = json.dumps({"faithful": True, "score": 5, "issues": []})
                body = json.dumps(
                    {
                        "id": "chatcmpl-judge-mock",
                        "model": "mock-judge",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": content},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def last_user_prompt(self) -> str:
        return self.requests[-1]["messages"][1]["content"]

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class RegistryJudgeProfileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agentlens_judge_profile_")
        self.root = Path(self._tmp.name).resolve()
        self.cache_dir = self.root / "judgements-cache"
        self.registry = AgentRegistry(self.root)
        self.judge = _MockJudgeEndpoint()

    def tearDown(self) -> None:
        self.judge.stop()
        self._tmp.cleanup()

    # -- 夹具 ------------------------------------------------------------

    def _question(self, agent_id: str) -> str:
        return _question(agent_id)

    def _add_agent(self, agent_id: str, *, profile: str) -> None:
        self.registry.create_agent(
            {
                "id": agent_id,
                "name": "裁判联动探针",
                "adapter_type": "http",
                "cases_dir": f"cases/{agent_id}",
                "recordings_dir": f"recordings/{agent_id}",
                "capabilities": ["generate"],
                "judge_profile": profile,
                "http": {"base_url": "http://127.0.0.1:9/v1", "model": "gpt-4.1-mini"},
            }
        )
        cases_dir = self.root / "cases" / agent_id
        cases_dir.mkdir(parents=True, exist_ok=True)
        # 带 rubric 的用例：没有工具观测时，LLM 裁判只在有 rubric 的情况下才介入
        (cases_dir / f"{CASE_ID}.yaml").write_text(
            "id: judge_probe_001\n"
            "title: 裁判 Profile 联动探针\n"
            "dimension: functional_accuracy\n"
            "difficulty: easy\n"
            "source: golden\n"
            "tags: [judge_probe]\n"
            "input:\n"
            "  messages:\n"
            f"    - role: user\n"
            f"      content: {self._question(agent_id)}\n"
            "expect:\n"
            "  mode: contains\n"
            "  rubric: 回答必须与工具观测一致\n",
            encoding="utf-8",
        )
        recordings_dir = self.root / "recordings" / agent_id
        recordings_dir.mkdir(parents=True, exist_ok=True)
        (recordings_dir / f"{CASE_ID}.json").write_text(
            json.dumps(
                {
                    "format": "agentlens-http-v1",
                    "case_id": CASE_ID,
                    "model": "gpt-4.1-mini",
                    "request": {"model": "gpt-4.1-mini", "messages": []},
                    "response": {
                        "id": "chatcmpl-probe",
                        "model": "gpt-4.1-mini",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "今天的高数课在教一 301。"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
                    },
                    "latency_ms": 8.0,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    @contextlib.contextmanager
    def _offline_judge(self) -> Iterator[None]:
        """裁判配置指向本地 mock，缓存目录指向临时目录。"""
        config = judge_llm.JudgeConfig(
            api_key="sk-mock-judge", model="mock-judge", base_url=self.judge.base_url
        )
        with (
            mock.patch.object(runner, "CACHE_DIR", self.cache_dir),
            mock.patch.object(judge_llm.JudgeConfig, "load", return_value=config),
        ):
            yield

    def _cache_records(self) -> list[dict[str, Any]]:
        files = sorted(self.cache_dir.glob("*.json")) if self.cache_dir.is_dir() else []
        return [json.loads(p.read_text(encoding="utf-8")) for p in files]

    def _cli_run(self, agent_id: str, *extra: str) -> int:
        argv = ["run", "--root", str(self.root), "--adapter", agent_id, "--out", str(self.root / "results"), *extra]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = cli_main(argv)
        self.last_output = buf.getvalue()
        self.assertEqual(code, 0, buf.getvalue())
        return code

    def _latest_run_traces(self) -> list[dict[str, Any]]:
        """最近一次运行落盘的 trace（结果目录与 CLI / MCP 的输出目录相同）。"""
        files = sorted((self.root / "results").glob("*/traces.jsonl"), key=lambda p: p.stat().st_mtime_ns)
        self.assertTrue(files, "还没有任何运行落盘")
        lines = files[-1].read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    @contextlib.contextmanager
    def _cache_only_guard(self) -> Iterator[None]:
        """缓存目录指向临时目录；裁判配置一旦被加载就直接报错，用来证明「只查缓存」不联网。"""
        with (
            mock.patch.object(runner, "CACHE_DIR", self.cache_dir),
            mock.patch.object(
                judge_llm.JudgeConfig, "load",
                side_effect=AssertionError("只查缓存模式不得加载裁判配置"),
            ),
        ):
            yield

    # -- 用例 ------------------------------------------------------------

    def test_cli_run_takes_judge_profile_from_registry_unless_overridden(self) -> None:
        self._add_agent("general_bot", profile="general")
        self._add_agent("campus_bot", profile="campus")
        with self._offline_judge():
            # 注册表 general：提示词没有 campus 独有规则，缓存记录落在 general 命名空间
            self._cli_run("general_bot", "--llm-judge")
            self.assertEqual(len(self.judge.requests), 1)
            self.assertNotIn(CAMPUS_ONLY_RULE, self.judge.last_user_prompt())
            (record,) = self._cache_records()
            self.assertEqual(record["profile"], "general")

            # 注册表 campus：提示词带上 campus 独有规则
            self._cli_run("campus_bot", "--llm-judge")
            self.assertEqual(len(self.judge.requests), 2)
            self.assertIn(CAMPUS_ONLY_RULE, self.judge.last_user_prompt())
            profiles = sorted(r["profile"] for r in self._cache_records())
            self.assertEqual(profiles, ["campus", "general"])

            # 显式 --judge-profile 优先于注册表：新证据键 -> 必然发起一次新的裁判请求
            self._cli_run("general_bot", "--llm-judge", "--judge-profile", "campus")
            self.assertEqual(len(self.judge.requests), 3)
            self.assertIn(self._question("general_bot"), self.judge.last_user_prompt())
            self.assertIn(CAMPUS_ONLY_RULE, self.judge.last_user_prompt())
            overridden = [r for r in self._cache_records() if r["profile"] == "campus"]
            self.assertEqual(len(overridden), 2)

            # 再跑一次同样的组合：命中刚写出的缓存，不再请求裁判模型
            self._cli_run("general_bot", "--llm-judge", "--judge-profile", "campus")
            self.assertEqual(len(self.judge.requests), 3)
            self.assertEqual(len(self._cache_records()), 3)

            # 不开 --llm-judge：不触裁判端点，也不写缓存
            requests_before = len(self.judge.requests)
            self._cli_run("general_bot")
            self.assertEqual(len(self.judge.requests), requests_before)
            self.assertEqual(len(self._cache_records()), 3)

    def test_cli_run_never_touches_the_repo_judgements_dir(self) -> None:
        self._add_agent("general_bot", profile="general")
        repo_judgements = judge_llm.CACHE_DIR
        before = {p.name for p in repo_judgements.glob("*.json")}
        with self._offline_judge():
            self._cli_run("general_bot", "--llm-judge")
        self.assertEqual({p.name for p in repo_judgements.glob("*.json")}, before)
        self.assertEqual(len(self._cache_records()), 1)

    def test_mcp_run_eval_takes_judge_profile_from_registry_unless_overridden(self) -> None:
        self._add_agent("general_bot", profile="general")
        self._add_agent("campus_bot", profile="campus")
        server = AgentLensMCPServer(root=self.root, index_db=self.root / ".local" / "index.db")
        with self._offline_judge():
            res = server.tool_run_eval(adapter="general_bot", llm_judge=True)
            self.assertFalse(res["summary"]["errors"])
            self.assertNotIn(CAMPUS_ONLY_RULE, self.judge.last_user_prompt())
            (record,) = self._cache_records()
            self.assertEqual(record["profile"], "general")
            self.assertEqual(record["case_id"], CASE_ID)

            server.tool_run_eval(adapter="campus_bot", llm_judge=True)
            self.assertEqual(len(self.judge.requests), 2)
            self.assertIn(self._question("campus_bot"), self.judge.last_user_prompt())
            self.assertIn(CAMPUS_ONLY_RULE, self.judge.last_user_prompt())

            server.tool_run_eval(adapter="general_bot", llm_judge=True, judge_profile="campus")
            self.assertEqual(len(self.judge.requests), 3)
            self.assertIn(self._question("general_bot"), self.judge.last_user_prompt())
            self.assertIn(CAMPUS_ONLY_RULE, self.judge.last_user_prompt())

            # llm_judge=False：不触裁判端点
            requests_before = len(self.judge.requests)
            server.tool_run_eval(adapter="general_bot", llm_judge=False)
            self.assertEqual(len(self.judge.requests), requests_before)

    # -- 只查缓存 ---------------------------------------------------------

    def test_cli_judge_cache_only_never_loads_config_nor_calls_endpoint(self) -> None:
        self._add_agent("general_bot", profile="general")

        # 缓存为空 + 只查缓存：不加载裁判配置、不请求端点、不写缓存，条目只标记降级
        with self._cache_only_guard():
            self._cli_run("general_bot", "--llm-judge", "--judge-cache-only")
        self.assertEqual(self.judge.requests, [])
        self.assertEqual(self._cache_records(), [])
        self.assertIn("LLM 裁判降级 1 条", self.last_output)
        self.assertIn("只查缓存模式", self.last_output)
        self.assertIn("--judge-cache-only", self.last_output)  # 复现命令保留该参数
        (trace,) = self._latest_run_traces()
        self.assertTrue(trace["verdict"]["judge_degraded"])
        self.assertEqual([c for c in trace["verdict"]["checks"] if c["check"] == "llm_faithfulness"], [])

        with self._offline_judge():
            # 不带该参数：未命中即请求裁判模型并写出缓存
            self._cli_run("general_bot", "--llm-judge")
            self.assertEqual(len(self.judge.requests), 1)
            self.assertNotIn("LLM 裁判降级", self.last_output)
            self.assertNotIn("--judge-cache-only", self.last_output)
            (trace,) = self._latest_run_traces()
            self.assertFalse(trace["verdict"]["judge_degraded"])
            self.assertEqual(len([c for c in trace["verdict"]["checks"] if c["check"] == "llm_faithfulness"]), 1)

        # 再以只查缓存模式重跑：命中刚写出的缓存，不联网也不降级
        with self._cache_only_guard():
            self._cli_run("general_bot", "--llm-judge", "--judge-cache-only")
        self.assertEqual(len(self.judge.requests), 1)
        self.assertNotIn("LLM 裁判降级", self.last_output)
        self.assertEqual(len(self._cache_records()), 1)
        (trace,) = self._latest_run_traces()
        self.assertFalse(trace["verdict"]["judge_degraded"])

    def test_mcp_judge_cache_only_never_loads_config_nor_calls_endpoint(self) -> None:
        self._add_agent("general_bot", profile="general")
        server = AgentLensMCPServer(root=self.root, index_db=self.root / ".local" / "index.db")

        with self._cache_only_guard():
            server.tool_run_eval(adapter="general_bot", llm_judge=True, judge_cache_only=True)
        self.assertEqual(self.judge.requests, [])
        self.assertEqual(self._cache_records(), [])
        (trace,) = self._latest_run_traces()
        self.assertTrue(trace["verdict"]["judge_degraded"])

        # 默认不带该参数：行为不变，未命中即请求裁判模型
        with self._offline_judge():
            server.tool_run_eval(adapter="general_bot", llm_judge=True)
        self.assertEqual(len(self.judge.requests), 1)
        self.assertEqual(len(self._cache_records()), 1)


class BuiltinJudgeCacheHitTest(unittest.TestCase):
    """内置对象配置的 judge_profile 必须命中仓库里的历史裁判缓存。

    547 条 judgements/ 全部在 campus 命名空间。library / dsh 若配置成 general，开 LLM 裁判时历史
    缓存全部未命中：会真实调用裁判模型、向 judgements/ 写入新文件，裁决标准也会变。
    本测试用只查缓存模式回放，全程离线，对 judgements/ 只读。
    """

    REPO_ROOT = Path(__file__).resolve().parents[1]

    def _replay_cache_only(self, agent_id: str) -> tuple[int, int]:
        """回放该对象的全部用例并统计 (用上 LLM 裁判的条数, 降级条数)。"""
        from agentlens.adapters.dsh import DshAdapter
        from agentlens.adapters.library import LibraryAdapter

        adapter_map = {
            "library": (LibraryAdapter(record=False), "cases/library", "recordings/library"),
            "dsh": (DshAdapter(record=False), "cases/dsh", "recordings/dsh"),
        }
        adapter, cases_rel, rec_rel = adapter_map[agent_id]
        if not (self.REPO_ROOT / rec_rel).is_dir():
            self.skipTest(f"仓库缺少 {agent_id} 的录制数据")
        cache_dir = judge_llm.CACHE_DIR
        before = {p.name for p in cache_dir.glob("*.json")}
        with tempfile.TemporaryDirectory(prefix="agentlens_cache_hit_") as tmp:
            result = runner.run(
                load_cases(self.REPO_ROOT / cases_rel),
                adapter,
                out_dir=Path(tmp),
                llm_judge=True,
                judge_profile="campus",
                judge_cache_only=True,
            )
        self.assertEqual({p.name for p in cache_dir.glob("*.json")}, before, "只查缓存模式不得写入 judgements/")
        judged = sum(1 for _, t in result.pairs if any(c.check == "llm_faithfulness" for c in t.verdict.checks))
        degraded = sum(1 for _, t in result.pairs if t.verdict.judge_degraded)
        return judged, degraded

    def test_builtin_onegzus_uses_campus_profile_and_cache_hits(self) -> None:
        registry = AgentRegistry(self.REPO_ROOT)
        spec = registry.get_agent("onegzus")
        self.assertIsNotNone(spec, "onegzus 未注册")
        assert spec is not None
        self.assertEqual(spec.judge_profile, "campus")
        if not (self.REPO_ROOT / "judgements").is_dir():
            self.skipTest("仓库缺少历史裁判缓存 judgements/")
        # 下限取自 2026-12-22 的实测：library 11 条、dsh 8 条用到 LLM 裁判
        for agent_id, minimum in (("library", 11), ("dsh", 8)):
            with self.subTest(agent=agent_id):
                judged, degraded = self._replay_cache_only(agent_id)
                self.assertEqual(degraded, 0, f"{agent_id} 配置的 judge_profile 未命中历史裁判缓存")
                self.assertGreaterEqual(judged, minimum, f"{agent_id} 用上 LLM 裁判的条目少于预期")


if __name__ == "__main__":
    unittest.main()
