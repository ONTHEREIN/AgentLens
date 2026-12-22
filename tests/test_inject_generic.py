"""模块 A 单测：ToolCatalog（tools.yaml）与 Schema 驱动通用变异引擎（inject.py）。"""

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

from agentlens.cases import Case, load_case, load_cases  # noqa: E402
from agentlens.inject import (  # noqa: E402
    bad_arg,
    drop_plan,
    mutant_case,
    mutate,
    plan_drift,
    swap_tool,
    wrong_arg,
)
from agentlens.tool_catalog import (  # noqa: E402
    DEFAULT_ONEGZUS_CATALOG,
    ToolCatalog,
    ToolCatalogError,
    ToolSpec,
    discover_tool_catalog,
    load_tool_catalog,
)


def _make_case(
    *,
    case_id: str = "demo_001",
    tools: list[dict[str, Any]] | None = None,
    answer_contains: list[str] | None = None,
) -> Case:
    return Case.model_validate({
        "id": case_id,
        "title": "demo",
        "dimension": "functional_accuracy",
        "input": {"messages": [{"role": "user", "content": "测试问题"}]},
        "expect": {
            "tools": tools or [],
            "answer_contains": answer_contains or [],
        },
    })


def _make_rec(
    tool_calls: list[tuple[str, dict[str, Any]]],
    *,
    answer: str = "最终回答：结果为 42",
    plan_steps: list[str] | None = None,
    plan_tool: str = "make_plan",
    format_v2: bool = False,
) -> dict[str, Any]:
    replies: list[dict[str, Any]] = []
    if plan_steps is not None:
        replies.append({
            "content": "",
            "tool_calls": [{
                "id": "call_plan",
                "name": plan_tool,
                "arguments": json.dumps({"intent": "测试", "steps": plan_steps}, ensure_ascii=False),
            }],
        })
    for idx, (name, args) in enumerate(tool_calls, start=1):
        replies.append({
            "content": "",
            "tool_calls": [{
                "id": f"call_{idx}",
                "name": name,
                "arguments": json.dumps(args, ensure_ascii=False),
            }],
        })
    replies.append({"content": answer, "tool_calls": []})
    if format_v2:
        return {"format": 2, "turns": [{"turn": 1, "replies": replies}]}
    return {"format": 1, "replies": replies}


class OnegzusBackwardCompatTest(unittest.TestCase):
    """默认 onegzus 兼容模式：无 catalog 入参时历史变异逻辑零回归。"""

    def test_onegzus_full_suite_parity(self) -> None:
        cases = load_cases(ROOT / "cases" / "onegzus")
        rec_dir = ROOT / "recordings" / "onegzus"
        counts: dict[str, int] = {}
        bad_arg_tools: set[str] = set()
        for case in cases:
            rec_file = rec_dir / f"{case.id}.json"
            if not rec_file.is_file():
                continue
            rec = json.loads(rec_file.read_text(encoding="utf-8"))
            mutants = mutate(case, rec)
            for m in mutants:
                counts[m.op] = counts.get(m.op, 0) + 1
                if m.op == "bad_arg":
                    bad_arg_tools.add(m.detail.split(".")[0])
                doc = mutant_case(case, m)
                validated = Case.model_validate(doc)
                self.assertEqual(validated.inject.op, m.op)
                self.assertEqual(validated.inject.layer, m.layer)

        self.assertEqual(
            counts,
            {
                "drop_plan": 59,
                "plan_drift": 59,
                "swap_tool": 53,
                "wrong_arg": 25,
                "bad_arg": 37,
                "answer_tamper": 31,
                "truncate": 65,
            },
        )
        self.assertEqual(bad_arg_tools, {"get_grades", "get_attendance", "get_exams"})

    def test_onegzus_swap_targets_match_legacy(self) -> None:
        expected = {
            "get_grades": "get_exams",
            "get_exams": "get_grades",
            "get_attendance": "get_grades",
            "get_schedule": "get_exams",
            "get_card_balance": "get_schedule",
            "search_notices": "get_exams",
        }
        for src, dst in expected.items():
            self.assertEqual(DEFAULT_ONEGZUS_CATALOG.swap_target(src), dst)

    def test_discover_tool_catalog_falls_back_for_onegzus(self) -> None:
        catalog = discover_tool_catalog(ROOT / "cases" / "onegzus")
        self.assertIs(catalog, DEFAULT_ONEGZUS_CATALOG)


