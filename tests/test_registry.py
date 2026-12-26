"""AgentRegistry 与内置 agents/*.yaml 的单元测试。"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from pydantic import ValidationError

from agentlens.cases import load_cases
from agentlens.registry import (
    AGENT_ID_RE,
    DEFAULT_BUILTIN_SPECS,
    AgentRegistry,
    AgentSpec,
    HttpAdapterConfig,
    OtelAdapterConfig,
    RegistryError,
    _safe_subpath,
)
from agentlens.tool_catalog import load_tool_catalog

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestAgentSpecValidation(unittest.TestCase):
    def test_valid_ids_and_reserved_rejection(self) -> None:
        self.assertIsNotNone(AGENT_ID_RE.match("ab"))
        self.assertIsNotNone(AGENT_ID_RE.match("customer_bot-01"))
        for bad_id in ("a", "Upper", "-bad", "_bad", "bad id", "../evil", "a" * 33, "chat", "all", "default"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValidationError):
                    AgentSpec(
                        id=bad_id,
                        name="测试",
                        adapter_type="otel",
                        cases_dir="cases/demo",
                    )

    def test_extra_forbid_blocks_api_key_in_spec(self) -> None:
        with self.assertRaises(ValidationError):
            HttpAdapterConfig(
                base_url="https://api.example.com/v1",
                model="gpt-4.1-mini",
                api_key="sk-should-not-pass",  # type: ignore[call-arg]
            )
        with self.assertRaises(ValidationError):
            AgentSpec(
                id="demo_bot",
                name="Demo",
                adapter_type="otel",
                cases_dir="cases/demo_bot",
                unknown_field="x",  # type: ignore[call-arg]
            )

    def test_adapter_specific_requirements(self) -> None:
        with self.assertRaises(ValidationError):
            AgentSpec(id="bad_builtin", name="Bad", adapter_type="builtin", cases_dir="cases/x")
        with self.assertRaises(ValidationError):
            AgentSpec(
                id="bad_builtin2",
                name="Bad",
                adapter_type="builtin",
                builtin_adapter="not_exist",
                cases_dir="cases/x",
            )
        with self.assertRaises(ValidationError):
            AgentSpec(id="bad_http", name="Bad", adapter_type="http", cases_dir="cases/x")
        with self.assertRaises(ValidationError):
            AgentSpec(
                id="bad_cap",
                name="Bad",
                adapter_type="otel",
                cases_dir="cases/x",
                capabilities=["generate", "nonexistent_cap"],
            )

    def test_otel_defaults_config(self) -> None:
        spec = AgentSpec(id="lg_demo", name="LangGraph", adapter_type="otel", cases_dir="cases/lg_demo")
        self.assertIsInstance(spec.otel, OtelAdapterConfig)
        self.assertEqual(spec.otel.suite, "lg_demo")
        self.assertEqual(spec.short, "LangGraph")


class TestRepoBuiltinConfigs(unittest.TestCase):
    def test_repo_agents_yaml_load(self) -> None:
        reg = AgentRegistry(REPO_ROOT)
        agents = reg.list_agents(include_disabled=True)
        by_id = {a.id: a for a in agents}
        # agents/ 下每个配置文件都要能加载出来，文件名即智能体 id；不写死名单，新增被测对象不必改这里
        yaml_files = sorted((REPO_ROOT / "agents").glob("*.yaml")) + sorted((REPO_ROOT / "agents").glob("*.yml"))
        self.assertTrue(yaml_files)
        self.assertEqual(len(agents), len(by_id))
        self.assertEqual(sorted(by_id), sorted(p.stem for p in yaml_files))
        self.assertTrue(by_id["onegzus"].protected)
        self.assertEqual(by_id["onegzus"].name, "软帮手智能体（演示）")
        self.assertEqual(by_id["onegzus"].short, "软帮手（演示）")

    def test_onegzus_adapter_and_test_agent(self) -> None:
        reg = AgentRegistry(REPO_ROOT)
        adapter = reg.build_adapter("onegzus")
        self.assertEqual(adapter.name, "onegzus")
        result = reg.test_agent("onegzus")
        self.assertTrue(result["ok"])
        self.assertGreater(result["cases_count"], 0)


class TestAgentRegistryOperations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.registry = AgentRegistry(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _otel_spec(self, agent_id: str, **fields: object) -> dict[str, object]:
        return {"id": agent_id, "name": agent_id, "adapter_type": "otel", "cases_dir": f"cases/{agent_id}", **fields}

    def _http_spec(self, agent_id: str) -> dict[str, object]:
        return {
            "id": agent_id,
            "name": agent_id,
            "adapter_type": "http",
            "cases_dir": f"cases/{agent_id}",
            "http": {"base_url": "https://api.example.com/v1", "model": "m1"},
        }

    def _use_empty_registry(self) -> None:
        """显式建一个空的 agents/ 目录：空目录是真相源，不触发内置默认回退。"""
        self.registry.agents_dir.mkdir(parents=True)

    def test_concurrent_writes_keep_registry_and_secret_store_consistent(self) -> None:
        """多线程同时增 / 改 / 启停 / 删：不损坏、不丢密钥、不留临时文件，争抢同名对象只成功一次。"""
        self._use_empty_registry()
        writers = 8
        errors: list[str] = []
        outcomes: dict[str, list[bool]] = {"created": [], "deleted": []}
        bookkeeping = threading.Lock()

        def record(bucket: list[object], value: object) -> None:
            with bookkeeping:
                bucket.append(value)

        def writer(index: int, start: threading.Barrier) -> None:
            try:
                start.wait(timeout=10)
                try:
                    self.registry.create_agent(self._http_spec("race_bot"), api_key="sk-race")
                    record(outcomes["created"], True)
                except RegistryError as exc:
                    if exc.status_code != 409:
                        raise
                    record(outcomes["created"], False)
                self.registry.create_agent(self._http_spec(f"bot_{index}"), api_key=f"sk-key-{index}")
                # 并发改写同一个对象的两个字段：落盘必须是某一位写者的完整值
                self.registry.update_agent(
                    "shared", {"description": f"writer-{index}", "http": {"model": f"m{index}"}}
                )
                self.registry.set_enabled(f"bot_{index}", index % 2 == 0)
                self.registry.list_agents(include_disabled=True)
                self.registry.resolve_secret(f"bot_{index}_key")
            except Exception as exc:  # noqa: BLE001
                record(errors, f"writer {index}: {type(exc).__name__}: {exc}")

        self.registry.create_agent(self._http_spec("shared"), api_key="sk-shared")

        def run_threads(target) -> None:
            start = threading.Barrier(writers)
            threads = [threading.Thread(target=target, args=(i, start)) for i in range(writers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertFalse(any(t.is_alive() for t in threads), "线程超时未结束")

        run_threads(writer)

        # 争抢同名对象：恰好一个创建成功
        self.assertEqual(sum(outcomes["created"]), 1, outcomes["created"])
        self.assertEqual(errors, [])

        expected_ids = sorted(["shared", "race_bot"] + [f"bot_{i}" for i in range(writers)])
        # 目录里只有预期文件，没有原子写的 .tmp 残留
        self.assertEqual(sorted(p.stem for p in self.registry.agents_dir.iterdir()), expected_ids)
        self.assertEqual(list(self.root.rglob("*.tmp")), [])

        # 所有配置都能加载；密钥一把不少、权限不变、各自解析正确
        specs = {s.id: s for s in self.registry.list_agents(include_disabled=True)}
        self.assertEqual(sorted(specs), expected_ids)
        secrets = json.loads(self.registry.secrets_path.read_text(encoding="utf-8"))
        self.assertEqual(
            secrets,
            {"shared_key": "sk-shared", "race_bot_key": "sk-race",
             **{f"bot_{i}_key": f"sk-key-{i}" for i in range(writers)}},
        )
        self.assertEqual(stat.S_IMODE(self.registry.secrets_path.stat().st_mode), 0o600)
        for ref, key in secrets.items():
            self.assertEqual(self.registry.resolve_secret(ref), key)
        shared = specs["shared"]
        self.assertIn(shared.description, {f"writer-{i}" for i in range(writers)})
        assert shared.http is not None
        self.assertEqual(shared.http.model, "m" + shared.description.removeprefix("writer-"))
        self.assertEqual(shared.http.base_url, "https://api.example.com/v1")
        for i in range(writers):
            self.assertEqual(specs[f"bot_{i}"].enabled, i % 2 == 0)

        # 并发删除同一个对象：恰好一个成功，其余 404；密钥随之回收
        def deleter(index: int, start: threading.Barrier) -> None:
            try:
                start.wait(timeout=10)
                try:
                    self.registry.delete_agent("race_bot")
                    record(outcomes["deleted"], True)
                except RegistryError as exc:
                    if exc.status_code != 404:
                        raise
                    record(outcomes["deleted"], False)
            except Exception as exc:  # noqa: BLE001
                record(errors, f"deleter {index}: {type(exc).__name__}: {exc}")

        run_threads(deleter)
        self.assertEqual(sum(outcomes["deleted"]), 1, outcomes["deleted"])
        self.assertEqual(errors, [])
        self.assertIsNone(self.registry.get_agent("race_bot"))
        self.assertNotIn("race_bot_key", json.loads(self.registry.secrets_path.read_text(encoding="utf-8")))
        self.assertEqual(
            sorted(p.stem for p in self.registry.agents_dir.iterdir()),
            sorted(agent_id for agent_id in expected_ids if agent_id != "race_bot"),
        )

    def test_fallback_when_agents_dir_missing(self) -> None:
        agents = self.registry.list_agents()
        ids = {a.id for a in agents}
        self.assertEqual(ids, {"onegzus"})
        og = self.registry.get_agent("onegzus")
        self.assertIsNotNone(og)
        assert og is not None
        self.assertTrue(og.protected)
        self.assertIn("（演示）", og.name)

    def test_fallback_builtins_survive_first_write_in_fresh_root(self) -> None:
        # 回退态下第一次写入：agents/ 目录由此诞生，内置对象不能随之“消失”
        self.assertFalse(self.registry.agents_dir.exists())
        self.registry.create_agent(self._otel_spec("custom_bot"))

        ids = [a.id for a in self.registry.list_agents(include_disabled=True)]
        self.assertEqual(ids, ["custom_bot", "onegzus"])
        og = self.registry.get_agent("onegzus")
        assert og is not None
        self.assertTrue(og.protected)

        # 落盘的默认定义必须与回退定义逐字段一致
        for default in DEFAULT_BUILTIN_SPECS:
            on_disk = self.registry._load_yaml_spec(self.registry.agents_dir / f"{default.id}.yaml")
            self.assertEqual(on_disk.model_dump(mode="json"), default.model_dump(mode="json"))

        # 受保护的内置对象依然不可删；同名 spec 也不能覆盖它
        with self.assertRaises(RegistryError) as prot_ctx:
            self.registry.delete_agent("onegzus", confirm_id="onegzus")
        self.assertEqual(prot_ctx.exception.status_code, 400)
        self.assertIn("禁止删除", prot_ctx.exception.message)
        with self.assertRaises(RegistryError) as dup_ctx:
            self.registry.create_agent(
                {"id": "onegzus", "name": "冒名顶替", "adapter_type": "builtin",
                 "builtin_adapter": "onegzus", "cases_dir": "cases/onegzus", "protected": False}
            )
        self.assertEqual(dup_ctx.exception.status_code, 409)

    def test_fallback_update_and_delete_keep_remaining_builtins(self) -> None:
        self.registry.set_enabled("onegzus", False)
        self.assertEqual(
            [a.id for a in self.registry.list_agents(include_disabled=True)],
            ["onegzus"],
        )
        self.assertFalse(self.registry.get_agent("onegzus").enabled)  # type: ignore[union-attr]

        self.registry.create_agent(self._otel_spec("temp_bot"))
        self.registry.delete_agent("temp_bot")
        self.assertEqual(
            [a.id for a in self.registry.list_agents(include_disabled=True)],
            ["onegzus"],
        )
        self.assertIsNone(self.registry.get_agent("temp_bot"))

    def test_existing_empty_agents_dir_is_not_seeded(self) -> None:
        # 已存在的空目录即“没有注册任何对象”，不补写内置默认定义
        self._use_empty_registry()
        self.assertEqual(self.registry.list_agents(include_disabled=True), [])
        self.assertIsNone(self.registry.get_agent("onegzus"))
        self.registry.create_agent(self._otel_spec("only_bot"))
        self.assertEqual([a.id for a in self.registry.list_agents(include_disabled=True)], ["only_bot"])
        self.assertEqual(sorted(p.name for p in self.registry.agents_dir.iterdir()), ["only_bot.yaml"])

    def test_failed_writes_leave_fresh_root_untouched(self) -> None:
        secret = "sk-must-not-be-stored-0001"
        with self.assertRaises(RegistryError):
            self.registry.create_agent({"id": "Bad_ID", "name": "x", "adapter_type": "otel", "cases_dir": "cases/x"})
        with self.assertRaises(RegistryError):  # 回退态下内置对象已存在
            self.registry.create_agent(
                {"id": "onegzus", "name": "x", "adapter_type": "otel", "cases_dir": "cases/x"}
            )
        with self.assertRaises(RegistryError):  # 非 http 对象不接受 api_key
            self.registry.create_agent(self._otel_spec("otel_bot"), api_key=secret)
        with self.assertRaises(RegistryError):
            self.registry.delete_agent("onegzus", confirm_id="onegzus")
        with self.assertRaises(RegistryError):
            self.registry.update_agent("nope_bot", {"name": "x"})

        self.assertFalse(self.registry.agents_dir.exists())
        self.assertFalse(self.registry.secrets_path.exists())

    def test_validation_errors_never_echo_plaintext_secret(self) -> None:
        secret = "sk-echo-leak-probe-7f3a9c"
        http_cfg = {"base_url": "https://api.example.com/v1", "model": "m1"}

        # 明文密钥误填在 spec 顶层 / http 段内：报错要指出字段，但不能回显密钥
        for where, bad_spec in (
            ("spec", {"id": "echo_bot", "name": "Echo", "adapter_type": "http",
                      "cases_dir": "cases/echo_bot", "http": http_cfg, "api_key": secret}),
            ("http", {"id": "echo_bot", "name": "Echo", "adapter_type": "http",
                      "cases_dir": "cases/echo_bot", "http": {**http_cfg, "api_key": secret}}),
        ):
            with self.subTest(misplaced_in=where):
                with self.assertRaises(RegistryError) as ctx:
                    self.registry.create_agent(bad_spec)
                self.assertNotIn(secret, ctx.exception.message)
                self.assertIn("api_key", ctx.exception.message)

        # update 的 patch 里误填
        self.registry.create_agent(self._otel_spec("otel_bot"))
        with self.assertRaises(RegistryError) as upd_ctx:
            self.registry.update_agent("otel_bot", {"api_key": secret})
        self.assertNotIn(secret, upd_ctx.exception.message)

        # 手工编辑的 YAML 里写了明文密钥：列目录会跳过它并报告原因，报告同样不能把密钥吐给调用方
        (self.root / "agents" / "hand_bot.yaml").write_text(
            "id: hand_bot\nname: Hand\nadapter_type: http\ncases_dir: cases/hand_bot\n"
            f"api_key: {secret}\nhttp:\n  base_url: https://api.example.com/v1\n  model: m1\n",
            encoding="utf-8",
        )
        self.assertNotIn("hand_bot", [s.id for s in self.registry.list_agents()])
        (hand_err,) = [e for e in self.registry.scan()[1] if e["id"] == "hand_bot"]
        self.assertNotIn(secret, hand_err["message"])
        self.assertIn("hand_bot.yaml", hand_err["message"])
        self.assertIn("api_key", hand_err["message"])
        # 定向读取这个坏文件：如实报错，同样不回显
        with self.assertRaises(RegistryError) as list_ctx:
            self.registry.get_agent("hand_bot")
        self.assertNotIn(secret, list_ctx.exception.message)
        self.assertIn("hand_bot.yaml", list_ctx.exception.message)

        # 连通性测试入参校验
        with self.assertRaises(RegistryError) as probe_ctx:
            self.registry.test_http_config({**http_cfg, "api_key": secret})
        self.assertNotIn(secret, probe_ctx.exception.message)

    def test_broken_config_file_is_skipped_and_reported(self) -> None:
        """单个 agents/*.yaml 损坏只影响它自己：列表不被拖垮，坏文件被单独报告，定向读取如实报错。"""
        self.registry.create_agent(self._otel_spec("good_bot"))
        agents_dir = self.root / "agents"
        broken = {
            "syntax_bot.yaml": "id: syntax_bot\nname: [unclosed\n",
            "shape_bot.yaml": "- not\n- a\n- mapping\n",
            "schema_bot.yaml": "id: schema_bot\nadapter_type: telport\ncases_dir: cases/schema_bot\n",
        }
        for name, text in broken.items():
            (agents_dir / name).write_text(text, encoding="utf-8")

        specs, errors = self.registry.scan()
        ids = [s.id for s in specs]
        self.assertIn("good_bot", ids)
        self.assertFalse({stem for stem in broken} & set(ids))
        self.assertEqual([e["file"] for e in errors], sorted(broken))
        self.assertEqual([e["id"] for e in errors], ["schema_bot", "shape_bot", "syntax_bot"])
        for err in errors:
            self.assertIn(err["file"], err["message"])
        # list_agents 只返回可用对象，不抛错
        self.assertEqual([s.id for s in self.registry.list_agents()], ids)

        # 定向读取坏文件：如实报错并指出文件
        for agent_id in ("syntax_bot", "shape_bot", "schema_bot"):
            with self.subTest(agent_id=agent_id):
                with self.assertRaises(RegistryError) as ctx:
                    self.registry.get_agent(agent_id)
                self.assertIn(f"{agent_id}.yaml", ctx.exception.message)

        # 新增同名对象不会悄悄覆盖坏文件；坏文件只能手工修复或删除（注册表读不到它的 protected 标记）
        with self.assertRaises(RegistryError):
            self.registry.create_agent(self._otel_spec("syntax_bot"))
        self.assertEqual((agents_dir / "syntax_bot.yaml").read_text(encoding="utf-8"), broken["syntax_bot.yaml"])
        with self.assertRaises(RegistryError):
            self.registry.delete_agent("schema_bot")
        self.assertTrue((agents_dir / "schema_bot.yaml").is_file())

    def test_create_http_agent_secret_isolation_and_permissions(self) -> None:
        spec = AgentSpec(
            id="customer_bot",
            name="客服智能体",
            adapter_type="http",
            cases_dir="cases/customer_bot",
            recordings_dir="recordings/customer_bot",
            capabilities=["generate"],
            http=HttpAdapterConfig(
                base_url="https://api.example.com/v1/",
                model="gpt-4.1-mini",
                system_prompt="你是客服。",
                timeout_s=30,
                temperature=0.2,
                extra_headers={"X-Tenant": "demo"},
            ),
        )
        created = self.registry.create_agent(spec, api_key="sk-super-secret-123", init_scaffold=True)
        self.assertEqual(created.http.base_url, "https://api.example.com/v1")
        self.assertEqual(created.http.secret_ref, "customer_bot_key")

        # YAML 文件绝不包含明文 Key
        yaml_text = (self.root / "agents" / "customer_bot.yaml").read_text(encoding="utf-8")
        self.assertNotIn("sk-super-secret-123", yaml_text)
        self.assertIn("secret_ref: customer_bot_key", yaml_text)

        # secrets 文件权限 0600 且包含 Key
        secrets_file = self.root / ".local" / "agent_secrets.json"
        self.assertTrue(secrets_file.is_file())
        file_mode = stat.S_IMODE(secrets_file.stat().st_mode)
        self.assertEqual(file_mode, 0o600)
        self.assertEqual(self.registry.resolve_secret("customer_bot_key"), "sk-super-secret-123")
        self.assertTrue(self.registry.has_secret(created))

        # 对外序列化不吐明文 Key
        public = self.registry.serialize_agent(created)
        self.assertTrue(public["has_secret"])
        self.assertNotIn("sk-super-secret-123", json.dumps(public, ensure_ascii=False))

        # init_scaffold 生成的 smoke_001.yaml 与 tools.yaml 可被真实加载器校验通过
        cases = load_cases(self.root / "cases" / "customer_bot")
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].id, "customer_bot_smoke_001")
        catalog = load_tool_catalog(self.root / "cases" / "customer_bot" / "tools.yaml")
        self.assertEqual(catalog.version, "1")

    def test_env_secret_ref_resolution(self) -> None:
        spec = AgentSpec(
            id="env_bot",
            name="Env Bot",
            adapter_type="http",
            cases_dir="cases/env_bot",
            http=HttpAdapterConfig(
                base_url="https://api.example.com/v1",
                model="gpt-4.1-mini",
                secret_ref="env:AGENTLENS_TEST_API_KEY",
            ),
        )
        # env: 引用时禁止同时传本地明文 Key
        with self.assertRaises(RegistryError) as ctx:
            self.registry.create_agent(spec, api_key="sk-conflict")
        self.assertEqual(ctx.exception.status_code, 400)

        created = self.registry.create_agent(spec)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTLENS_TEST_API_KEY", None)
            self.assertIsNone(self.registry.resolve_secret("env:AGENTLENS_TEST_API_KEY"))
            self.assertFalse(self.registry.has_secret(created))
        with mock.patch.dict(os.environ, {"AGENTLENS_TEST_API_KEY": "sk-from-env"}):
            self.assertEqual(self.registry.resolve_secret("env:AGENTLENS_TEST_API_KEY"), "sk-from-env")
            self.assertTrue(self.registry.has_secret(created))

    def test_update_and_enable_disable_and_preserve_secret(self) -> None:
        self._use_empty_registry()
        spec = AgentSpec(
            id="bot_one",
            name="Bot One",
            adapter_type="http",
            cases_dir="cases/bot_one",
            http=HttpAdapterConfig(base_url="https://api.example.com/v1", model="m1"),
        )
        self.registry.create_agent(spec, api_key="sk-initial")

        # 重复创建报 409
        with self.assertRaises(RegistryError) as dup_ctx:
            self.registry.create_agent(spec)
        self.assertEqual(dup_ctx.exception.status_code, 409)

        # 不允许修改 id
        with self.assertRaises(RegistryError) as id_ctx:
            self.registry.update_agent("bot_one", {"id": "bot_two"})
        self.assertEqual(id_ctx.exception.status_code, 400)

        # 局部更新 http 字段，api_key 为空时保留原密钥
        updated = self.registry.update_agent("bot_one", {"name": "Bot One v2", "http": {"model": "m2"}}, api_key="")
        self.assertEqual(updated.name, "Bot One v2")
        self.assertEqual(updated.http.model, "m2")
        self.assertEqual(updated.http.base_url, "https://api.example.com/v1")
        self.assertEqual(self.registry.resolve_secret(updated.http.secret_ref), "sk-initial")

        # 显式传新 api_key 时更新
        self.registry.update_agent("bot_one", {}, api_key="sk-rotated")
        self.assertEqual(self.registry.resolve_secret(updated.http.secret_ref), "sk-rotated")

        # 停用 / 启用
        self.registry.set_enabled("bot_one", False)
        self.assertEqual(self.registry.list_agents(include_disabled=False), [])
        self.assertEqual([a.id for a in self.registry.list_agents(include_disabled=True)], ["bot_one"])
        self.registry.set_enabled("bot_one", True)
        self.assertEqual([a.id for a in self.registry.list_agents(include_disabled=False)], ["bot_one"])

    def test_delete_protected_and_confirm_and_path_safety(self) -> None:
        self._use_empty_registry()
        # 受保护智能体不可删
        cc = AgentSpec(
            id="campus_copilot",
            name="CampusCopilot",
            protected=True,
            adapter_type="builtin",
            builtin_adapter="campus_copilot",
            cases_dir="cases",
        )
        self.registry.create_agent(cc)
        with self.assertRaises(RegistryError) as prot_ctx:
            self.registry.delete_agent("campus_copilot", confirm_id="campus_copilot")
        self.assertEqual(prot_ctx.exception.status_code, 400)

        # 路径越界拒绝
        with self.assertRaises(RegistryError):
            _safe_subpath(self.root, "../outside")
        with self.assertRaises(RegistryError):
            self.registry.create_agent(
                AgentSpec(id="evil_bot", name="Evil", adapter_type="otel", cases_dir="../escape")
            )

        # 禁止删除 cases/ 根目录本身
        root_case_bot = AgentSpec(
            id="root_case_bot",
            name="Root Case Bot",
            adapter_type="otel",
            cases_dir="cases",
            recordings_dir="recordings",
        )
        self.registry.create_agent(root_case_bot)
        with self.assertRaises(RegistryError) as root_del_ctx:
            self.registry.delete_agent("root_case_bot", confirm_id="root_case_bot", delete_cases=True)
        self.assertEqual(root_del_ctx.exception.status_code, 400)
        # 校验失败不应删掉 yaml
        self.assertIsNotNone(self.registry.get_agent("root_case_bot"))

    def test_delete_agent_default_and_full_cleanup(self) -> None:
        # 1) 默认删除只删 yaml，保留磁盘目录
        bot_a = AgentSpec(
            id="bot_a",
            name="Bot A",
            adapter_type="otel",
            cases_dir="cases/bot_a",
            recordings_dir="recordings/bot_a",
        )
        self.registry.create_agent(bot_a, init_scaffold=True)
        (self.root / "recordings" / "bot_a").mkdir(parents=True, exist_ok=True)
        (self.root / "recordings" / "bot_a" / "rec.json").write_text("{}", encoding="utf-8")

        res_default = self.registry.delete_agent("bot_a")
        self.assertTrue(res_default["deleted"])
        self.assertIsNone(self.registry.get_agent("bot_a"))
        self.assertTrue((self.root / "cases" / "bot_a").exists())
        self.assertTrue((self.root / "recordings" / "bot_a").exists())

        # 2) 勾选清理但 confirm_id 不匹配 -> 400
        bot_b = AgentSpec(
            id="bot_b",
            name="Bot B",
            adapter_type="http",
            cases_dir="cases/bot_b",
            recordings_dir="recordings/bot_b",
            http=HttpAdapterConfig(base_url="https://api.example.com/v1", model="m1"),
        )
        self.registry.create_agent(bot_b, api_key="sk-b", init_scaffold=True)
        (self.root / "recordings" / "bot_b").mkdir(parents=True, exist_ok=True)
        (self.root / "recordings" / "bot_b" / "c1.json").write_text("{}", encoding="utf-8")

        # 准备两个运行目录：一个属于 bot_b（通过 traces.jsonl），一个属于 other_bot（通过 summary.json）
        run_b = self.root / "results" / "20261218-0100-aaaa"
        run_b.mkdir(parents=True, exist_ok=True)
        (run_b / "summary.json").write_text(json.dumps({"run_id": run_b.name}), encoding="utf-8")
        (run_b / "traces.jsonl").write_text(json.dumps({"adapter": "bot_b", "case_id": "c1"}) + "\n", encoding="utf-8")

        run_other = self.root / "results" / "20261218-0100-bbbb"
        run_other.mkdir(parents=True, exist_ok=True)
        (run_other / "summary.json").write_text(json.dumps({"run_id": run_other.name, "adapter": "other_bot"}), encoding="utf-8")

        with self.assertRaises(RegistryError) as mismatch_ctx:
            self.registry.delete_agent("bot_b", confirm_id="wrong", delete_cases=True)
        self.assertEqual(mismatch_ctx.exception.status_code, 400)
        self.assertIsNotNone(self.registry.get_agent("bot_b"))

        # 3) confirm_id 匹配 -> 精确清理 cases / recordings / 仅属于 bot_b 的 results 与 secret
        res_full = self.registry.delete_agent(
            "bot_b",
            confirm_id="bot_b",
            delete_cases=True,
            delete_recordings=True,
            delete_results=True,
        )
        self.assertTrue(res_full["deleted"])
        self.assertFalse((self.root / "cases" / "bot_b").exists())
        self.assertFalse((self.root / "recordings" / "bot_b").exists())
        self.assertFalse(run_b.exists())
        self.assertTrue(run_other.exists())
        self.assertEqual(res_full["deleted_results"], [run_b.name])
        self.assertIsNone(self.registry.resolve_secret("bot_b_key"))

    def test_build_adapter_and_test_agent_contracts(self) -> None:
        # OTel 适配器构造与校验
        otel_spec = AgentSpec(
            id="lg_agent",
            name="LG Agent",
            adapter_type="otel",
            cases_dir="cases/lg_agent",
            recordings_dir="recordings/otel/lg_agent",
            capabilities=["tool_call", "generate"],
            otel=OtelAdapterConfig(suite="lg_suite", plan_tool="make_plan"),
        )
        self.registry.create_agent(otel_spec, init_scaffold=True)
        rec_dir = self.root / "recordings" / "otel" / "lg_agent"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "lg_agent_smoke_001.json").write_text("{}", encoding="utf-8")

        otel_adapter = self.registry.build_adapter("lg_agent")
        self.assertEqual(otel_adapter.name, "lg_agent")
        self.assertEqual(otel_adapter.capabilities, ("tool_call", "generate"))
        self.assertEqual(otel_adapter.suite, "lg_suite")  # type: ignore[attr-defined]
        self.assertEqual(otel_adapter.plan_tool, "make_plan")  # type: ignore[attr-defined]
        otel_test = self.registry.test_agent("lg_agent")
        self.assertTrue(otel_test["ok"])
        self.assertEqual(otel_test["recordings_count"], 1)

        # HTTP 适配器构造与连通性测试契约（mock agentlens.adapters.http_agent 验证精确参数签名）
        http_spec = AgentSpec(
            id="http_demo",
            name="HTTP Demo",
            adapter_type="http",
            cases_dir="cases/http_demo",
            recordings_dir="recordings/http_demo",
            capabilities=["generate"],
            http=HttpAdapterConfig(
                base_url="https://api.example.com/v1",
                model="gpt-4.1-mini",
                system_prompt="You are helpful.",
                timeout_s=45.0,
                temperature=0.1,
                extra_headers={"X-Org": "acme"},
            ),
        )
        self.registry.create_agent(http_spec, api_key="sk-contract-key", init_scaffold=True)

        captured_init: dict[str, object] = {}
        captured_test: dict[str, object] = {}

        class FakeHttpAgentAdapter:
            def __init__(self, **kwargs: object) -> None:
                captured_init.update(kwargs)

        def fake_test_http_connection(**kwargs: object) -> dict[str, object]:
            captured_test.update(kwargs)
            return {"ok": True, "latency_ms": 12.5, "model": kwargs["model"], "detail": "ok"}

        fake_mod = types.ModuleType("agentlens.adapters.http_agent")
        fake_mod.HttpAgentAdapter = FakeHttpAgentAdapter  # type: ignore[attr-defined]
        fake_mod.test_http_connection = fake_test_http_connection  # type: ignore[attr-defined]

        with mock.patch.dict(sys.modules, {"agentlens.adapters.http_agent": fake_mod}):
            adapter = self.registry.build_adapter("http_demo", record=True)
            self.assertIsInstance(adapter, FakeHttpAgentAdapter)
            self.assertEqual(
                captured_init,
                {
                    "name": "http_demo",
                    "base_url": "https://api.example.com/v1",
                    "model": "gpt-4.1-mini",
                    "api_key": "sk-contract-key",
                    "system_prompt": "You are helpful.",
                    "timeout_s": 45.0,
                    "temperature": 0.1,
                    "extra_headers": {"X-Org": "acme"},
                    "recordings_dir": (self.root / "recordings" / "http_demo").resolve(),
                    "record": True,
                    "capabilities": ("generate",),
                },
            )

            test_res = self.registry.test_agent("http_demo")
            self.assertTrue(test_res["ok"])
            self.assertEqual(test_res["cases_count"], 1)
            self.assertEqual(
                captured_test,
                {
                    "base_url": "https://api.example.com/v1",
                    "model": "gpt-4.1-mini",
                    "api_key": "sk-contract-key",
                    "timeout_s": 45.0,
                    "extra_headers": {"X-Org": "acme"},
                },
            )

    def test_extra_headers_rejects_plaintext_sensitive_and_allows_env_refs(self) -> None:
        # 1) 敏感请求头写明文必须被拒绝
        for header_name, header_val in (
            ("Authorization", "Bearer sk-plain-secret"),
            ("X-API-Key", "sk-plain-secret"),
            ("api-key", "sk-plain-secret"),
            ("Cookie", "session=abc123"),
            ("X-Auth-Token", "tok-plain"),
        ):
            with self.subTest(header=header_name):
                with self.assertRaises(RegistryError) as ctx:
                    self.registry.create_agent(
                        {
                            "id": "bad_hdr",
                            "name": "坏请求头对象",
                            "adapter_type": "http",
                            "cases_dir": "cases/bad_hdr",
                            "http": {
                                "base_url": "https://api.example.com/v1",
                                "model": "gpt-4.1-mini",
                                "extra_headers": {header_name: header_val},
                            },
                        }
                    )
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertIn("禁止明文", ctx.exception.message)

        # 2) 非法 env: 语法被拒绝
        with self.assertRaises(RegistryError) as ctx_bad_env:
            self.registry.create_agent(
                {
                    "id": "bad_env",
                    "name": "坏环境变量引用",
                    "adapter_type": "http",
                    "cases_dir": "cases/bad_env",
                    "http": {
                        "base_url": "https://api.example.com/v1",
                        "model": "gpt-4.1-mini",
                        "extra_headers": {"X-API-Key": "env:123-invalid"},
                    },
                }
            )
        self.assertEqual(ctx_bad_env.exception.status_code, 400)

        # 3) 敏感请求头使用 env: 引用允许落盘，且 YAML 里只保存引用
        created = self.registry.create_agent(
            {
                "id": "hdr_env_bot",
                "name": "环境变量请求头对象",
                "adapter_type": "http",
                "cases_dir": "cases/hdr_env_bot",
                "http": {
                    "base_url": "https://api.example.com/v1",
                    "model": "gpt-4.1-mini",
                    "extra_headers": {
                        "Authorization": "Bearer env:TEST_AUTH_TOKEN",
                        "X-API-Key": "env:TEST_API_KEY",
                        "X-Org": "acme",
                    },
                },
            }
        )
        self.assertEqual(created.http.extra_headers["Authorization"], "Bearer env:TEST_AUTH_TOKEN")
        self.assertEqual(created.http.extra_headers["X-API-Key"], "env:TEST_API_KEY")
        yaml_text = (self.registry.agents_dir / "hdr_env_bot.yaml").read_text(encoding="utf-8")
        self.assertIn("Bearer env:TEST_AUTH_TOKEN", yaml_text)
        self.assertIn("env:TEST_API_KEY", yaml_text)

        # 4) update_agent 也同样拦截明文敏感请求头
        with self.assertRaises(RegistryError) as ctx_upd:
            self.registry.update_agent(
                "hdr_env_bot",
                {"http": {"extra_headers": {"Authorization": "Bearer sk-leak"}}},
            )
        self.assertEqual(ctx_upd.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
