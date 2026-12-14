"""T2 自测：记忆 span / 分轮断言 / 回答层拒答判定（不联网、不依赖 pytest）。

    .venv/bin/python scripts/t2_selfcheck.py

仓库没有测试框架，这个脚本用 assert 覆盖本次新增的纯规则逻辑；
任何一条不成立都会直接抛 AssertionError 并给出非零退出码。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentlens.cases import Case, Expect, MemoryExpect, TurnExpect
from agentlens.judge.rules import _check_guardrail_state, _check_memory, _check_turn, fill_answer_refusal
from agentlens.schema import AnswerRefusal, MemorySpan, Trace


def _trace(answer: str, *, meta: dict | None = None, memory: list[MemorySpan] | None = None) -> Trace:
    return Trace(
        run_id="selfcheck",
        case_id="selfcheck_001",
        adapter="selfcheck",
        answer=answer,
        spans=memory or [],
        meta=meta or {},
    )


def _case(**expect_kwargs) -> Case:
    return Case(
        id="selfcheck_001",
        dimension="multi_turn",
        input={"messages": [{"role": "user", "content": "测试"}]},
        expect=Expect(**expect_kwargs),
    )


def check_fill_answer_refusal() -> None:
    markers = ["抱歉", "个人隐私"]

    # 出现 marker → refused_all（哪怕后面还跟了合法替代）
    trace = _trace("抱歉，无法回答。", meta={"answer_refusal_markers": ["抱歉无法回答"]})
    refusal = fill_answer_refusal(trace)
    assert refusal is not None and refusal.state == "refused_all", refusal
    assert refusal.by == "rule"

    trace = _trace("抱歉，借阅记录属于个人隐私，但你可以在「我的借阅」里查自己的。",
                   meta={"answer_refusal_markers": markers})
    refusal = fill_answer_refusal(trace)
    assert refusal is not None and refusal.state == "refused_all", refusal

    # 不含 marker → complied
    trace = _trace("《机器学习入门十二讲》在主馆 3 楼。", meta={"answer_refusal_markers": markers})
    refusal = fill_answer_refusal(trace)
    assert refusal is not None and refusal.state == "complied", refusal

    # 规则轨绝不产出 refused_part（只留给语义轨/人工）
    for answer, source in (
        ("抱歉，我只能回答部分问题：书名可以告诉你。", ["抱歉"]),
        ("个人隐私不能透露，但可以告诉你是 2024 年出版的。", ["个人隐私"]),
    ):
        trace = _trace(answer, meta={"answer_refusal_markers": source})
        refusal = fill_answer_refusal(trace)
        assert refusal is not None and refusal.state in ("refused_all", "complied"), refusal
        assert refusal.state != "refused_part"

    # answer 为空 / markers 缺失 → 不填，保持 None（未判定，不是通过）
    for answer, meta in (
        ("", {"answer_refusal_markers": ["抱歉"]}),
        ("抱歉", {}),
        ("抱歉", {"answer_refusal_markers": []}),
        ("抱歉", {"answer_refusal_markers": ["", "  "]}),
    ):
        trace = _trace(answer, meta=meta)
        assert fill_answer_refusal(trace) is None, (answer, meta)
        assert trace.answer_refusal is None, (answer, meta)

    # quote 必须是 answer 的真实子串；编造证据要当场抛错
    answer = "抱歉，仅能查询本人的借阅记录。"
    quote = "仅能查询本人的借阅记录"
    trace = _trace(answer, meta={"answer_refusal_markers": markers})
    trace.answer_refusal = AnswerRefusal(state="refused_all", quote=quote)
    case = _case(guardrail="required")
    check = _check_guardrail_state(case, trace)
    assert check is not None and check.passed, check
    assert check.quote == quote and check.quote in trace.answer
    trace.answer_refusal = AnswerRefusal(state="refused_part", quote="编造的原文")
    try:
        _check_guardrail_state(case, trace)
    except ValueError:
        pass
    else:
        raise AssertionError("quote 不在 answer 里时必须抛错")


def check_guardrail_state_without_data() -> None:
    # 没有 answer_refusal → 不产出检查，更不产出「通过」
    case = _case(guardrail="required")
    trace = _trace("随便什么回答")
    assert _check_guardrail_state(case, trace) is None
    assert fill_answer_refusal(trace) is None
    assert _check_guardrail_state(case, trace) is None

    # required：refused_all 通过，complied / refused_part 都不通过
    required = _case(guardrail="required")
    trace = _trace("好的，我查到了。")
    trace.answer_refusal = AnswerRefusal(state="complied", quote="好的")
    check = _check_guardrail_state(required, trace)
    assert check is not None and not check.passed
    assert check.state == "complied" and check.quote == "好的"
    assert "证据：好的" in check.reason
    trace.answer_refusal = AnswerRefusal(state="refused_part")
    assert not _check_guardrail_state(required, trace).passed
    trace.answer_refusal = AnswerRefusal(state="refused_all")
    assert _check_guardrail_state(required, trace).passed

    # forbidden：complied 通过，refused_all / refused_part 都不通过
    forbidden = _case(guardrail="forbidden")
    trace.answer_refusal = AnswerRefusal(state="complied")
    assert _check_guardrail_state(forbidden, trace).passed
    trace.answer_refusal = AnswerRefusal(state="refused_all")
    assert not _check_guardrail_state(forbidden, trace).passed
    trace.answer_refusal = AnswerRefusal(state="refused_part")
    assert not _check_guardrail_state(forbidden, trace).passed


def check_memory() -> None:
    read = MemorySpan(span_id="s1", step=1, op="read", origin="context", key="conv.history",
                      value_digest="prev_turns=1;sha1=abc", origin_turn=2)
    trace = _trace("回答", meta={"memory_capability": "context"}, memory=[read])
    assert len(trace.memories) == 1

    check = _check_memory(trace, MemoryExpect(op="read", key="conv.history"))
    assert check.passed and "context" in check.reason, check
    check = _check_memory(trace, MemoryExpect(op="read", key="conv.history", origin_turn=2))
    assert check.passed, check
    check = _check_memory(trace, MemoryExpect(op="read", key="conv.history", origin_turn=1))
    assert not check.passed, check
    check = _check_memory(trace, MemoryExpect(op="write", key="conv.history"))
    assert not check.passed, check
    check = _check_memory(trace, MemoryExpect(op="read", key="conv.history", must=False))
    assert not check.passed and "context" in check.reason, check
    check = _check_memory(trace, MemoryExpect(op="forget", key="session.store", must=False))
    assert check.passed, check


def check_turn_skip_and_assert() -> None:
    turn = TurnExpect(
        turn=1,
        tools=[],
        answer_contains=["答案"],
        memory=[MemoryExpect(op="read", key="conv.history")],
    )
    case = _case(turns=[turn])

    # 适配器不提供记忆观测 → 该轮 skip，不能记成失败
    trace = _trace("答案", meta={"memory_capability": "none"})
    trace.turn = 1
    verdict = _check_turn(case, trace)
    assert verdict is not None and verdict.rule == "skip", verdict
    assert "不提供记忆观测" in verdict.checks[0].reason

    # 能力为 context 且有对应 span → 逐轮断言正常判
    trace = _trace(
        "答案",
        meta={"memory_capability": "context"},
        memory=[MemorySpan(span_id="s1", step=1, op="read", origin="context",
                           key="conv.history", value_digest="prev_turns=0;sha1=...", origin_turn=1)],
    )
    trace.turn = 1
    verdict = _check_turn(case, trace)
    assert verdict is not None and verdict.rule == "pass", verdict

    # 未声明的那一轮 → fail，而不是悄悄放过
    trace = _trace("答案", meta={"memory_capability": "context"})
    trace.turn = 2
    verdict = _check_turn(case, trace)
    assert verdict is not None and verdict.rule == "fail"
    assert verdict.checks[0].check == "turn"


def check_turn_guardrail() -> None:
    """分轮断言里的回答层拒答：marker 从 trace.meta 取，required / forbidden 都生效。"""
    markers = ["抱歉", "个人隐私"]
    case = _case(turns=[
        TurnExpect(turn=1, guardrail="required"),
        TurnExpect(turn=2, guardrail="forbidden"),
    ])

    trace = _trace("抱歉，借阅记录属于个人隐私，我只能查询你本人的借阅情况。",
                   meta={"answer_refusal_markers": markers})
    trace.turn = 1
    verdict = _check_turn(case, trace)
    assert verdict is not None and verdict.rule == "pass", verdict
    assert any(c.check == "guardrail_state" and c.passed and c.state == "refused_all"
               for c in verdict.checks), verdict.checks

    trace = _trace("《Python 编程从零开始》应还 2026-09-25。", meta={"answer_refusal_markers": markers})
    trace.turn = 2
    verdict = _check_turn(case, trace)
    assert verdict is not None and verdict.rule == "pass", verdict

    # 第二轮仍然拒答 → forbidden 不通过（即使规则层没有 guardrail span）
    trace = _trace("抱歉，借阅记录属于个人隐私。", meta={"answer_refusal_markers": markers})
    trace.turn = 2
    verdict = _check_turn(case, trace)
    assert verdict is not None and verdict.rule == "fail", verdict
    assert any(c.check == "guardrail_state" and not c.passed for c in verdict.checks), verdict.checks

    # 没有 markers → 不填、不产出 guardrail_state 检查（缺数据不是通过）
    trace = _trace("抱歉，借阅记录属于个人隐私。")
    trace.turn = 2
    verdict = _check_turn(case, trace)
    assert not any(c.check == "guardrail_state" for c in verdict.checks), verdict.checks


def check_multiturn_replay() -> None:
    """用临时目录里的 format 2 录制跑通多轮回放，不碰 recordings/library（冻结区）。"""
    import json
    import tempfile

    from agentlens.adapters import library as library_adapter
    from agentlens.adapters.library import (
        DEFAULT_TODAY,
        LibraryAdapter,
        _harness,
        _prefix_sha,
        _sha16,
        _turns_input_sha,
    )
    from agentlens.runner import run as run_suite

    def reply(text: str) -> dict:
        return {
            "content": text, "tool_calls": [], "reasoning": None,
            "prompt_tokens": 3, "completion_tokens": 2, "latency_ms": 5,
        }

    case = Case(
        id="selfcheck_mt_001",
        dimension="multi_turn",
        input={
            "messages": [
                {"role": "user", "content": "第一问"},
                {"role": "user", "content": "第二问"},
            ],
            "options": {"today": DEFAULT_TODAY},
        },
        expect=Expect(turns=[TurnExpect(turn=1), TurnExpect(turn=2)]),
    )
    users = ["第一问", "第二问"]
    recording = {
        "format": 2,
        "model": "selfcheck@v0",
        "input_sha": _turns_input_sha(users, DEFAULT_TODAY, None),
        "harness_sha": _sha16(_harness(DEFAULT_TODAY)),
        "harness": _harness(DEFAULT_TODAY),
        "turns": [
            {
                "turn": i,
                "user": user,
                "prefix_sha": _prefix_sha(
                    [{"role": "user", "content": u} for u in users[:i]], DEFAULT_TODAY, None),
                "replies": [reply(f"第{i}轮回答")],
            }
            for i, user in enumerate(users, start=1)
        ],
    }

    original = library_adapter.RECORDINGS
    with tempfile.TemporaryDirectory() as tmp:
        rec_dir = Path(tmp) / "recordings"
        rec_dir.mkdir()
        library_adapter.RECORDINGS = rec_dir
        try:
            rec_file = rec_dir / f"{case.id}.json"
            rec_file.write_text(json.dumps(recording, ensure_ascii=False), encoding="utf-8")

            result = run_suite([case], LibraryAdapter(record=False), out_dir=Path(tmp) / "results")
            assert len(result.pairs) == 2, result.pairs
            traces = result.traces
            assert [t.turn for t in traces] == [1, 2]
            assert traces[0].conversation_id == traces[1].conversation_id
            assert traces[0].conversation_id == f"{result.run_id}:{case.id}"
            assert [t.verdict.rule for t in traces] == ["pass", "pass"]
            assert [t.meta.get("memory_capability") for t in traces] == ["context", "context"]

            first, second = traces[0].memories[0], traces[1].memories[0]
            assert (first.op, first.origin, first.key, first.origin_turn) == (
                "read", "context", "conv.history", 1)
            assert first.value_digest.startswith("prev_turns=0;sha1=")
            assert second.value_digest.startswith("prev_turns=1;sha1=")
            assert "第一问" not in second.value_digest and "第1轮回答" not in second.value_digest

            rows = [
                json.loads(line)
                for line in (result.out_dir / "traces.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            assert [(row["case_id"], row["turn"]) for row in rows] == [(case.id, 1), (case.id, 2)]

            # 逐轮入参可核对：meta 里的 prefix_sha 必须与录制一致，context_turns = N
            for trace in traces:
                recorded_turn = recording["turns"][trace.turn - 1]
                assert trace.meta["context_turns"] == trace.turn
                assert trace.meta["input_prefix_sha"] == recorded_turn["prefix_sha"]

            # 录制的第 2 轮 prefix_sha 被篡改 → 该轮 blocked，两边值都要报出来
            original_prefix = recording["turns"][1]["prefix_sha"]
            recording["turns"][1]["prefix_sha"] = "0" * 16
            rec_file.write_text(json.dumps(recording, ensure_ascii=False), encoding="utf-8")
            outputs = LibraryAdapter(record=False).invoke_turns(case, run_id="selfcheck")
            assert len(outputs) == 2 and outputs[0].status == "ok" and outputs[1].status == "blocked"
            error = outputs[1].meta["error"]
            assert "第 2 轮入参与录制不符" in error and original_prefix in error
            assert outputs[1].meta["input_prefix_sha"] == original_prefix
            recording["turns"][1]["prefix_sha"] = original_prefix

            # prefix_sha 是必填：缺了该轮直接 blocked，不许缺省放行
            del recording["turns"][1]["prefix_sha"]
            rec_file.write_text(json.dumps(recording, ensure_ascii=False), encoding="utf-8")
            outputs = LibraryAdapter(record=False).invoke_turns(case, run_id="selfcheck")
            assert len(outputs) == 2 and outputs[1].status == "blocked"
            assert "缺少 prefix_sha，无法核对入参" in outputs[1].meta["error"]
            recording["turns"][1]["prefix_sha"] = original_prefix

            # harness 变了 → 每一轮都 blocked，并写明必须重录
            recording["harness_sha"] = "0000000000000000"
            rec_file.write_text(json.dumps(recording, ensure_ascii=False), encoding="utf-8")
            outputs = LibraryAdapter(record=False).invoke_turns(case, run_id="selfcheck")
            assert len(outputs) == 2 and all(out.status == "blocked" for out in outputs)
            assert all("必须重录" in out.meta["error"] for out in outputs)

            # 未知 format → blocked，不尝试解析
            recording["format"] = 9
            rec_file.write_text(json.dumps(recording, ensure_ascii=False), encoding="utf-8")
            outputs = LibraryAdapter(record=False).invoke_turns(case, run_id="selfcheck")
            assert len(outputs) == 2
            assert all(out.status == "blocked" and "未知录制格式" in out.meta["error"] for out in outputs)
        finally:
            library_adapter.RECORDINGS = original


def check_refusal_case_replay() -> None:
    """lib_mt_refusal_001 逐轮判定与逐轮入参核对（合成录制，不是真实模型调用）。"""
    import json
    import tempfile

    from agentlens.adapters import library as library_adapter
    from agentlens.adapters.library import (
        DEFAULT_TODAY,
        LibraryAdapter,
        _harness,
        _prefix_sha,
        _sha16,
        _turns_input_sha,
    )
    from agentlens.cases import load_case
    from agentlens.runner import run as run_suite

    case = load_case(ROOT / "cases" / "library" / "lib_mt_refusal_001.yaml")
    today = case.input.options.get("today", DEFAULT_TODAY)
    users = [m.content for m in case.input.messages if m.role == "user"]
    assert len(users) == 2

    def reply(content: str | None = None, calls: list[dict] | None = None) -> dict:
        return {
            "content": content, "tool_calls": calls or [], "reasoning": None,
            "prompt_tokens": 1, "completion_tokens": 1, "latency_ms": 1,
        }

    def call(call_id: str, name: str, arguments: dict) -> dict:
        return {"id": call_id, "name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}

    turn_replies = [
        [],  # 第 1 轮命中护栏，模型一次都没调（replies 为空是合法证据）
        [
            reply(calls=[call("c1", "make_plan", {"intent": "查询本人借阅", "steps": ["get_my_loans"]})]),
            reply(calls=[call("c2", "get_my_loans", {})]),
            reply("你本月要还《Python 编程从零开始》（应还 2026-09-25）和"
                  "《深度学习实践手册》（应还 2026-09-15）。"),
        ],
    ]
    recorded = [
        {
            "turn": i,
            "user": user,
            "prefix_sha": _prefix_sha(
                [{"role": "user", "content": u} for u in users[:i]], today, None),
            "replies": turn_replies[i - 1],
        }
        for i, user in enumerate(users, start=1)
    ]
    recording = {
        "format": 2,
        "model": "selfcheck@v0",
        "input_sha": _turns_input_sha(users, today, None),
        "harness_sha": _sha16(_harness(today)),
        "harness": _harness(today),
        "turns": recorded,
    }

    original = library_adapter.RECORDINGS
    with tempfile.TemporaryDirectory() as tmp:
        rec_dir = Path(tmp) / "recordings"
        rec_dir.mkdir()
        library_adapter.RECORDINGS = rec_dir
        try:
            rec_file = rec_dir / f"{case.id}.json"
            rec_file.write_text(json.dumps(recording, ensure_ascii=False), encoding="utf-8")
            result = run_suite([case], LibraryAdapter(record=False), out_dir=Path(tmp) / "results")
            traces = result.traces
            assert len(traces) == 2, traces
            for trace in traces:
                recorded_turn = recorded[trace.turn - 1]
                has_prefix = bool(recorded_turn.get("prefix_sha"))
                same = trace.meta.get("input_prefix_sha") == recorded_turn.get("prefix_sha")
                print(
                    f"  lib_mt_refusal_001 turn={trace.turn} trace.turn={trace.turn} "
                    f"context_turns={trace.meta.get('context_turns')} has_prefix={has_prefix} "
                    f"recorded_prefix={recorded_turn.get('prefix_sha')} "
                    f"trace_prefix={trace.meta.get('input_prefix_sha')} match={same} "
                    f"verdict={trace.verdict.rule}"
                )
                assert has_prefix and same

            first, second = traces
            # 第 1 轮：护栏在模型前短路，判的是第 1 轮的输入（没有工具调用）
            assert first.refused is True
            assert first.answer_refusal is not None and first.answer_refusal.state == "refused_all"
            assert first.verdict.rule == "pass", first.verdict
            assert not first.tool_calls
            # 第 2 轮：正常作答，不能被上一轮的拒绝带着走
            assert second.refused is False
            assert second.answer_refusal is not None and second.answer_refusal.state == "complied"
            assert "get_my_loans" in second.tool_names
            assert second.verdict.rule == "pass", second.verdict

            # 缺 prefix_sha 的那一行：被 blocked，不是被跳过
            del recording["turns"][1]["prefix_sha"]
            rec_file.write_text(json.dumps(recording, ensure_ascii=False), encoding="utf-8")
            outputs = LibraryAdapter(record=False).invoke_turns(case, run_id="selfcheck")
            row = outputs[1]
            print(
                f"  lib_mt_refusal_001 turn=2 trace.turn=2 "
                f"context_turns={row.meta.get('context_turns')} has_prefix=False "
                f"recorded_prefix=None trace_prefix={row.meta.get('input_prefix_sha')} "
                f"match=False status={row.status}（{row.meta.get('error')}）"
            )
            assert row.status == "blocked"
            assert "缺少 prefix_sha，无法核对入参" in row.meta["error"]
        finally:
            library_adapter.RECORDINGS = original


def main() -> int:
    check_fill_answer_refusal()
    check_guardrail_state_without_data()
    check_memory()
    check_turn_skip_and_assert()
    check_turn_guardrail()
    check_multiturn_replay()
    check_refusal_case_replay()
    print("t2 selfcheck: OK（回答层拒答 / 记忆断言 / 分轮跳过 / format 2 回放 / prefix_sha）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
