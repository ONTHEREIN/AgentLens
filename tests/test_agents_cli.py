"""CLI `agents` 子命令组与 `run --adapter <agent_id>` 的端到端测试。

每条用例都把工作区根目录指向临时目录（`--root <tmp>`），通过真实子进程
`.venv/bin/python -m agentlens ...` 校验退出码、输出与落盘文件；不读写仓库里真实的
`agents/`、`.local/agent_secrets.json`、`results/`。全程零外部联网（HTTP 探活只打本地 mock）。

退出码约定（与 cmd_agents_* 实现一致）：
- 0 成功；2 参数 / 校验 / 注册表错误（含 argparse 层错误）；`agents test` 探活失败为 1。
"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = REPO_ROOT / ".venv" / "bin" / "python"
PYTHON_BIN = str(VENV_PYTHON if VENV_PYTHON.exists() else Path(sys.executable))

# agents/ 目录不存在时注册表回退到的内置对象（按 id 排序）
BUILTIN_AGENT_IDS = ["campus_copilot", "dsh", "library", "onegzus"]


def _closed_local_port() -> int:
    """取一个当前空闲的本地端口并立刻释放：连它必然被拒绝，且不依赖任何外部网络。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_http_recording(recordings_dir: Path, case_id: str, answer: str) -> None:
    """写一份 agentlens-http-v1 离线录制，供 http 适配器 record=False 回放。"""
    recordings_dir.mkdir(parents=True, exist_ok=True)
    (recordings_dir / f"{case_id}.json").write_text(
        json.dumps(
            {
                "format": "agentlens-http-v1",
                "case_id": case_id,
                "model": "gpt-4.1-mini",
                "request": {"model": "gpt-4.1-mini", "messages": [{"role": "user", "content": "你好"}]},
                "response": {
                    "id": "chatcmpl-cli-e2e",
                    "object": "chat.completion",
                    "model": "gpt-4.1-mini",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": answer},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
                },
                "latency_ms": 12.5,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _kv(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _openinference_otlp(case_id: str) -> dict[str, Any]:
    """最小 OpenInference OTLP：CHAIN → make_plan(TOOL) → get_schedule(TOOL) → llm.generate(LLM)。

    规则裁判要求「有工具调用就必须先有计划」；make_plan 只有在适配器拿到 plan_tool 时才会被识别为
    计划步骤，所以这条录制回放判 pass 即证明注册表的 otel.plan_tool 被接入了。
    """
    base_ns = 1_700_000_000_000_000_000
    ms = 1_000_000
    trace_id = "0102030405060708090a0b0c0d0e0f10"
    root = "1" * 16

    def span(span_id: str, name: str, start: int, end: int, *attrs: tuple[str, Any]) -> dict[str, Any]:
        item: dict[str, Any] = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": name,
            "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(end),
            "attributes": [_kv(k, v) for k, v in attrs],
        }
        if span_id != root:
            item["parentSpanId"] = root
        return item

    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [_kv("service.name", "lg-agent"), _kv("agentlens.case_id", case_id)]},
                "scopeSpans": [
                    {
                        "scope": {"name": "openinference.instrumentation.langchain"},
                        "spans": [
                            span(root, "agent.run", base_ns, base_ns + 50 * ms,
                                 ("openinference.span.kind", "CHAIN"),
                                 ("input.value", "查下我本周的课表"),
                                 ("output.value", "周三上午 10:00 高等数学")),
                            span("2" * 16, "make_plan", base_ns + 2 * ms, base_ns + 4 * ms,
                                 ("openinference.span.kind", "TOOL"),
                                 ("tool.name", "make_plan"),
                                 ("tool.parameters", json.dumps({"intent": "查课表", "steps": ["get_schedule"]}, ensure_ascii=False))),
                            span("3" * 16, "get_schedule", base_ns + 5 * ms, base_ns + 20 * ms,
                                 ("openinference.span.kind", "TOOL"),
                                 ("tool.name", "get_schedule"),
                                 ("tool.parameters", json.dumps({"week": 1})),
                                 ("output.value", json.dumps({"courses": ["高等数学"]}, ensure_ascii=False))),
                            span("4" * 16, "llm.generate", base_ns + 25 * ms, base_ns + 45 * ms,
                                 ("openinference.span.kind", "LLM"),
                                 ("llm.model_name", "test-model"),
                                 ("output.value", "周三上午 10:00 高等数学"),
                                 ("llm.token_count.prompt", 100),
                                 ("llm.token_count.completion", 20)),
                        ],
                    }
                ],
            }
        ]
    }


