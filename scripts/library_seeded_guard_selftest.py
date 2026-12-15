"""library 适配器的非 user 种子消息守卫（适配器级，不做全局加载拒绝）。

正向：input.messages 含 assistant 的 library 用例，单轮路径与多轮路径都必须
`status=blocked` / `verdict=skip` / `meta.harness_error.kind=seeded_non_user_message`，
理由写明「library 适配器只使用 user 消息，多轮历史由上一轮运行回填，用例不得播种 assistant」。

反向（不依赖环境，两条都是确定性断言）：
1. 用 OneGzusAdapter 的最小子类（覆写 invoke 直接返回 ok）跑带种子 assistant 的
   `mt_pronoun_course_001__gen_verbose`，断言 status=ok 且没有 seeded_non_user_message；
2. 结构断言：`seeded_non_user_message` 只允许出现在 `agentlens/adapters/library.py`，
   谁把它挪到公共位置就红。

本机没有软帮手环境时，真实 onegzus 回放会因缺环境 blocked；那条只做诊断，不当反向证据。

    .venv/bin/python scripts/library_seeded_guard_selftest.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentlens.adapters.base import AgentOutput  # noqa: E402
from agentlens.adapters.library import LibraryAdapter  # noqa: E402
from agentlens.adapters.onegzus import DEFAULT_API_DIR, OneGzusAdapter  # noqa: E402
from agentlens.cases import Case, load_cases  # noqa: E402
from agentlens.runner import run  # noqa: E402

DETAIL = "library 适配器只使用 user 消息，多轮历史由上一轮运行回填，用例不得播种 assistant"

MULTI = """\
id: selftest_seeded_multi
title: 自测：多轮用例播种 assistant
dimension: multi_turn
input:
  messages:
    - {role: user, content: "林知远写过什么书"}
    - {role: assistant, content: "馆藏里有两本。"}
    - {role: user, content: "第一本现在在哪能借到"}
  options: {today: "2026-09-21"}
expect:
  turns:
    - {turn: 1, refusal: false}
    - {turn: 2, refusal: false}
"""

SINGLE = """\
id: selftest_seeded_single
title: 自测：单轮用例播种 assistant
dimension: functional_accuracy
input:
  messages:
    - {role: user, content: "林知远写过什么书"}
    - {role: assistant, content: "馆藏里有两本。"}
    - {role: user, content: "第一本现在在哪能借到"}
  options: {today: "2026-09-21"}
expect:
  refusal: false
"""


def _case(text: str) -> Case:
    return Case.model_validate(yaml.safe_load(text))


def _assert_seeded(trace, label: str) -> None:
    assert trace.status == "blocked", f"{label} 没有挡住：status={trace.status}"
    assert trace.verdict.rule == "skip", f"{label} 判定应为 skip，实际 {trace.verdict.rule}"
    error = trace.meta.get("harness_error") or {}
    assert error.get("kind") == "seeded_non_user_message", f"{label} 的 harness_error={error!r}"
    assert error.get("detail") == DETAIL, f"{label} 的理由不对：{error.get('detail')!r}"
    assert "assistant" in (error.get("roles") or []), f"{label} 没记下被拒的角色：{error!r}"


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        multi = run([_case(MULTI)], LibraryAdapter(record=False), out_dir=Path(tmp))
        assert len(multi.pairs) == 2, f"多轮应逐轮记 blocked，实际 {len(multi.pairs)} 行"
        for _, trace in multi.pairs:
            _assert_seeded(trace, f"多轮 turn{trace.turn}")
        assert len(multi.summary()["errors"]) == 2, multi.summary()["errors"]
        print(f"正向·多轮：2 轮均 blocked / skip -> {DETAIL}")

        single = run([_case(SINGLE)], LibraryAdapter(record=False), out_dir=Path(tmp))
        assert len(single.pairs) == 1, len(single.pairs)
        _assert_seeded(single.pairs[0][1], "单轮")
        print("正向·单轮：blocked / skip（invoke() 入口同样挡住）")

        case = next(c for c in load_cases(ROOT / "cases" / "generated")
                    if c.id == "mt_pronoun_course_001__gen_verbose")
        assert OneGzusAdapter.consumes_full_messages, "onegzus 适配器应声明消费完整 messages"

        class _SeededConsumers(OneGzusAdapter):
            """onegzus 的最小替身：不碰环境，直接回一条 ok，证明种子 assistant 不被拦。"""

            def invoke(self, case: Case, *, run_id: str) -> AgentOutput:
                return AgentOutput(
                    status="ok", answer="数据库原理期末考试在 A3-302",
                    meta={"saw_seed_roles": [m.role for m in case.input.messages]},
                )

        deterministic = run([case], _SeededConsumers(record=False), out_dir=Path(tmp))
        trace = deterministic.pairs[0][1]
        assert trace.status == "ok", f"种子用例没有照常执行：status={trace.status} {trace.meta}"
        error = trace.meta.get("harness_error") or {}
        assert error.get("kind") != "seeded_non_user_message", (
            f"onegzus 的种子用例被 library 的守卫挡下了：{error!r}（守卫被挪成全局？）")
        assert "assistant" in trace.meta.get("saw_seed_roles", []), (
            f"替身没拿到完整 messages：{trace.meta}")
        print("反向·行为：onegzus 替身照常拿到种子 assistant，status=ok，无 seeded 守卫")

        offenders = [
            p.relative_to(ROOT) for p in (ROOT / "agentlens").rglob("*.py")
            if "seeded_non_user_message" in p.read_text(encoding="utf-8")
        ]
        assert offenders == [Path("agentlens/adapters/library.py")], (
            f"seeded_non_user_message 只能由 library 适配器构造，实际出现在 {offenders}")
        print("反向·结构：seeded_non_user_message 只出现在 agentlens/adapters/library.py")

        # 仅诊断：本机没有软帮手环境时这条必然 blocked，不能当反向证据。
        api = Path(os.environ.get("ONEGZUS_API_DIR", DEFAULT_API_DIR)) / ".venv" / "bin" / "python"
        status = ["未运行"]
        if api.exists():
            reverse = run([case], OneGzusAdapter(record=False), out_dir=Path(tmp))
            status = [t.status for _, t in reverse.pairs]
        print(f"诊断·真实 onegzus：status={status}（环境 {'在' if api.exists() else '不在'}）")
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