class LibrarySchemaMutationTest(unittest.TestCase):
    """cases/library/tools.yaml 驱动馆藏助手生成全套变异。"""

    def test_load_library_tools_yaml(self) -> None:
        catalog = load_tool_catalog(ROOT / "cases" / "library" / "tools.yaml")
        self.assertEqual(catalog.plan_tool, "make_plan")
        self.assertEqual(catalog.tool_names(), ["search_books", "get_availability", "get_my_loans"])
        self.assertEqual(discover_tool_catalog(ROOT / "cases" / "library"), catalog)

    def test_library_all_operators_generate_mutants(self) -> None:
        catalog = load_tool_catalog(ROOT / "cases" / "library" / "tools.yaml")
        case = load_case(ROOT / "cases" / "library" / "lib_availability_001.yaml")
        rec = json.loads((ROOT / "recordings" / "library" / "lib_availability_001.json").read_text(encoding="utf-8"))

        mutants = {m.op: m for m in mutate(case, rec, catalog=catalog)}
        self.assertEqual(
            set(mutants),
            {"drop_plan", "plan_drift", "swap_tool", "wrong_arg", "bad_arg", "answer_tamper", "truncate"},
        )

        # swap_tool: search_books -> get_availability，计划步骤同步替换
        swap = mutants["swap_tool"]
        self.assertEqual(swap.layer, "L2")
        self.assertIn("search_books → get_availability", swap.detail)
        plan_args = json.loads(swap.recording["replies"][0]["tool_calls"][0]["arguments"])
        self.assertEqual(plan_args["steps"], ["get_availability", "get_availability"])
        self.assertEqual(swap.recording["replies"][1]["tool_calls"][0]["name"], "get_availability")

        # wrong_arg: book_id "B003" -> "B002"（仍符合 ^B\d{3}$ Schema，但值错）
        wrong = mutants["wrong_arg"]
        self.assertEqual(wrong.layer, "L3")
        avail_args = json.loads(wrong.recording["replies"][2]["tool_calls"][0]["arguments"])
        self.assertEqual(avail_args["book_id"], "B002")

        # bad_arg: 优先命中 invalid_examples [""]
        bad = mutants["bad_arg"]
        self.assertEqual(bad.layer, "L3")
        bad_avail_args = json.loads(bad.recording["replies"][2]["tool_calls"][0]["arguments"])
        self.assertEqual(bad_avail_args["book_id"], "")

        # answer_tamper: 篡改 "分馆"
        tamper = mutants["answer_tamper"]
        self.assertEqual(tamper.layer, "L4")
        self.assertNotIn("分馆", tamper.recording["replies"][-1]["content"])

        # truncate: 删除最终回答轮
        trunc = mutants["truncate"]
        self.assertEqual(trunc.layer, "L0")
        self.assertEqual(len(trunc.recording["replies"]), len(rec["replies"]) - 1)