def _load_traces(run_dir: Path) -> list[dict[str, Any]]:
    text = (run_dir / "traces.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class _MockOpenAIEndpoint:
    """本地最小 OpenAI 兼容端点：记录收到的请求头，固定回复一句话。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                parent.requests.append(dict(self.headers.items()))
                body = json.dumps(
                    {
                        "id": "chatcmpl-cli-probe",
                        "model": "gpt-4.1-mini",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "pong"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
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

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class AgentsCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agentlens_cli_test_")
        self.root = Path(self._tmp.name).resolve()
        self.results_dir = self.root / "results"
        self.secrets_file = self.root / ".local" / "agent_secrets.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- 子进程驱动 ------------------------------------------------------

    def cli(
        self,
        *args: str,
        env_extra: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        env = dict(os.environ)
        env.pop("AGENTLENS_TEST_CLI_KEY", None)
        env["COLUMNS"] = "240"  # Rich 非 TTY 下默认 80 列折行，放宽以免断言的整行文案被拆开
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            [PYTHON_BIN, "-m", "agentlens", *args],
            cwd=str(REPO_ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=120,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def agents(self, *args: str, env_extra: dict[str, str] | None = None) -> tuple[int, str, str]:
        return self.cli("agents", *args, "--root", str(self.root), env_extra=env_extra)

    def run_eval(self, *args: str) -> tuple[int, str, str]:
        # 运行产物一律落临时目录，绝不写仓库 results/
        return self.cli("run", *args, "--root", str(self.root), "--out", str(self.results_dir))

    def ok(self, result: tuple[int, str, str]) -> str:
        code, out, err = result
        self.assertEqual(code, 0, f"expected exit 0\nstdout={out}\nstderr={err}")
        return out

    def rejected(self, result: tuple[int, str, str], needle: str) -> str:
        code, out, err = result
        self.assertEqual(code, 2, f"expected exit 2\nstdout={out}\nstderr={err}")
        self.assertIn(needle, out, f"expected {needle!r} in stdout\nstdout={out}\nstderr={err}")
        return out

    def list_ids(self, *flags: str) -> list[str]:
        out = self.ok(self.agents("list", "--json", *flags))
        return [a["id"] for a in json.loads(out)]

    def list_json(self, *flags: str) -> list[dict[str, Any]]:
        return json.loads(self.ok(self.agents("list", "--json", *flags)))

    def show(self, agent_id: str, env_extra: dict[str, str] | None = None) -> dict[str, Any]:
        return json.loads(self.ok(self.agents("show", agent_id, env_extra=env_extra)))

    def run_dirs(self) -> set[str]:
        return {p.name for p in self.results_dir.iterdir()} if self.results_dir.is_dir() else set()

    def add_http_bot(self, agent_id: str, *, api_key: str | None = None, base_url: str) -> str:
        args = ["add", agent_id, "--name", "端到端智能体", "--type", "http",
                "--base-url", base_url, "--model", "gpt-4.1-mini", "--init"]
        if api_key:
            args += ["--api-key", api_key]
        return self.ok(self.agents(*args))

    # -- 用例 ------------------------------------------------------------

    def test_broken_config_file_is_skipped_with_warning(self) -> None:
        """手改坏的 agents/*.yaml：list 照常输出并告警；show / run 指到它时给出明确错误而不是 traceback。"""
        self.add_http_bot("good_bot", base_url="http://127.0.0.1:9/v1")
        (self.root / "agents" / "broken_bot.yaml").write_text(
            "id: broken_bot\nname: [unclosed\n", encoding="utf-8",
        )

        # --json：stdout 仍是只含可用对象的合法 JSON，告警走 stderr
        code, out, err = self.agents("list", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            [a["id"] for a in json.loads(out)],
            ["campus_copilot", "dsh", "good_bot", "library", "onegzus"],
        )
        self.assertIn("agents/broken_bot.yaml 解析失败", err)
        self.assertNotIn("解析失败", out)

        # 普通模式：告警跟在列表后面
        self.assertIn("broken_bot.yaml 解析失败", self.ok(self.agents("list")))

        # show / run：指出文件，退出码 2
        self.rejected(self.agents("show", "broken_bot"), "broken_bot.yaml")
        self.rejected(self.run_eval("--adapter", "broken_bot"), "broken_bot.yaml")
        self.assertNotIn("Traceback", self.agents("show", "broken_bot")[2])

    def test_list_falls_back_to_builtins_and_json_output_is_redacted(self) -> None:
        # agents/ 不存在：回退内置 4 对象，只读命令不在磁盘上创建 agents/
        out = self.ok(self.agents("list"))
        for agent_id in BUILTIN_AGENT_IDS:
            self.assertIn(agent_id, out)
        self.assertIn("protected", out)
        self.assertIn("enabled", out)
        self.assertFalse((self.root / "agents").exists())

        for agent in self.list_json():
            self.assertIsInstance(agent["has_secret"], bool)
            self.assertNotIn("api_key", agent)
            self.assertNotIn("api_key", agent["http"] or {})
        self.assertEqual(self.list_ids("--all"), BUILTIN_AGENT_IDS)

        # 回退对象可直接 show
        shown = self.show("campus_copilot")
        self.assertTrue(shown["protected"])
        self.assertEqual(shown["adapter_type"], "builtin")
        self.assertFalse(shown["has_secret"])

        # 帮助文案列出全部子命令
        out = self.ok(self.agents("--help"))
        for sub in ("list", "show", "add", "update", "enable", "disable", "remove", "test"):
            self.assertRegex(out, rf"\b{sub}\b")

    def test_add_http_with_secret_then_show_and_update(self) -> None:
        secret = "sk-cli-e2e-secret-do-not-leak-11"
        out = self.add_http_bot("cli_bot", api_key=secret, base_url="http://127.0.0.1:9/v1")
        self.assertIn("已注册", out)
        self.assertIn("cli_bot", out)
        self.assertNotIn(secret, out)

        # 默认值：cases/<id>、recordings/<id>、profile=general；密钥只留 secret_ref
        config_yaml = self.root / "agents" / "cli_bot.yaml"
        yaml_text = config_yaml.read_text(encoding="utf-8")
        self.assertNotIn(secret, yaml_text)
        self.assertIn("secret_ref: cli_bot_key", yaml_text)
        self.assertIn("cases_dir: cases/cli_bot", yaml_text)
        self.assertIn("recordings_dir: recordings/cli_bot", yaml_text)
        self.assertIn("judge_profile: general", yaml_text)
        self.assertEqual(
            stat.S_IMODE(self.secrets_file.stat().st_mode), 0o600
        )
        self.assertEqual(
            json.loads(self.secrets_file.read_text(encoding="utf-8")), {"cli_bot_key": secret}
        )

        # --init 脚手架
        self.assertTrue((self.root / "cases" / "cli_bot" / "smoke_001.yaml").is_file())
        self.assertTrue((self.root / "cases" / "cli_bot" / "tools.yaml").is_file())

        # show：脱敏 JSON（只有 has_secret）
        out = self.ok(self.agents("show", "cli_bot"))
        shown = json.loads(out)
        self.assertEqual(shown["id"], "cli_bot")
        self.assertTrue(shown["has_secret"])
        self.assertTrue(shown["enabled"])
        self.assertEqual(shown["adapter_type"], "http")
        self.assertNotIn("api_key", shown)
        self.assertNotIn("api_key", shown["http"])
        self.assertNotIn(secret, out)
        self.assertEqual(self.list_ids(), ["campus_copilot", "cli_bot", *BUILTIN_AGENT_IDS[1:]])

        # update：改名 / 换模型 / 换 profile / 改能力；不带 --api-key 时原密钥保留
        out = self.ok(
            self.agents(
                "update", "cli_bot", "--name", "改名后的智能体", "--short", "改名",
                "--model", "gpt-4.1", "--profile", "campus", "--capabilities", "generate",
            )
        )
        self.assertIn("已更新", out)
        shown = self.show("cli_bot")
        self.assertEqual(shown["name"], "改名后的智能体")
        self.assertEqual(shown["short"], "改名")
        self.assertEqual(shown["http"]["model"], "gpt-4.1")
        self.assertEqual(shown["http"]["base_url"], "http://127.0.0.1:9/v1")
        self.assertEqual(shown["judge_profile"], "campus")
        self.assertEqual(shown["capabilities"], ["generate"])
        self.assertTrue(shown["has_secret"])
        self.assertEqual(
            json.loads(self.secrets_file.read_text(encoding="utf-8")), {"cli_bot_key": secret}
        )

        # update --api-key：轮换密钥，旧值不残留
        self.ok(self.agents("update", "cli_bot", "--api-key", "sk-rotated-cli-e2e-22"))
        self.assertEqual(
            json.loads(self.secrets_file.read_text(encoding="utf-8")),
            {"cli_bot_key": "sk-rotated-cli-e2e-22"},
        )
        self.assertNotIn("sk-rotated-cli-e2e-22", config_yaml.read_text(encoding="utf-8"))

        # 其它接入类型的参数处理：builtin / otel
        self.ok(
            self.agents(
                "add", "my_dsh", "--name", "我的 DSH", "--type", "builtin", "--builtin-adapter", "dsh"
            )
        )
        shown = self.show("my_dsh")
        self.assertEqual(shown["adapter_type"], "builtin")
        self.assertEqual(shown["builtin_adapter"], "dsh")
        self.ok(
            self.agents(
                "add", "otel_bot", "--name", "OTel 端到端", "--type", "otel",
                "--suite", "lg_suite", "--plan-tool", "make_plan", "--recordings", "recordings/otel/lg",
                "--cases", "cases/lg", "--tools-yaml", "cases/lg/tools.yaml",
                "--description", "说明文字", "--profile", "general", "--capabilities", "tool_call,generate",
            )
        )
        shown = self.show("otel_bot")
        self.assertEqual(shown["adapter_type"], "otel")
        self.assertEqual(shown["otel"], {"suite": "lg_suite", "plan_tool": "make_plan"})
        self.assertEqual(shown["recordings_dir"], "recordings/otel/lg")
        self.assertEqual(shown["cases_dir"], "cases/lg")
        self.assertEqual(shown["tools_yaml"], "cases/lg/tools.yaml")
        self.assertEqual(shown["description"], "说明文字")
        self.assertEqual(shown["capabilities"], ["tool_call", "generate"])
        self.assertFalse(shown["has_secret"])

        # list：默认隐藏已停用，--all 才列出
        self.ok(self.agents("update", "my_dsh", "--disable"))
        self.assertNotIn("my_dsh", self.list_ids())
        self.assertIn("my_dsh", self.list_ids("--all"))

    def test_add_rejects_invalid_input_without_touching_disk(self) -> None:
        secret = "sk-must-never-be-stored-000"
        self.add_http_bot("cli_bot", base_url="http://127.0.0.1:9/v1")

        bad_calls: list[tuple[list[str], str]] = [
            (["add", "Bad_ID", "--name", "x", "--type", "otel"], "非法智能体 id"),
            (["add", "chat", "--name", "x", "--type", "otel"], "保留名称"),
            (["add", "no_url", "--name", "x", "--type", "http"], "http.base_url"),
            (["add", "no_model", "--name", "x", "--type", "http", "--base-url", "http://127.0.0.1:9/v1"],
             "http.model"),
            (["add", "otel_bot", "--name", "x", "--type", "otel", "--api-key", secret], "仅 http 类型"),
            (["add", "env_conflict", "--name", "x", "--type", "http", "--base-url", "http://127.0.0.1:9/v1",
              "--model", "m", "--api-key", secret, "--api-key-env", "AGENTLENS_TEST_CLI_KEY"],
             "env:"),
            (["add", "cli_bot", "--name", "重复", "--type", "otel"], "已存在"),
            # 回退态下内置对象已存在：不能借 add 覆盖受保护对象
            (["add", "campus_copilot", "--name", "冒名顶替", "--type", "builtin"], "已存在"),
            (["add", "escape_bot", "--name", "x", "--type", "otel", "--cases", "../outside"],
             "越出仓库目录"),
            (["add", "bad_cap", "--name", "x", "--type", "otel", "--capabilities", "generate,nope"],
             "未知能力项"),
        ]
        for args, needle in bad_calls:
            with self.subTest(args=args):
                out = self.rejected(self.agents(*args), needle)
                self.assertNotIn(secret, out)

        # Rich 不再把 id 规则里的 [a-z0-9] 当成标记吞掉：完整正则要原样可见
        out = self.rejected(
            self.agents("add", "Bad_ID", "--name", "x", "--type", "otel"), "非法智能体 id"
        )
        self.assertIn("^[a-z0-9][a-z0-9_-]{1,31}$", out)

        # argparse 层错误：非法 --type / 缺 --name / 缺子命令 / --enable 与 --disable 互斥
        for args in (
            ["add", "zz_bot", "--name", "x", "--type", "bogus"],
            ["add", "zz_bot", "--type", "otel"],
            ["update", "cli_bot", "--enable", "--disable"],
            [],
        ):
            with self.subTest(argparse=args):
                code, out, err = self.agents(*args)
                self.assertEqual(code, 2, f"stdout={out}\nstderr={err}")
                self.assertIn("usage:", err)

        # 被拒绝的 add 不留残留：agents/ 里只有首次成功 add 时补齐的内置定义与 cli_bot；
        # 密钥从未落盘
        self.assertEqual(
            sorted(p.name for p in (self.root / "agents").iterdir()),
            ["campus_copilot.yaml", "cli_bot.yaml", "dsh.yaml", "library.yaml", "onegzus.yaml"],
        )
        self.assertFalse(self.secrets_file.exists())

    def test_env_secret_ref_reads_environment_and_never_writes_secrets_file(self) -> None:
        self.ok(
            self.agents(
                "add", "env_bot", "--name", "Env Bot", "--type", "http",
                "--base-url", "http://127.0.0.1:9/v1", "--model", "m",
                "--api-key-env", "AGENTLENS_TEST_CLI_KEY",
            )
        )
        yaml_text = (self.root / "agents" / "env_bot.yaml").read_text(encoding="utf-8")
        self.assertIn("secret_ref: env:AGENTLENS_TEST_CLI_KEY", yaml_text)
        self.assertFalse(self.secrets_file.exists())

        # has_secret 只随环境变量存在与否变化
        self.assertFalse(self.show("env_bot")["has_secret"])
        self.assertTrue(
            self.show("env_bot", env_extra={"AGENTLENS_TEST_CLI_KEY": "sk-from-env-33"})["has_secret"]
        )
        self.assertFalse(self.secrets_file.exists())

        # update --api-key-env 切换引用；引用 env: 时拒绝再写本地 --api-key
        self.ok(self.agents("update", "env_bot", "--api-key-env", "AGENTLENS_OTHER_KEY"))
        self.assertIn("secret_ref: env:AGENTLENS_OTHER_KEY", (self.root / "agents" / "env_bot.yaml").read_text(encoding="utf-8"))
        self.rejected(
            self.agents("update", "env_bot", "--api-key", "sk-conflict-44"), "env:"
        )
        self.assertFalse(self.secrets_file.exists())

    def test_otel_agent_imports_records_and_replays_through_registry(self) -> None:
        agent_id = "lg_bot"
        case_id = "otel-cli-01"
        self.ok(
            self.agents(
                "add", agent_id, "--name", "研报助手", "--type", "otel", "--suite", "lg_demo",
                "--plan-tool", "make_plan", "--capabilities", "tool_call,observation,generate",
            )
        )
        shown = self.show(agent_id)
        self.assertEqual(shown["otel"], {"suite": "lg_demo", "plan_tool": "make_plan"})
        self.assertEqual(shown["recordings_dir"], "recordings/lg_bot")
        self.assertEqual(shown["cases_dir"], "cases/lg_bot")

        # import-otel：OTLP → AgentLens 离线录制，落在注册表声明的录制目录下
        otlp_file = self.root / "raw_otlp.json"
        otlp_file.write_text(json.dumps(_openinference_otlp(case_id), ensure_ascii=False), encoding="utf-8")
        out = self.ok(
            self.cli(
                "import-otel", str(otlp_file),
                "--out", str(self.root / "recordings" / agent_id),
                "--suite", "lg_demo", "--plan-tool", "make_plan",
            )
        )
        self.assertIn("已导入", out)
        recording = self.root / "recordings" / agent_id / "lg_demo" / f"{case_id}.json"
        self.assertTrue(recording.is_file())

        cases_dir = self.root / "cases" / agent_id
        cases_dir.mkdir(parents=True, exist_ok=True)
        (cases_dir / f"{case_id}.yaml").write_text(
            "id: otel-cli-01\n"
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

        # agents test：用例目录与录制目录都有效
        code, out, err = self.agents("test", agent_id)
        self.assertEqual(code, 0, f"stdout={out}\nstderr={err}")
        checked = json.loads(out)
        self.assertTrue(checked["ok"])
        self.assertTrue(checked["cases_ok"])
        self.assertEqual(checked["cases_count"], 1)
        self.assertEqual(checked["recordings_count"], 1)

        # run --adapter <otel agent_id>：trace 的 adapter 即 agent_id，录制里的模型名被带回，
        # 判定 pass 依赖 otel.suite（按 suite 子目录找到录制）与 otel.plan_tool（make_plan 识别为计划）
        out = self.ok(self.run_eval("--adapter", agent_id))
        self.assertIn("落盘", out)
        (run_dir,) = list(self.results_dir.iterdir())
        (trace,) = _load_traces(run_dir)
        self.assertEqual(trace["adapter"], agent_id)
        self.assertEqual(trace["case_id"], case_id)
        self.assertEqual(trace["status"], "ok")
        self.assertEqual(trace["model"], "test-model")
        self.assertEqual(trace["answer"], "周三上午 10:00 高等数学")
        self.assertEqual([s["span"] for s in trace["spans"]], ["plan", "tool_call", "observation", "generate"])
        self.assertEqual(trace["verdict"]["rule"], "pass", trace["verdict"])
        self.assertIn("otel_trace_id", trace["meta"])

        # 反向对照：同一份录制、同一个 suite，但不配 plan_tool -> make_plan 被当成普通工具调用，
        # 于是「多调了未预期的工具」（tool_sequence）与「有工具调用却没有计划」（plan）两项都判失败。
        # 说明上面的 pass 确实来自注册表里的 otel.plan_tool
        self.ok(
            self.agents(
                "add", "lg_noplan", "--name", "无计划对照", "--type", "otel", "--suite", "lg_demo",
                "--cases", "cases/lg_bot", "--recordings", "recordings/lg_bot",
            )
        )
        self.ok(self.run_eval("--adapter", "lg_noplan"))
        (noplan_dir,) = [p for p in self.results_dir.iterdir() if p.name != run_dir.name]
        (noplan_trace,) = _load_traces(noplan_dir)
        self.assertEqual(noplan_trace["adapter"], "lg_noplan")
        self.assertEqual(noplan_trace["status"], "ok")
        self.assertEqual(noplan_trace["verdict"]["rule"], "fail")
        failed = [c["check"] for c in noplan_trace["verdict"]["checks"] if not c["passed"]]
        self.assertEqual(failed, ["tool_sequence", "plan"])

        # 录制缺失时：agents test 报录制目录为空，run 不崩溃且该条为失败
        recording.unlink()
        code, out, _ = self.agents("test", agent_id)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

    def test_enable_disable_gates_run_for_registered_agent_id(self) -> None:
        self.add_http_bot("cli_bot", base_url="http://127.0.0.1:9/v1")
        _write_http_recording(self.root / "recordings" / "cli_bot", "cli_bot_smoke_001", "我可以帮你查询订单状态。")

        # 省略 path：用例目录取自注册表 cases_dir；trace 的 adapter 即 agent_id
        out = self.ok(self.run_eval("--adapter", "cli_bot"))
        self.assertIn("落盘", out)
        self.assertEqual(len(self.run_dirs()), 1)
        run_dir = self.results_dir / next(iter(self.run_dirs()))
        traces = _load_traces(run_dir)
        self.assertEqual(
            [(t["adapter"], t["case_id"], t["status"], t["verdict"]["rule"]) for t in traces],
            [("cli_bot", "cli_bot_smoke_001", "ok", "pass")],
        )

        # 显式传 path 也能跑
        self.ok(self.run_eval(str(self.root / "cases" / "cli_bot"), "--adapter", "cli_bot"))
        self.assertEqual(len(self.run_dirs()), 2)
        runs_before = self.run_dirs()

        # 停用：从默认列表隐藏、拒绝运行（带不带 path 都一样）、不产生新运行
        out = self.ok(self.agents("disable", "cli_bot"))
        self.assertIn("已停用", out)
        self.assertEqual(self.list_ids(), BUILTIN_AGENT_IDS)
        disabled = {a["id"]: a for a in self.list_json("--all")}["cli_bot"]
        self.assertFalse(disabled["enabled"])
        for extra in ([], [str(self.root / "cases" / "cli_bot")]):
            with self.subTest(path=extra):
                self.rejected(self.run_eval(*extra, "--adapter", "cli_bot"), "已停用")
        self.assertEqual(self.run_dirs(), runs_before)

        # 启用：恢复可运行
        out = self.ok(self.agents("enable", "cli_bot"))
        self.assertIn("已启用", out)
        self.assertIn("cli_bot", self.list_ids())
        self.ok(self.run_eval("--adapter", "cli_bot"))
        self.assertEqual(len(self.run_dirs()), 3)

        # update --disable / --enable 与专用子命令等价
        self.ok(self.agents("update", "cli_bot", "--disable"))
        self.assertFalse(self.show("cli_bot")["enabled"])
        self.rejected(self.run_eval("--adapter", "cli_bot"), "已停用")
        self.ok(self.agents("update", "cli_bot", "--enable"))
        self.assertTrue(self.show("cli_bot")["enabled"])

        # 未注册的 id：run 拒绝；各子命令报未找到并退出 2
        self.rejected(self.run_eval("--adapter", "ghost_bot"), "未知适配器或未注册智能体")
        self.rejected(self.run_eval(str(self.root / "cases" / "cli_bot"), "--adapter", "ghost_bot"),
                      "未知适配器或未注册智能体")
        for args in (
            ["show", "ghost_bot"], ["update", "ghost_bot", "--name", "x"], ["enable", "ghost_bot"],
            ["disable", "ghost_bot"], ["remove", "ghost_bot"], ["test", "ghost_bot"],
        ):
            with self.subTest(args=args):
                self.rejected(self.agents(*args), "未找到")

    def test_test_command_reports_connectivity_and_uses_stored_secret(self) -> None:
        mock = _MockOpenAIEndpoint()
        try:
            secret = "sk-cli-probe-secret-55"
            self.add_http_bot("probe_bot", api_key=secret, base_url=mock.base_url)

            out = self.ok(self.agents("test", "probe_bot"))
            result = json.loads(out)
            self.assertTrue(result["ok"])
            self.assertTrue(result["cases_ok"])
            self.assertEqual(result["cases_count"], 1)
            self.assertEqual(result["adapter_type"], "http")
            self.assertNotIn(secret, out)
            # 隔离存储的密钥确实被取出用于探活
            self.assertEqual(mock.requests[-1].get("Authorization"), f"Bearer {secret}")
        finally:
            mock.stop()

        # 端点下线：探活失败 -> 退出码 1，仍是结构化 JSON，不回显密钥
        code, out, err = self.agents("test", "probe_bot")
        self.assertEqual(code, 1, f"stdout={out}\nstderr={err}")
        result = json.loads(out)
        self.assertFalse(result["ok"])
        self.assertTrue(result["cases_ok"])
        self.assertNotIn("sk-cli-probe-secret-55", out)

    def test_remove_default_protected_and_confirmed_cleanup(self) -> None:
        # 回退态：受保护对象不可删；被拒绝的删除不在磁盘上创建 agents/
        self.rejected(self.agents("remove", "campus_copilot", "--yes"), "受保护")
        self.assertFalse((self.root / "agents").exists())

        # 默认删除：只删注册配置，磁盘上的用例 / 录制保留
        self.ok(self.agents("add", "bot_a", "--name", "Bot A", "--type", "otel", "--init"))
        (self.root / "recordings" / "bot_a").mkdir(parents=True, exist_ok=True)
        (self.root / "recordings" / "bot_a" / "x.json").write_text("{}", encoding="utf-8")
        out = self.ok(self.agents("remove", "bot_a"))
        self.assertIn("已删除", out)
        self.assertNotIn("已清理", out)
        self.assertFalse((self.root / "agents" / "bot_a.yaml").exists())
        self.assertTrue((self.root / "cases" / "bot_a").is_dir())
        self.assertTrue((self.root / "recordings" / "bot_a").is_dir())
        self.rejected(self.agents("remove", "bot_a"), "未找到")

        # 带密钥 + 脚手架 + 录制 + 一次真实运行 + 一个属于别的适配器的运行目录
        secret = "sk-cli-doomed-secret-66"
        self.add_http_bot("bot_b", api_key=secret, base_url="http://127.0.0.1:9/v1")
        _write_http_recording(self.root / "recordings" / "bot_b", "bot_b_smoke_001", "好的。")
        self.ok(self.run_eval("--adapter", "bot_b"))
        (run_b,) = list(self.results_dir.iterdir())
        decoy = self.results_dir / "run-decoy"
        decoy.mkdir()
        (decoy / "summary.json").write_text(json.dumps({"adapter": "campus_copilot"}), encoding="utf-8")
        (decoy / "traces.jsonl").write_text(json.dumps({"adapter": "campus_copilot", "case_id": "c1"}) + "\n", encoding="utf-8")

        # 勾选清理但未 --yes：拒绝，磁盘原样保留
        self.rejected(self.agents("remove", "bot_b", "--delete-cases"), "confirm_id")
        for path in (
            self.root / "agents" / "bot_b.yaml", self.root / "cases" / "bot_b",
            self.root / "recordings" / "bot_b", run_b, decoy, self.secrets_file,
        ):
            self.assertTrue(path.exists(), path)

        # --yes 即 confirm_id == id：配置 + 勾选的磁盘路径 + 仅属于它的运行被清理
        out = self.ok(self.agents("remove", "bot_b", "--delete-cases", "--delete-recordings", "--delete-results", "--yes"))
        self.assertIn("已删除", out)
        self.assertIn("已清理 3 处", out)
        for path in (
            self.root / "agents" / "bot_b.yaml", self.root / "cases" / "bot_b",
            self.root / "recordings" / "bot_b", run_b,
        ):
            self.assertFalse(path.exists(), path)
        self.assertTrue(decoy.is_dir())
        self.assertEqual(json.loads(self.secrets_file.read_text(encoding="utf-8")), {})

        # 删完之后内置对象仍在，受保护对象依然不可删
        self.assertEqual(self.list_ids("--all"), BUILTIN_AGENT_IDS)
        self.rejected(self.agents("remove", "campus_copilot", "--yes", "--delete-cases"), "受保护")


if __name__ == "__main__":
    unittest.main()
