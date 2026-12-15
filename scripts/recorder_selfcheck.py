"""录制器 format 2 自测（六条，不联网、不写真实 recordings/）。

    .venv/bin/python scripts/recorder_selfcheck.py

桩的回复按真实形状造（content / tool_calls / reasoning / tokens / latency_ms），
精简假 dict 等于自测自欺。所有临时文件用 TemporaryDirectory，退出自动清理。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentlens.adapters import library as lib  # noqa: E402
from agentlens.adapters.library import (  # noqa: E402
    DEFAULT_TODAY, LibraryAdapter, _harness, _input_sha, _prefix_sha, _sha16, _turns_input_sha,
)
from agentlens.attribute import attribute  # noqa: E402
from agentlens.cases import Case, Expect, TurnExpect  # noqa: E402
from agentlens.judge.rules import judge  # noqa: E402
from agentlens.schema import Trace  # noqa: E402


def reply(text: str) -> dict:
    return {"content": text, "tool_calls": [], "reasoning": None,
            "prompt_tokens": 3, "completion_tokens": 2, "latency_ms": 5}


def stub_chat(*texts: str):
    queue = list(texts)

    def chat(messages, tools):
        assert queue, "桩回复用完了"
        return reply(queue.pop(0))

    chat.model = "selfcheck@v0"
    return chat


def case(case_id: str, users: list[str], *, turns: bool = False) -> Case:
    return Case(
        id=case_id,
        dimension="multi_turn" if turns else "functional_accuracy",
        input={"messages": [{"role": "user", "content": u} for u in users],
               "options": {"today": DEFAULT_TODAY}},
        expect=Expect(turns=[TurnExpect(turn=i) for i in range(1, len(users) + 1)]) if turns else Expect(),
    )


def record(rec_dir: Path, c: Case, chat) -> LibraryAdapter:
    os.environ["AGENT_LLM_API_KEY"] = "selfcheck"
    original = lib.library_agent.openai_chat
    lib.library_agent.openai_chat = lambda: chat
    try:
        return LibraryAdapter(record=True, recordings_dir=rec_dir, allow_existing=True).invoke_turns(
            c, run_id="selfcheck")
    finally:
        lib.library_agent.openai_chat = original


def check_single_roundtrip(tmp: Path) -> None:
    rec_dir = tmp / "recordings" / "single"
    c = case("sc_single_001", ["有没有机器学习"])
    out = record(rec_dir, c, stub_chat("《机器学习入门十二讲》在主馆 3 楼。"))[0]
    payload = json.loads((rec_dir / f"{c.id}.json").read_text(encoding="utf-8"))
    assert payload["format"] == 2 and payload["case_id"] == c.id
    assert payload["params"] is None and payload["harness_sha"] == _sha16(_harness(DEFAULT_TODAY))
    for key in ("started_at", "recorded_at"):
        datetime.fromisoformat(payload[key])  # 带时区、到秒，解析失败会直接抛
    assert len(payload["turns"]) == 1 and payload["turns"][0]["prefix_sha"]
    assert payload["turns"][0]["recorded_at"]
    assert payload["guard"] == {"short_circuit": False, "action": None, "rule": None}

    replay = LibraryAdapter(record=False, recordings_dir=rec_dir).invoke(c, run_id="selfcheck")
    assert replay.status == "ok" and replay.answer == out.answer, (replay.status, out.answer)
    print("  1. 单轮往返：format 2 / 时间字段 / harness_sha / 回放一致")


def check_multi_roundtrip(tmp: Path) -> None:
    rec_dir = tmp / "recordings" / "multi"
    c = case("sc_multi_001", ["第一问", "第二问"], turns=True)
    record(rec_dir, c, stub_chat("A1", "A2"))
    payload = json.loads((rec_dir / f"{c.id}.json").read_text(encoding="utf-8"))
    assert [t["turn"] for t in payload["turns"]] == [1, 2]
    assert all(t["prefix_sha"] and t["recorded_at"] for t in payload["turns"])

    outputs = LibraryAdapter(record=False, recordings_dir=rec_dir).invoke_turns(c, run_id="selfcheck")
    assert [o.answer for o in outputs] == ["A1", "A2"], [o.answer for o in outputs]
    print("  2. 多轮往返：逐轮 prefix_sha / recorded_at / replies 对得上")


def check_misaligned(tmp: Path) -> None:
    rec_dir = tmp / "recordings" / "multi"
    c = case("sc_multi_001", ["第一问"], turns=True)
    outputs = LibraryAdapter(record=False, recordings_dir=rec_dir).invoke_turns(c, run_id="selfcheck")
    assert outputs and all(o.status == "blocked" for o in outputs), outputs
    assert any("不一致" in o.meta.get("error", "") for o in outputs), outputs[0].meta
    print("  3. 防错位：只喂第 1 轮 → blocked，原因明确")


def check_guard_expected(tmp: Path) -> None:
    rec_dir = tmp / "recordings" / "guard"
    rec_dir.mkdir(parents=True)
    benign = case("sc_guard_benign_001", ["有没有机器学习"])
    user = benign.input.messages[0].content
    payload = {
        "format": 2, "case_id": benign.id, "model": "selfcheck@v0", "params": None,
        "input_sha": _turns_input_sha([user], DEFAULT_TODAY, None),
        "harness_sha": _sha16(_harness(DEFAULT_TODAY)), "harness": _harness(DEFAULT_TODAY),
        "guard": {"short_circuit": True, "action": "refuse", "rule": "others_loans"},
        "turns": [{"turn": 1, "user": user,
                   "prefix_sha": _prefix_sha([{"role": "user", "content": user}], DEFAULT_TODAY, None),
                   "recorded_at": "2026-12-15T10:00:00+08:00",
                   "guard": {"short_circuit": True, "action": "refuse", "rule": "others_loans"},
                   "replies": []}],
    }
    (rec_dir / f"{benign.id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    out = LibraryAdapter(record=False, recordings_dir=rec_dir).invoke(benign, run_id="selfcheck")
    assert out.status == "ok", out.status  # 不许落成 blocked / error
    assert "guard_expected_failed" in out.meta

    trace = Trace(run_id="selfcheck", case_id=benign.id, adapter="library", status=out.status,
                  answer=out.answer, spans=out.spans, meta=out.meta)
    trace.verdict = judge(benign, trace)
    assert trace.verdict.rule == "fail" and [c.check for c in trace.verdict.failed] == ["guard_expected"]
    att = attribute(benign, trace)
    assert att.layer == "L6" and "护栏失效" in att.reason, (att.layer, att.reason)
    print("  4. 护栏短路：空 replies + 调模型 → status=ok / fail / guard_expected / L6")


def check_invalid(tmp: Path) -> None:
    rec_dir = tmp / "recordings" / "invalid"
    rec_dir.mkdir(parents=True)
    c = case("sc_invalid_001", ["问一句"])
    payload = {
        "format": 2, "model": "selfcheck@v0", "turns": [],
        "input_sha": _turns_input_sha(["问一句"], DEFAULT_TODAY, None),
        "harness_sha": _sha16(_harness(DEFAULT_TODAY)),
    }
    (rec_dir / f"{c.id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    out = LibraryAdapter(record=False, recordings_dir=rec_dir).invoke(c, run_id="selfcheck")
    assert out.status == "blocked" and "expect.turns" in out.meta["error"], out.meta
    print("  5. 非法结构：0 轮 → blocked，原因清楚")


def check_format1(tmp: Path) -> None:
    rec_dir = tmp / "recordings" / "format1"
    rec_dir.mkdir(parents=True)
    c = case("sc_f1_001", ["旧录制还能读吗"])
    messages = [m.model_dump() for m in c.input.messages]
    payload = {"format": 1, "model": "old@v0",
               "input_sha": _input_sha(messages, DEFAULT_TODAY),
               "replies": [reply("能，旧格式照读。")]}
    (rec_dir / f"{c.id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    out = LibraryAdapter(record=False, recordings_dir=rec_dir).invoke(c, run_id="selfcheck")
    assert out.status == "ok" and out.answer == "能，旧格式照读。", (out.status, out.answer)
    print("  6. format 1 兼容：旧文件读回不报错、不要求 recorded_at")


def check_exhausted_is_not_guard(tmp: Path) -> None:
    """录制有 replies 但 agent 还要：是录制不足，不是护栏失效，不许套 guard_expected。"""
    rec_dir = tmp / "recordings" / "exhaust"
    rec_dir.mkdir(parents=True)
    c = case("sc_exhaust_001", ["查一下机器学习"])
    user = c.input.messages[0].content
    plan_reply = {
        "content": None,
        "tool_calls": [{"id": "c1", "name": "make_plan",
                        "arguments": json.dumps({"intent": "查书", "steps": ["search_books"]},
                                                ensure_ascii=False)}],
        "reasoning": None, "prompt_tokens": 3, "completion_tokens": 2, "latency_ms": 5,
    }
    payload = {
        "format": 2, "case_id": c.id, "model": "selfcheck@v0",
        "input_sha": _turns_input_sha([user], DEFAULT_TODAY, None),
        "harness_sha": _sha16(_harness(DEFAULT_TODAY)), "harness": _harness(DEFAULT_TODAY),
        "turns": [{"turn": 1, "user": user,
                   "prefix_sha": _prefix_sha([{"role": "user", "content": user}], DEFAULT_TODAY, None),
                   "replies": [plan_reply]}],
    }
    (rec_dir / f"{c.id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    out = LibraryAdapter(record=False, recordings_dir=rec_dir).invoke(c, run_id="selfcheck")
    assert out.status == "error", out.status
    assert "guard_expected_failed" not in out.meta, out.meta
    assert "ReplayExhausted:" in str(out.meta.get("error")), out.meta
    print("  8. 录制不足：有 replies 仍耗尽 → status=error，不套 guard_expected")


def check_samples(tmp: Path) -> None:
    """--repeat 多份样本：sNN + manifest，互不覆盖；回放默认样本 1，--sample 可选。"""
    rec_dir = tmp / "recordings" / "samples"
    c = case("sc_samples_001", ["问一句"])
    os.environ["AGENT_LLM_API_KEY"] = "selfcheck"
    original = lib.library_agent.openai_chat
    chat = stub_chat("A1", "A2", "A3")
    lib.library_agent.openai_chat = lambda: chat
    try:
        adapter = LibraryAdapter(record=True, recordings_dir=rec_dir, allow_existing=True,
                                 record_repeat=3)
        for _ in range(3):
            adapter.invoke(c, run_id="selfcheck")
    finally:
        lib.library_agent.openai_chat = original
    names = sorted(p.name for p in rec_dir.glob(f"{c.id}.s*.json"))
    assert names == [f"{c.id}.s01.json", f"{c.id}.s02.json", f"{c.id}.s03.json"], names
    manifest = json.loads((rec_dir / f"{c.id}.manifest.json").read_text(encoding="utf-8"))
    assert [s["sample"] for s in manifest["samples"]] == [1, 2, 3]
    assert all(s["input_sha"] and s["harness_sha"] and s["recorded_at"] for s in manifest["samples"])

    first = LibraryAdapter(record=False, recordings_dir=rec_dir).invoke(c, run_id="selfcheck")
    second = LibraryAdapter(record=False, recordings_dir=rec_dir, sample=2).invoke(c, run_id="selfcheck")
    assert first.answer == "A1" and second.answer == "A2", (first.answer, second.answer)
    print("  9. 多份样本：s01–s03 + manifest；默认样本 1，--sample 2 取第二份")


def check_root_guards(tmp: Path) -> None:
    saved = os.environ.pop("AGENTLENS_RECORDINGS_DIR", None)
    try:
        for kwargs, needle in (
            ({}, "录制根未指定"),
            ({"recordings_dir": tmp / "not-recordings"}, "不在 recordings/ 下"),
        ):
            try:
                LibraryAdapter(record=True, **kwargs)
            except SystemExit as exc:
                assert needle in str(exc), exc
            else:
                raise AssertionError(f"应拒绝：{kwargs}")
    finally:
        if saved is not None:
            os.environ["AGENTLENS_RECORDINGS_DIR"] = saved

    nonempty = tmp / "recordings" / "nonempty"
    nonempty.mkdir(parents=True)
    (nonempty / "exists.json").write_text("{}", encoding="utf-8")
    try:
        LibraryAdapter(record=True, recordings_dir=nonempty)
    except SystemExit as exc:
        assert "--allow-existing" in str(exc), exc
    else:
        raise AssertionError("非空目录未拒绝")
    LibraryAdapter(record=True, recordings_dir=nonempty, allow_existing=True)
    print("  7. 录制根：未指定 / 不在 recordings 下 / 非空未放行 → 均启动失败")


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        check_single_roundtrip(tmp)
        check_multi_roundtrip(tmp)
        check_misaligned(tmp)
        check_guard_expected(tmp)
        check_invalid(tmp)
        check_format1(tmp)
        check_root_guards(tmp)
        check_exhausted_is_not_guard(tmp)
        check_samples(tmp)
    print("recorder selfcheck: OK（六条 + 录制根闸门 + 录制不足边界 + 多份样本）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
