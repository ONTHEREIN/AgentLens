"""plan step 参数保留与解析失败的运行级 error 自测。

    .venv/bin/python scripts/plan_step_selftest.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentlens.adapters.base import AgentOutput, BaseAdapter  # noqa: E402
from agentlens.cases import Case, Expect, PlanStepParseError, parse_step  # noqa: E402
from agentlens.runner import run  # noqa: E402
from agentlens.schema import PlanSpan  # noqa: E402


class _Adapter(BaseAdapter):
    name = "selfcheck"
    model = "selfcheck@v0"

    def __init__(self, steps: list[str]) -> None:
        self.steps = steps

    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:
        return AgentOutput(status="ok", spans=[
            PlanSpan(span_id="s1", step=1, intent="自测", steps=self.steps)])


def _case(case_id: str) -> Case:
    return Case(id=case_id, dimension="tool_use",
                input={"messages": [{"role": "user", "content": "自测"}]}, expect=Expect())


def main() -> int:
    assert parse_step("search_books") == ("search_books", {})
    assert parse_step("get_grades(year=2025, term=2)") == ("get_grades", {"year": 2025, "term": 2})
    try:
        parse_step("get_grades(year=")
    except PlanStepParseError as exc:
        assert exc.step == "get_grades(year=" and "never closed" in exc.detail, exc.detail
    else:
        raise AssertionError("非法计划步没有抛 PlanStepParseError")
    print("解析：裸名 / 带参数保留 / 非法步抛错 均正确")

    with tempfile.TemporaryDirectory() as tmp:
        ok = run([_case("sc_plan_ok")], _Adapter(["get_grades(year=2025, term=2)"]),
                 out_dir=Path(tmp))
        span = ok.traces[0].plan
        assert span.step_args == [{"year": 2025, "term": 2}], span.step_args
        print(f"保留：plan.steps={span.steps} step_args={span.step_args}")

        bad = run([_case("sc_plan_bad")], _Adapter(["get_grades(year="]), out_dir=Path(tmp))
        trace = bad.traces[0]
        assert trace.status == "error", trace.status
        assert trace.verdict.rule == "skip", trace.verdict.rule
        assert trace.layer is None
        assert trace.meta["harness_error"]["kind"] == "plan_step_parse"
        assert bad.metrics()["error"] == 1, bad.metrics()
        assert bad.summary()["errors"][0]["case_id"] == "sc_plan_bad"
        print(f"失败：status={trace.status} verdict={trace.verdict.rule} layer={trace.layer} "
              f"metrics.error={bad.metrics()['error']} summary.errors=1")
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
