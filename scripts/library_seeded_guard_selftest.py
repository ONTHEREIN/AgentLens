"""library 适配器的非 user 种子消息守卫（适配器级，不做全局加载拒绝）。

正向：input.messages 含 assistant 的 library 用例，单轮路径与多轮路径都必须
`status=blocked` / `verdict=skip` / `meta.harness_error.kind=seeded_non_user_message`，
理由写明「library 适配器只使用 user 消息，多轮历史由上一轮运行回填，用例不得播种 assistant」。

反向：onegzus 的种子用例照常交给适配器 —— 守卫只在 library 适配器里。
将来若有人把它挪成全局守卫，这条会红（哪怕本机没有软帮手环境，
它的 blocked 原因也不能是 seeded_non_user_message）。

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
        reverse = run([case], OneGzusAdapter(record=False), out_dir=Path(tmp))
        for _, trace in reverse.pairs:
            error = trace.meta.get("harness_error") or {}
            assert error.get("kind") != "seeded_non_user_message", (
                f"onegzus 的种子用例被 library 的守卫挡下了：{error!r}（守卫被挪成全局？）")
            assert DETAIL not in str(trace.meta.get("error") or ""), trace.meta
        status = [trace.status for _, trace in reverse.pairs]
        api = Path(os.environ.get("ONEGZUS_API_DIR", DEFAULT_API_DIR)) / ".venv" / "bin" / "python"
        if api.exists():
            assert status != ["blocked"], f"软帮手环境在，种子用例不该 blocked：{reverse.pairs[0][1].meta}"
            print(f"反向·onegzus：种子 assistant 照常执行（status={status}）")
        else:
            print(f"反向·onegzus：种子 assistant 未被守卫挡（status={status}；"
                  f"本机无软帮手环境，blocked 原因是缺环境，不是种子守卫）")
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
