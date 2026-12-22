"""模块 A 单测：JudgePlugin 接口、注册表与 Domain Profile 缓存兼容/隔离。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.cases import Case  # noqa: E402
from agentlens.judge.base import (  # noqa: E402
    CACHE_DIR,
    JudgeConfig,
    JudgePlugin,
    JudgeProfile,
    JudgeProfileError,
    JudgeRegistry,
    get_judge,
    list_judges,
    list_profiles,
    load_profile,
)
from agentlens.judge.llm import (  # noqa: E402
    FaithfulnessJudgePlugin,
    build_rules,
    cache_key,
    evidence_of,
    judge_evidence,
    judge_faithfulness,
)
from agentlens.schema import (  # noqa: E402
    CheckResult,
    GenerateSpan,
    ObservationSpan,
    ToolCallSpan,
    Trace,
)


def _sample_case_and_trace() -> tuple[Case, Trace]:
    case = Case.model_validate({
        "id": "demo_judge_001",
        "title": "测试忠实度裁判",
        "dimension": "functional_accuracy",
        "input": {"messages": [{"role": "user", "content": "查一下库存"}]},
        "expect": {"tools": [{"name": "get_stock"}], "rubric": "回答必须与观测数量一致"},
    })
    trace = Trace(
        run_id="run-test",
        case_id=case.id,
        adapter="demo",
        model="demo-model",
        status="ok",
        answer="当前库存为 12 件。",
        spans=[
            ToolCallSpan(span_id="s1", step=1, name="get_stock", args={"sku": "A1"}),
            ObservationSpan(span_id="s2", step=2, parent="s1", ok=True, row_count=1, raw={"sku": "A1", "qty": 12}),
            GenerateSpan(span_id="s3", step=3, answer_ref="answer"),
        ],
        meta={
            "today": "2026-09-21",
            "current_term": "2026-2027-1",
            "week": 4,
        },
    )
    return case, trace


class LegacyCacheCompatTest(unittest.TestCase):
    """默认 campus Profile 生成的 cache_key 必须与历史 judgements/*.json 逐字节一致。"""

    def test_campus_cache_key_matches_all_historical_judgements(self) -> None:
        files = sorted(CACHE_DIR.glob("*.json"))
        self.assertGreater(len(files), 0, "judgements/ 目录应包含历史缓存样本")

        checked = 0
        for path in files:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("prompt_version") != "faithfulness-v2":
                continue
            evidence = record["evidence"]
            # 默认（无 profile 参数）与显式 campus 均须命中原文件名哈希
            self.assertEqual(cache_key(evidence), path.stem, f"默认 cache_key 不一致：{path.name}")
            self.assertEqual(cache_key(evidence, profile="campus"), path.stem)
            checked += 1

        self.assertGreater(checked, 100, "应至少校验 100 条历史 faithfulness-v2 缓存")

    def test_campus_plugin_hits_real_cache_offline(self) -> None:
        # 任选一条真实历史缓存，验证离线（config=None）直接命中且不联网
        target = next(
            p for p in sorted(CACHE_DIR.glob("*.json"))
            if json.loads(p.read_text(encoding="utf-8")).get("prompt_version") == "faithfulness-v2"
        )
        record = json.loads(target.read_text(encoding="utf-8"))
        judged = judge_evidence(record["case_id"], record["evidence"], config=None, cache_dir=CACHE_DIR)
        self.assertIsNotNone(judged)
        check, score = judged
        self.assertEqual(check.check, "llm_faithfulness")
        self.assertEqual(check.passed, bool(record["verdict"]["faithful"]))
        self.assertEqual(score, int(record["verdict"]["score"]))
        self.assertIn(f"judgement:{target.stem}", check.evidence)


class ProfileIsolationAndPromptTest(unittest.TestCase):
    """general Profile 走独立命名空间、不含校园术语，且不污染历史缓存。"""

    def test_general_profile_namespace_isolated_from_campus(self) -> None:
        case, trace = _sample_case_and_trace()
        ev_campus = evidence_of(case, trace, profile="campus")
        ev_general = evidence_of(case, trace, profile="general")

        # campus 提取校园元信息；general 只提取 today
        self.assertIn("current_term", ev_campus)
        self.assertIn("week", ev_campus)
        self.assertIn("today", ev_general)
        self.assertNotIn("current_term", ev_general)
        self.assertNotIn("week", ev_general)

        # 即便输入同一份 evidence，general 与 campus 的 cache_key 也必须隔离
        self.assertNotEqual(
            cache_key(ev_campus, profile="campus"),
            cache_key(ev_campus, profile="general"),
        )
        self.assertNotEqual(
            cache_key(ev_campus, profile="campus"),
            cache_key(ev_general, profile="general"),
        )

    def test_general_prompt_has_no_campus_hardcoding(self) -> None:
        general = load_profile("general")
        campus = load_profile("campus")
        self.assertFalse(general.legacy_cache_compat)
        self.assertTrue(campus.legacy_cache_compat)

        general_rules = build_rules(general)
        for forbidden in ("学分", "绩点", "当前学期", "教学周", "辅导员", "课程"):
            self.assertNotIn(forbidden, general_rules)

        campus_rules = build_rules(campus)
        self.assertIn("current_term", campus_rules)
        self.assertIn("教学周", campus_rules)

    def test_general_and_campus_cache_files_do_not_collide(self) -> None:
        case, trace = _sample_case_and_trace()
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            # 预先只写入 campus 缓存
            campus_ev = evidence_of(case, trace, profile="campus")
            campus_key = cache_key(campus_ev, profile="campus")
            (cache_dir / f"{campus_key}.json").write_text(
                json.dumps({
                    "prompt_version": "faithfulness-v2",
                    "model": "mock-model",
                    "case_id": case.id,
                    "verdict": {"faithful": True, "score": 5, "issues": []},
                    "evidence": campus_ev,
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            # campus 命中缓存；general 走新命名空间，未命中返回 None（不会误读 campus 缓存）
            campus_plugin = FaithfulnessJudgePlugin(profile="campus")
            general_plugin = FaithfulnessJudgePlugin(profile="general")
            self.assertIsNotNone(campus_plugin.evaluate(case, trace, config=None, cache_dir=cache_dir))
            self.assertIsNone(general_plugin.evaluate(case, trace, config=None, cache_dir=cache_dir))
            self.assertIsNotNone(judge_faithfulness(case, trace, config=None, profile="campus", cache_dir=cache_dir))
            self.assertIsNone(judge_faithfulness(case, trace, config=None, profile="general", cache_dir=cache_dir))


class JudgePluginRegistryTest(unittest.TestCase):
    """JudgePlugin 抽象与 JudgeRegistry 注册表测试。"""

    def test_builtin_profiles_and_judges_registered(self) -> None:
        self.assertIn("campus", list_profiles())
        self.assertIn("general", list_profiles())
        self.assertIn("llm_faithfulness", list_judges())

        plugin = get_judge("llm_faithfulness", profile="general")
        self.assertIsInstance(plugin, FaithfulnessJudgePlugin)
        self.assertEqual(plugin.name, "llm_faithfulness")
        self.assertEqual(plugin.version, "faithfulness-general-v1")

    def test_custom_plugin_registration_and_errors(self) -> None:
        class DummyJudge(JudgePlugin):
            name = "dummy_check"
            version = "dummy-v1"

            def applicable(self, case: Case, trace: Trace) -> bool:
                return True

            def evaluate(
                self,
                case: Case,
                trace: Trace,
                config: JudgeConfig | None,
                *,
                cache_dir: Path = CACHE_DIR,
            ) -> tuple[CheckResult, int | None] | None:
                return CheckResult(check=self.name, passed=True, reason="ok"), 5

        reg = JudgeRegistry()
        reg.register("dummy_check", DummyJudge)
        self.assertTrue(reg.has("dummy_check"))
        inst = reg.get("dummy_check")
        case, trace = _sample_case_and_trace()
        self.assertTrue(inst.applicable(case, trace))
        res = inst.evaluate(case, trace, config=None)
        self.assertIsNotNone(res)
        self.assertEqual(res[1], 5)

        with self.assertRaises(ValueError):
            reg.register("dummy_check", DummyJudge)
        with self.assertRaises(KeyError):
            reg.get("nonexistent")

    def test_load_custom_profile_yaml_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "legal.yaml"
            good.write_text(
                "name: legal\nversion: legal-v1\nmeta_fields: [today, jurisdiction]\nextra_rules:\n  - 必须引用条款编号\n",
                encoding="utf-8",
            )
            prof = load_profile(good)
            self.assertIsInstance(prof, JudgeProfile)
            self.assertEqual(prof.name, "legal")
            self.assertEqual(prof.meta_fields, ["today", "jurisdiction"])

            bad = Path(tmp) / "bad.yaml"
            bad.write_text("name: bad\nversion: v1\nunknown_key: true\n", encoding="utf-8")
            with self.assertRaises(JudgeProfileError):
                load_profile(bad)


class Phase2CliRunnerWiringTest(unittest.TestCase):
    """第二阶段接线端到端测试：cases.py / runner.py / cli.py。"""

    def test_load_cases_skips_library_tools_yaml(self) -> None:
        from agentlens.cases import load_cases

        cases = load_cases(ROOT / "cases" / "library")
        self.assertGreater(len(cases), 0)
        self.assertTrue(all(c.id != "tools" for c in cases))

    def test_cli_parser_exposes_phase2_subcommands_and_flags(self) -> None:
        from agentlens.cli import build_parser

        parser = build_parser()
        run_args = parser.parse_args([
            "run", "cases/library/", "--adapter", "otel", "--llm-judge",
            "--judge-profile", "general", "--judges", "llm_faithfulness",
        ])
        self.assertEqual(run_args.adapter, "otel")
        self.assertEqual(run_args.judge_profile, "general")
        self.assertEqual(run_args.judges, "llm_faithfulness")

        inj_args = parser.parse_args(["inject", "cases/library/", "--tools", "cases/library/tools.yaml"])
        self.assertEqual(inj_args.tools, "cases/library/tools.yaml")

        iotel_args = parser.parse_args(["import-otel", "trace.json", "--case", "c1", "--out", "/tmp/otel"])
        self.assertEqual(iotel_args.case, "c1")

        oserve_args = parser.parse_args(["otel-serve", "--port", "4319"])
        self.assertEqual(oserve_args.port, 4319)

        reidx_args = parser.parse_args(["reindex", "--rebuild", "--check"])
        self.assertTrue(reidx_args.rebuild)
        self.assertTrue(reidx_args.check)

    def test_import_otel_run_and_reindex_e2e(self) -> None:
        from agentlens.cli import main as cli_main

        otlp_payload = {
            "resourceSpans": [{
                "resource": {"attributes": [{"key": "agentlens.case_id", "value": {"stringValue": "otel_e2e_001"}}]},
                "scopeSpans": [{
                    "spans": [
                        {
                            "traceId": "abc123",
                            "spanId": "sp1",
                            "name": "wrong_tool",
                            "startTimeUnixNano": "1000000000",
                            "endTimeUnixNano": "1050000000",
                            "attributes": [
                                {"key": "openinference.span.kind", "value": {"stringValue": "TOOL"}},
                                {"key": "tool.name", "value": {"stringValue": "wrong_tool"}},
                                {"key": "tool.parameters", "value": {"stringValue": "{}"}},
                                {"key": "output.value", "value": {"stringValue": "{\"ok\": true}"}},
                            ],
                        },
                        {
                            "traceId": "abc123",
                            "spanId": "sp2",
                            "name": "llm",
                            "startTimeUnixNano": "1060000000",
                            "endTimeUnixNano": "1160000000",
                            "attributes": [
                                {"key": "openinference.span.kind", "value": {"stringValue": "LLM"}},
                                {"key": "llm.model_name", "value": {"stringValue": "gpt-4.1-mini"}},
                                {"key": "output.value", "value": {"stringValue": "已完成查询。"}},
                            ],
                        },
                    ],
                }],
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            otlp_file = root / "sample.otlp.json"
            otlp_file.write_text(json.dumps(otlp_payload, ensure_ascii=False), encoding="utf-8")
            rec_dir = root / "recordings" / "otel"
            out_dir = root / "results"
            cases_dir = root / "cases"
            cases_dir.mkdir()
            (cases_dir / "otel_e2e_001.yaml").write_text(
                "id: otel_e2e_001\n"
                "title: OTel 缺 plan 能力测试\n"
                "dimension: tool_use\n"
                "input:\n  messages:\n    - role: user\n      content: 帮我查一下\n"
                "expect:\n  tools:\n    - name: expected_tool\n",
                encoding="utf-8",
            )

            # 1) import-otel
            self.assertEqual(cli_main(["import-otel", str(otlp_file), "--case", "otel_e2e_001", "--out", str(rec_dir)]), 0)
            self.assertTrue((rec_dir / "otel_e2e_001.json").is_file())

            # 2) run --adapter otel --llm-judge --judge-profile general（隔离 CACHE_DIR 与 JudgeConfig，零联网零落盘污染）
            from unittest.mock import patch

            isolated_cache = root / "judgements"
            with (
                patch("agentlens.runner.CACHE_DIR", isolated_cache),
                patch("agentlens.runner.JudgeConfig.load", return_value=None),
            ):
                rc = cli_main([
                    "run", str(cases_dir), "--adapter", "otel", "--record-dir", str(rec_dir),
                    "--out", str(out_dir), "--llm-judge", "--judge-profile", "general",
                ])
            self.assertEqual(rc, 0)
            run_dirs = [p for p in out_dir.iterdir() if p.is_dir()]
            self.assertEqual(len(run_dirs), 1)
            traces = [
                json.loads(line)
                for line in (run_dirs[0] / "traces.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(traces), 1)
            tr = traces[0]
            # 缺少 plan 能力时应准确归 L2（不误报 L1），且写入 degraded 标记
            self.assertEqual(tr["layer"], "L2")
            self.assertEqual(tr["meta"]["attribution_mode"], "degraded")
            self.assertIn("plan", tr["meta"]["missing_capabilities"])

            # 3) reindex --rebuild --check
            labels = root / "labels.jsonl"
            labels.write_text("", encoding="utf-8")
            db_path = root / "index.db"
            rc_reidx = cli_main([
                "reindex", "--results-dir", str(out_dir), "--labels", str(labels),
                "--db", str(db_path), "--rebuild", "--check",
            ])
            self.assertEqual(rc_reidx, 0)


if __name__ == "__main__":
    unittest.main()
