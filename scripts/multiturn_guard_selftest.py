"""多轮守卫：适配器没有覆盖 invoke_turns 时，声明的每一轮都必须记 blocked + harness_error。

默认 `BaseAdapter.invoke_turns` 只返回一个输出（整条用例当单轮跑），拿它当第 1 轮
就是静默假绿。守卫要求 `multi_turn && len(outputs) != len(case.expect.turns)` 时，
每一轮（含第 1 轮）都 blocked，summary 里不出现通过。

    .venv/bin/python scripts/multiturn_guard_selftest.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentlens.adapters.base import AgentOutput, BaseAdapter  # noqa: E402
from agentlens.cases import Case, CaseInput, Expect, Message, TurnExpect  # noqa: E402
from agentlens.runner import run  # noqa: E402


class _SingleTurnAdapter(BaseAdapter):
    """只实现 invoke：invoke_turns 走默认实现，只返回一个输出。"""

    name = "guard-single"
    model = "guard@v0"

    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:
        return AgentOutput(status="ok", answer="这条输出不是真正的第 1 轮")


class _TwoTurnAdapter(BaseAdapter):
    """覆盖 invoke_turns，按声明轮数返回两个输出（守卫不应误伤）。"""

    name = "guard-two"
    model = "guard@v0"

    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:
        return self.invoke_turns(case, run_id=run_id)[0]

    def invoke_turns(self, case: Case, *, run_id: str) -> list[AgentOutput]:
        return [AgentOutput(status="ok", answer="第一轮"), AgentOutput(status="ok", answer="好")]


def _case() -> Case:
    return Case(
        id="sc_guard_mt",
        dimension="multi_turn",
        input=CaseInput(messages=[
            Message(role="user", content="第一轮"),
            Message(role="user", content="第二轮"),
        ]),
        expect=Expect(turns=[TurnExpect(turn=1), TurnExpect(turn=2, answer_contains=["好"])]),
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        # 1) 没覆盖 invoke_turns：两个声明轮全部 blocked + harness_error，不能有通过
        bad = run([_case()], _SingleTurnAdapter(), out_dir=Path(tmp))
        assert len(bad.pairs) == 2, f"期望 2 行，实际 {len(bad.pairs)}"
        for want_turn, (_, trace) in zip((1, 2), bad.pairs):
            assert trace.turn == want_turn, (trace.turn, want_turn)
            assert trace.status == "blocked", trace.status
            assert trace.verdict.rule == "skip", trace.verdict.rule
            error = trace.meta["harness_error"]
            assert error["kind"] == "turn_count_mismatch", error
            assert (error["expected"], error["actual"]) == (2, 1), error
            print(f"第 {trace.turn} 轮：status={trace.status} verdict={trace.verdict.rule} "
                  f"harness_error={error}")
        metrics = bad.metrics()
        assert metrics["pass"] == 0 and metrics["fail"] == 0, metrics
        summary = bad.summary()
        assert all(row["verdict"] != "pass" for row in summary["cases"]), summary["cases"]
        print(f"summary：通过 {metrics['pass']} · 失败 {metrics['fail']} · 跳过 {metrics['skip']}，无一行通过")

        # 2) 覆盖了 invoke_turns：正常逐轮判定，守卫不误伤
        good = run([_case()], _TwoTurnAdapter(), out_dir=Path(tmp))
        assert [t.turn for _, t in good.pairs] == [1, 2], [t.turn for _, t in good.pairs]
        assert all(t.meta.get("harness_error") is None for _, t in good.pairs)
        print(f"覆盖 invoke_turns：轮次 {[t.turn for _, t in good.pairs]}，"
              f"verdict={[t.verdict.rule for _, t in good.pairs]}")
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