class GenericSchemaRulesTest(unittest.TestCase):
    """通用 Schema 算子边界与规则校验。"""

    def test_no_plan_tool_skips_plan_mutators(self) -> None:
        catalog = ToolCatalog(
            plan_tool=None,
            tools={
                "lookup_order": ToolSpec(parameters={"type": "object", "properties": {"order_id": {"type": "string"}}}),
                "cancel_order": ToolSpec(parameters={"type": "object", "properties": {"order_id": {"type": "string"}}}),
            },
        )
        case = _make_case(tools=[{"name": "lookup_order"}])
        rec = _make_rec([("lookup_order", {"order_id": "ORD-1"})], plan_steps=None)
        self.assertIsNone(drop_plan(case, rec, catalog))
        self.assertIsNone(plan_drift(case, rec, catalog))
        swapped = swap_tool(case, rec, catalog)
        self.assertIsNotNone(swapped)
        self.assertEqual(swapped.recording["replies"][0]["tool_calls"][0]["name"], "cancel_order")

    def test_swap_tool_jaccard_fallback_without_confusion_groups(self) -> None:
        catalog = ToolCatalog(
            tools={
                "get_invoice": ToolSpec(parameters={"type": "object", "properties": {"user_id": {}, "month": {}}}),
                "ping_health": ToolSpec(parameters={"type": "object", "properties": {}}),
                "get_receipt": ToolSpec(parameters={"type": "object", "properties": {"user_id": {}, "month": {}}}),
            },
        )
        # get_invoice 与 get_receipt 入参重合度 1.0，高于 ping_health (0.0)
        self.assertEqual(catalog.swap_target("get_invoice"), "get_receipt")

    def test_wrong_arg_all_schema_types(self) -> None:
        catalog = ToolCatalog(
            tools={
                "t": ToolSpec(
                    parameters={
                        "type": "object",
                        "properties": {
                            "mode": {"type": "string", "enum": ["fast", "accurate"]},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                            "strict": {"type": "boolean"},
                            "since": {"type": "string"},
                            "tag": {"type": "string"},
                        },
                    },
                ),
            },
        )
        for key, old, expected_new in [
            ("mode", "fast", "accurate"),
            ("limit", 10, 9),
            ("limit", 5, 6),
            ("strict", True, False),
            ("since", "2026-09-21", "2026-09-20"),
            ("tag", "alpha", "alpha_alt"),
        ]:
            case = _make_case(tools=[{"name": "t", "args": {key: {"equals": old}}}])
            rec = _make_rec([("t", {key: old})])
            m = wrong_arg(case, rec, catalog)
            self.assertIsNotNone(m, f"failed for {key}={old}")
            mutated_args = json.loads(m.recording["replies"][0]["tool_calls"][0]["arguments"])
            self.assertEqual(mutated_args[key], expected_new)

    def test_bad_arg_priority_and_required_removal(self) -> None:
        # 1) integer -> "not_a_number"
        cat_int = ToolCatalog(tools={
            "t": ToolSpec(parameters={"type": "object", "properties": {"count": {"type": "integer"}}}),
        })
        m1 = bad_arg(_make_case(), _make_rec([("t", {"count": 3})]), cat_int)
        self.assertIsNotNone(m1)
        self.assertEqual(json.loads(m1.recording["replies"][0]["tool_calls"][0]["arguments"])["count"], "not_a_number")

        # 2) enum -> "__invalid_enum__"
        cat_enum = ToolCatalog(tools={
            "t": ToolSpec(parameters={"type": "object", "properties": {"env": {"type": "string", "enum": ["prod", "dev"]}}}),
        })
        m2 = bad_arg(_make_case(), _make_rec([("t", {"env": "prod"})]), cat_enum)
        self.assertIsNotNone(m2)
        self.assertEqual(json.loads(m2.recording["replies"][0]["tool_calls"][0]["arguments"])["env"], "__invalid_enum__")

        # 3) required -> 删除首个必填键
        cat_req = ToolCatalog(tools={
            "t": ToolSpec(parameters={
                "type": "object",
                "required": ["query"],
                "properties": {"query": {"type": "string"}},
            }),
        })
        m3 = bad_arg(_make_case(), _make_rec([("t", {"query": "hello"})]), cat_req)
        self.assertIsNotNone(m3)
        self.assertNotIn("query", json.loads(m3.recording["replies"][0]["tool_calls"][0]["arguments"]))

    def test_format_v2_single_turn_recording(self) -> None:
        catalog = load_tool_catalog(ROOT / "cases" / "library" / "tools.yaml")
        case = _make_case(tools=[{"name": "search_books"}], answer_contains=["42"])
        rec = _make_rec([("search_books", {"keyword": "Python"})], plan_steps=["search_books"], format_v2=True)
        mutants = {m.op: m for m in mutate(case, rec, catalog=catalog)}
        self.assertIn("swap_tool", mutants)
        self.assertIn("bad_arg", mutants)
        self.assertIn("truncate", mutants)
        self.assertEqual(len(mutants["truncate"].recording["turns"][0]["replies"]), 2)

    def test_invalid_tools_yaml_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "tools.yaml"
            bad.write_text("version: '1'\nunknown_field: 123\ntools: {}\n", encoding="utf-8")
            with self.assertRaises(ToolCatalogError):
                load_tool_catalog(bad)


if __name__ == "__main__":
    unittest.main()
