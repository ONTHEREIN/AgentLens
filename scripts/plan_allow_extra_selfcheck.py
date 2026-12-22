"""用例级 plan 豁免自测：字段校验、判定/归因同口径、豁免计数（不联网、不依赖 pytest）。

    .venv/bin/python scripts/plan_allow_extra_selfcheck.py

仓库没有测试框架，这里用 assert 覆盖 PlanAllowExtra 的契约；
任何一条不成立都会直接抛 AssertionError 并给出非零退出码。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentlens.attribute import attribute  # noqa: E402
from agentlens.cases import Case, plan_exemption_count, plan_exemption_records, plan_gap  # noqa: E402
from agentlens.judge.rules import judge  # noqa: E402
from agentlens.schema import Trace  # noqa: E402

BASE = {
    "id": "selfcheck_001",
    "dimension": "tool_use",
    "input": {"messages": [{"role": "user", "content": "图书馆有没有讲机器学习的书"}]},
}


def case(**expect) -> Case:
    return Case(**BASE, expect=expect)


def trace(plan_steps: list[str], calls: list[str]) -> Trace:
    spans: list[dict] = [
        {"span": "plan", "span_id": "p", "step": 0, "intent": "检索", "steps": plan_steps}
    ]
    for i, name in enumerate(calls):
        spans.append({"span": "tool_call", "span_id": f"t{i}", "step": i + 1, "name": name, "args": {}})
    return Trace.model_validate({
        "run_id": "selfcheck",
        "case_id": "selfcheck_001",
        "adapter": "selfcheck",
        "answer": "可以借",
        "spans": spans,
    })


def plan_check(c: Case, t: Trace):
    return next(ck for ck in judge(c, t).checks if ck.check == "plan")


def rejects(description: str, **expect) -> None:
    try:
        case(**expect)
    except Exception:  # noqa: BLE001 - 只要报错就算挡住
        return
    raise AssertionError(f"应当拒绝：{description}")


def main() -> int:
    # ---------------------------------------------------------------- 字段校验

    ALLOW = {"tools": ["get_availability"], "reason": "命中后才决定查哪几本"}
    rejects("exact 模式带豁免", mode="exact", plan_allow_extra=ALLOW)
    rejects("多轮用例带豁免", mode="contains", turns=[{"turn": 1}], plan_allow_extra=ALLOW)
    rejects("纯空白的理由", mode="contains", plan_allow_extra={"tools": ["get_availability"], "reason": "   "})
    rejects("空理由", mode="contains", plan_allow_extra={"tools": ["get_availability"], "reason": ""})
    rejects("工具名带参数", mode="contains", plan_allow_extra={"tools": ["get_availability(book_id=1)"], "reason": "r"})
    rejects("重复工具", mode="contains", plan_allow_extra={"tools": ["a", "a"], "reason": "r"})
    rejects("与 forbid_tools 冲突", mode="contains", forbid_tools=["a"], plan_allow_extra={"tools": ["a"], "reason": "r"})
    try:
        Case(**{**BASE, "source": "llm"}, expect={"mode": "contains", "plan_allow_extra": ALLOW})
    except Exception:
        pass
    else:
        raise AssertionError("应当拒绝：非 golden 用例带豁免")

    # 理由两端的空白被清掉，报告里不会出现「（ ）」
    assert case(mode="contains", plan_allow_extra={"tools": ["a"], "reason": "  说明  "}
                ).expect.plan_allow_extra.reason == "说明"

    # ---------------------------------------------------------------- 判定与归因同口径

    allowed = case(mode="contains", plan_allow_extra=ALLOW)
    strict = case(mode="contains")

    # 计划放行的计划外调用：pass，理由里写明放行项
    ck = plan_check(allowed, trace(["search_books"], ["search_books", "get_availability", "get_availability"]))
    assert ck.passed and "get_availability×2" in ck.reason, ck.reason

    # 未声明放行的计划外调用：fail
    ck = plan_check(allowed, trace(["search_books"], ["search_books", "get_exams"]))
    assert not ck.passed and "get_exams" in ck.reason, ck.reason

    # 计划了未执行：豁免不能救
    ck = plan_check(allowed, trace(["search_books", "get_availability"], ["search_books"]))
    assert not ck.passed and "计划了未执行" in ck.reason, ck.reason

    # 空 plan 只调放行工具：判定与归因都必须算脱节（曾经分叉：judge 放行、attribute 判 L1）
    t = trace([], ["get_availability"])
    ck = plan_check(allowed, t)
    assert not ck.passed and "未给出任何步骤" in ck.reason, ck.reason
    att = attribute(allowed, t)
    assert att.layer == "L1" and "未给出任何步骤" in att.reason, att.reason

    # 空 plan 调期望工具：改动前后都失败
    assert not plan_check(strict, trace([], ["search_books"])).passed

    # 放行的工具没有真的被调用：正常判过，不留痕
    ck = plan_check(allowed, trace(["search_books"], ["search_books"]))
    assert ck.passed and "已按用例声明放行" not in ck.reason, ck.reason

    # ---------------------------------------------------------------- 豁免计数（summary 用）

    assert plan_exemption_count(allowed, ["search_books"], ["search_books", "get_availability", "get_availability"]) == {
        "get_availability": 2
    }
    assert plan_exemption_count(strict, ["search_books"], ["search_books", "get_availability"]) == {}
    assert plan_gap(["search_books"], ["search_books"], ["get_availability"]).allowed == []

    # 汇总口径：--repeat N 只多出样本，不多出记录；多轮用例按轮次分开
    repeat = plan_exemption_records([
        (allowed, 0, ["search_books"], ["search_books", "get_availability"]),
        (allowed, 0, ["search_books"], ["search_books", "get_availability"]),
    ])
    assert len(repeat) == 1, repeat
    assert repeat[0]["samples"] == 2 and repeat[0]["calls"] == 2 and repeat[0]["tools"] == {"get_availability": 2}, repeat

    turns = plan_exemption_records([
        (allowed, 1, ["search_books"], ["search_books", "get_availability"]),
        (allowed, 2, ["search_books"], ["search_books", "get_availability"]),
    ])
    assert len(turns) == 2 and {r["turn"] for r in turns} == {1, 2}, turns
    assert all(r["samples"] == 1 for r in turns), turns

    assert plan_exemption_records([
        (strict, 0, ["search_books"], ["search_books", "get_availability"])
    ]) == [], "未声明豁免的用例不该出现在汇总里"

    print("plan_allow_extra selfcheck OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
