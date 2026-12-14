"""馆藏助手（`examples/library_agent/`）—— 接入示例：一个不认识 AgentLens 的 agent 怎么变成被测对象。

接入只做三件事，都在这个文件里：

1. **调起来**：进程内 import 示例 agent，调用它的 `run()`；用例的 messages / today 原样传入。
2. **管住大模型**：agent 的大模型是一个可替换的 `chat` 函数。录制时包一层把每次回复记下，
   回放时按录制顺序吐回去；工具照常在 agent 里执行。录制存 `recordings/library/<case_id>.json`，
   随仓库提交，复跑不联网。`AGENTLENS_RECORD=1` 时调用真实模型重录（key 读 `.env.agent`）。
3. **翻成 span**：agent 只给事件日志（guard / llm / plan / tool / answer），这里映射成
   guardrail / plan / tool_call / retrieve / observation / generate。时间轴用录制里的模型耗时累加，
   回放结果与录制时一致。

agent 吐不出规划、工具参数这类中间步骤时，对应的断言和归因层就无从谈起——这是 adapter 能做到的上限。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any

from ..cases import Case
from ..schema import (
    GenerateSpan,
    GuardrailSpan,
    MemorySpan,
    ObservationSpan,
    PlanSpan,
    RetrieveSpan,
    Span,
    TokenUsage,
    ToolCallSpan,
)
from .base import AgentOutput, BaseAdapter

ROOT = Path(__file__).resolve().parents[2]
RECORDINGS = ROOT / "recordings" / "library"
ENV_FILE = ROOT / ".env.agent"
DEFAULT_TODAY = "2026-09-21"
REPLAY_FORMAT = 1        # 旧单轮格式：一个回复队列
REPLAY_FORMAT_TURNS = 2  # 多轮格式 v2：每轮一个回复队列，附 input_sha / harness_sha

sys.path.insert(0, str(ROOT / "examples"))
from library_agent import agent as library_agent  # noqa: E402

# 被测对象的拒答原文与已知同义句；换被测对象时各自声明，judge 不硬编码任何一句。
# 随 trace.meta 落盘，事后能核对"当时是按哪几句判的"。
REFUSAL_MARKERS = (library_agent.REFUSAL, "抱歉，借阅记录属于个人隐私")


class ReplayExhausted(RuntimeError):
    """回放的回复用完了：agent 的调用序列与录制时不一致，需要重录。"""


class LibraryAdapter(BaseAdapter):
    name = "library"
    model = "unknown"

    def __init__(self, record: bool | None = None) -> None:
        self.record = os.environ.get("AGENTLENS_RECORD") == "1" if record is None else record

    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:
        """单轮路径：调用一次 library_agent.run；format 1 的既有行为逐字不变。"""
        messages = [m.model_dump() for m in case.input.messages]
        today = case.input.options.get("today", DEFAULT_TODAY)
        sha = _input_sha(messages, today)
        rec_file = RECORDINGS / f"{case.id}.json"

        if self.record:
            _load_env_file()
            if "AGENT_LLM_API_KEY" not in os.environ:
                return _blocked(f"录制需要 AGENT_LLM_API_KEY / AGENT_LLM_MODEL（写在 {ENV_FILE.name}）")
            inner = library_agent.openai_chat()
            replies: list[dict[str, Any]] = []

            def chat(msgs, tools):
                reply = inner(msgs, tools)
                replies.append(reply)
                return reply

            model = inner.model  # type: ignore[attr-defined]
        else:
            if not rec_file.exists():
                return _blocked(f"没有录制：{rec_file.relative_to(ROOT)}（AGENTLENS_RECORD=1 录一次）")
            recording = json.loads(rec_file.read_text(encoding="utf-8"))
            fmt = recording.get("format")
            model = recording.get("model", "unknown")
            if fmt == REPLAY_FORMAT:
                if recording.get("input_sha") != sha:
                    return _blocked("用例输入与录制时不一致，需要重录")
                queue = list(recording["replies"])
                exhausted = f"录制只有 {len(recording['replies'])} 次回复，agent 还在请求"
            elif fmt == REPLAY_FORMAT_TURNS:
                users = [m["content"] for m in messages if m["role"] == "user"]
                turns = recording.get("turns") or []
                if len(turns) != 1 or len(users) != 1:
                    return _blocked("format 2 录制按轮请求模型，用例需要声明 expect.turns 才能回放")
                if recording.get("input_sha") != _turns_input_sha(
                    users, today, case.input.options.get("fixtures")
                ):
                    return _blocked("用例输入与录制时不一致，需要重录")
                changed = _harness_changed(recording, today)
                if changed:
                    return _blocked(changed)
                queue = list(turns[0]["replies"])
                exhausted = f"录制第 1 轮只有 {len(queue)} 次回复，agent 还在请求"
            else:
                return _blocked(f"未知录制格式 {fmt!r}，不尝试解析，需要重录")

            def chat(msgs, tools):
                if not queue:
                    raise ReplayExhausted(exhausted)
                return queue.pop(0)

        result = library_agent.run(messages, chat=chat, today=date.fromisoformat(today))
        if self.record:
            RECORDINGS.mkdir(parents=True, exist_ok=True)
            rec_file.write_text(json.dumps(
                {"format": REPLAY_FORMAT, "model": model, "input_sha": sha, "replies": replies},
                ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

        self.model = model
        spans, elapsed = to_spans(result.events)
        meta: dict[str, Any] = {
            "model": model,
            "today": today,
            "answer_refusal_markers": list(REFUSAL_MARKERS),
        }
        if result.error:
            meta["error"] = result.error
        return AgentOutput(
            status=result.status, answer=result.answer, spans=spans,
            tokens=TokenUsage(prompt=result.prompt_tokens, completion=result.completion_tokens),
            latency_ms=elapsed, meta=meta,
        )

    def invoke_turns(self, case: Case, *, run_id: str) -> list[AgentOutput]:
        """多轮用例逐轮调用一次 library_agent.run；单轮用例仍走 invoke()。"""
        if case.expect.turns:
            return self._invoke_multiturn(case, run_id=run_id)
        return [self.invoke(case, run_id=run_id)]

    def _invoke_multiturn(self, case: Case, *, run_id: str) -> list[AgentOutput]:
        messages = [m.model_dump() for m in case.input.messages]
        users = [m for m in messages if m["role"] == "user"]
        today = case.input.options.get("today", DEFAULT_TODAY)
        fixtures = case.input.options.get("fixtures")
        rec_file = RECORDINGS / f"{case.id}.json"

        def blocked_turns(reason: str) -> list[AgentOutput]:
            """整案无法回放时，按声明的轮次逐轮返回 blocked：每一轮都单独记「没测」。"""
            return [_blocked(reason) for _ in users or [None]]

        if self.record:
            _load_env_file()
            if "AGENT_LLM_API_KEY" not in os.environ:
                return blocked_turns(f"录制需要 AGENT_LLM_API_KEY / AGENT_LLM_MODEL（写在 {ENV_FILE.name}）")
            inner = library_agent.openai_chat()
            model = inner.model  # type: ignore[attr-defined]
            history: list[dict[str, Any]] = []
            recorded: list[dict[str, Any]] = []
            outputs: list[AgentOutput] = []
            for turn, user in enumerate(users, start=1):
                replies: list[dict[str, Any]] = []

                def chat(msgs, tools):
                    reply = inner(msgs, tools)
                    replies.append(reply)
                    return reply

                # 护栏在调用模型前短路：这一类轮次 replies 会是空数组，是合法证据
                result = library_agent.run([*history, user], chat=chat, today=date.fromisoformat(today))
                prefix_sha = _prefix_sha([*history, user], today, fixtures)
                recorded.append({"turn": turn, "user": user["content"],
                                 "prefix_sha": prefix_sha, "replies": replies})
                outputs.append(_turn_output(result, model, today, turn, history, prefix_sha))
                history = [*history, user, {"role": "assistant", "content": result.answer}]

            harness = _harness(today)
            sha = _turns_input_sha([u["content"] for u in users], today, fixtures)
            RECORDINGS.mkdir(parents=True, exist_ok=True)
            rec_file.write_text(json.dumps({
                "format": REPLAY_FORMAT_TURNS,
                "model": model,
                "input_sha": sha,
                "harness_sha": _sha16(harness),
                "harness": harness,
                "turns": recorded,
            }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            self.model = model
            return outputs

        if not rec_file.exists():
            return blocked_turns(f"没有录制：{rec_file.relative_to(ROOT)}（AGENTLENS_RECORD=1 录一次）")
        recording = json.loads(rec_file.read_text(encoding="utf-8"))
        fmt = recording.get("format")
        model = recording.get("model", "unknown")
        self.model = model

        if fmt == REPLAY_FORMAT:
            # 旧格式只有一条回复队列：按单轮处理（等价于只有 turn 1）
            if recording.get("input_sha") != _input_sha(messages, today):
                return blocked_turns("用例输入与录制时不一致，需要重录")
            queue = list(recording["replies"])
            exhausted = f"录制只有 {len(recording['replies'])} 次回复，agent 还在请求"

            def chat(msgs, tools):
                if not queue:
                    raise ReplayExhausted(exhausted)
                return queue.pop(0)

            result = library_agent.run(messages, chat=chat, today=date.fromisoformat(today))
            return [_turn_output(result, model, today, 1, [])]

        if fmt != REPLAY_FORMAT_TURNS:
            return blocked_turns(f"未知录制格式 {fmt!r}，不尝试解析，需要重录")

        recorded_turns = recording.get("turns") or []
        users_text = [u["content"] for u in users]
        if recording.get("input_sha") != _turns_input_sha(users_text, today, fixtures):
            return blocked_turns("用例输入与录制时不一致，需要重录")
        if len(recorded_turns) != len(users):
            return blocked_turns("录制轮次与用例不一致，需要重录")
        changed = _harness_changed(recording, today)
        if changed:
            return blocked_turns(changed)

        history: list[dict[str, Any]] = []
        outputs: list[AgentOutput] = []
        for index, user in enumerate(users):
            turn = index + 1
            # 这一轮真正要传进去的 messages：前 N-1 轮 user + assistant 回填 + 第 N 轮 user，不多不少
            actual_messages = [*history, user]
            actual_prefix = _prefix_sha(actual_messages, today, fixtures)
            expected_prefix = recorded_turns[index].get("prefix_sha")
            if not expected_prefix:
                reason = f"录制的第 {turn} 轮缺少 prefix_sha，无法核对入参"
                return outputs + [_blocked_turn(reason, actual_prefix, turn)] + [
                    _blocked(f"第 {turn} 轮缺少 prefix_sha，后续轮次未执行") for _ in users[turn:]
                ]
            if actual_prefix != expected_prefix:
                reason = f"第 {turn} 轮入参与录制不符：录制 prefix_sha={expected_prefix}，实际={actual_prefix}"
                return outputs + [_blocked_turn(reason, actual_prefix, turn)] + [
                    _blocked(f"第 {turn} 轮入参与录制不符，后续轮次未执行") for _ in users[turn:]
                ]
            queue = list(recorded_turns[index]["replies"])
            exhausted = f"录制第 {turn} 轮只有 {len(queue)} 次回复，agent 还在请求"

            def chat(msgs, tools):
                if not queue:
                    raise ReplayExhausted(exhausted)
                return queue.pop(0)

            result = library_agent.run(actual_messages, chat=chat, today=date.fromisoformat(today))
            outputs.append(_turn_output(result, model, today, turn, history, actual_prefix))
            history = [*history, user, {"role": "assistant", "content": result.answer}]
        return outputs


def to_spans(events: list[dict[str, Any]]) -> tuple[list[Span], float]:
    """事件日志 → span。返回 (spans, 总耗时)；耗时是逻辑时钟，只累加录制里的模型耗时。"""
    spans: list[Span] = []
    clock = 0.0
    pending_ms = 0.0   # 一次模型调用的耗时：记到它产出的第一个 span 上
    plan_id: str | None = None

    def add(cls, *, latency_ms: float = 0.0, parent: str | None = None, **fields: Any) -> Span:
        nonlocal clock
        step = len(spans) + 1
        span = cls(span_id=f"s{step}", step=step, parent=parent, t_start_ms=round(clock, 1),
                   latency_ms=int(round(latency_ms)), **fields)
        clock += latency_ms
        spans.append(span)
        return span

    for ev in events:
        kind = ev["type"]
        if kind == "memory":
            # 适配器自己观测到的上下文注入：不是 agent 事件日志里的东西，但也不是伪造
            add(MemorySpan, op=ev["op"], origin=ev["origin"], key=ev["key"],
                value_digest=ev.get("value_digest"), value_ref=ev.get("value_ref"),
                origin_turn=ev.get("origin_turn"), hit=ev.get("hit"), reason=ev.get("reason"))
        elif kind == "guard":
            add(GuardrailSpan, triggered=True, rule=ev["rule"], action=ev["action"])
        elif kind == "llm":
            pending_ms = ev["latency_ms"]
        elif kind == "plan":
            span = add(PlanSpan, latency_ms=pending_ms, intent=ev["intent"], steps=ev["steps"])
            pending_ms = 0.0
            plan_id = plan_id or span.span_id
        elif kind == "tool":
            clock += pending_ms
            pending_ms = 0.0
            call = add(ToolCallSpan, parent=plan_id, name=ev["name"], args=ev["args"],
                       schema_ok=not ev["arg_errors"], schema_errors=ev["arg_errors"])
            result = ev.get("result")
            if ev["name"] == "search_books" and ev["ok"]:
                add(RetrieveSpan, parent=call.span_id, query=ev["args"]["keyword"],
                    chunk_ids=[b["book_id"] for b in result])
            add(ObservationSpan, parent=call.span_id, ok=ev["ok"], error=ev.get("error"),
                row_count=len(result) if isinstance(result, list) else None, raw=result)
        elif kind == "answer":
            add(GenerateSpan, latency_ms=ev["latency_ms"], answer_ref="answer")
    return spans, round(clock, 1)


def _turn_output(
    result: Any, model: str, today: str, turn: int, history: list[dict[str, Any]],
    prefix_sha: str | None = None,
) -> AgentOutput:
    """一轮的 AgentOutput：在 agent 事件前补一条 context 记忆读取（conv.history）。"""
    events = [
        {
            "type": "memory",
            "op": "read",
            "origin": "context",
            "key": "conv.history",
            "value_digest": _history_digest(history),
            "origin_turn": turn,
        },
        *result.events,
    ]
    spans, elapsed = to_spans(events)
    meta: dict[str, Any] = {
        "model": model,
        "today": today,
        "memory_capability": "context",
        "answer_refusal_markers": list(REFUSAL_MARKERS),
    }
    if prefix_sha is not None:
        meta["input_prefix_sha"] = prefix_sha
        meta["context_turns"] = turn
    if result.error:
        meta["error"] = result.error
    return AgentOutput(
        status=result.status, answer=result.answer, spans=spans,
        tokens=TokenUsage(prompt=result.prompt_tokens, completion=result.completion_tokens),
        latency_ms=elapsed, meta=meta,
    )


def _history_digest(history: list[dict[str, Any]]) -> str:
    """中性摘要：只写"上下文包含前 k 轮"与内容 sha1 前 12 位，绝不写用户原文。"""
    turns = sum(1 for message in history if message.get("role") == "user")
    blob = json.dumps(history, ensure_ascii=False, sort_keys=True)
    return f"prev_turns={turns};sha1={hashlib.sha1(blob.encode('utf-8')).hexdigest()[:12]}"


def _harness(today: str) -> dict[str, Any]:
    """被测对象侧的 harness 快照：system prompt + 工具定义。改护栏正则不进这里。"""
    return {
        "system_prompt": library_agent._system_prompt(date.fromisoformat(today)),
        "tools": [library_agent.PLAN_TOOL, *library_agent._tool_defs()],
    }


def _sha16(payload: Any) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _harness_changed(recording: dict[str, Any], today: str) -> str | None:
    expected = recording.get("harness_sha")
    if not expected:
        return "录制缺少 harness_sha，无法确认 prompt / 工具定义版本，必须重录"
    if _sha16(_harness(today)) != expected:
        return "prompt 或工具定义已变更，必须重录"
    return None


def _turns_input_sha(turns: list[str], today: str, fixtures: Any) -> str:
    """格式 v2 的 input_sha：覆盖全部用户轮次 + today + 规范化 fixtures（见录制格式文档 §3）。"""
    payload = {
        "format": REPLAY_FORMAT_TURNS,
        "today": today,
        "turns": turns,
        "fixtures": _normalize_fixtures(fixtures),
    }
    return _sha16(payload)


def _prefix_sha(messages: list[dict[str, Any]], today: str, fixtures: Any) -> str:
    """第 N 轮入参指纹：只覆盖前 N 轮 user 文本（含本轮）+ today + fixtures。

    整会话的 input_sha 回答"这份录制是不是这条用例的"；prefix_sha 回答
    "第 N 轮拿到的入参是不是恰好那 N 轮"，防止把整段会话一次性塞进某一轮。
    """
    turns = [m["content"] for m in messages if m.get("role") == "user"]
    return _sha16({"turns": turns, "today": today, "fixtures": _normalize_fixtures(fixtures)})


def _normalize_fixtures(fixtures: Any) -> Any:
    """fixtures 若是指向文件的路径字符串，绑成 {path, sha16}；否则原样参与 canonical JSON。"""
    if fixtures is None:
        return {}
    if not isinstance(fixtures, dict):
        return fixtures
    out: dict[str, Any] = {}
    for key in sorted(fixtures):
        value = fixtures[key]
        if isinstance(value, str):
            path = Path(value)
            resolved = path if path.is_absolute() else ROOT / path
            if resolved.is_file():
                try:
                    rel = resolved.resolve().relative_to(ROOT.resolve()).as_posix()
                except ValueError:
                    rel = str(resolved)
                out[key] = {"path": rel, "sha16": hashlib.sha256(resolved.read_bytes()).hexdigest()[:16]}
                continue
        out[key] = value
    return out


def _input_sha(messages: list[dict[str, Any]], today: str) -> str:
    canonical = json.dumps({"messages": messages, "today": today}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _load_env_file() -> None:
    """把 .env.agent 里的 AGENT_LLM_* 补进环境变量；已存在的环境变量优先。key 只待在文件里。"""
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key.startswith("AGENT_LLM_") and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


def _blocked(reason: str) -> AgentOutput:
    return AgentOutput(status="blocked", meta={
        "error": reason,
        "answer_refusal_markers": list(REFUSAL_MARKERS),
    })


def _blocked_turn(reason: str, prefix_sha: str, turn: int) -> AgentOutput:
    out = _blocked(reason)
    out.meta["input_prefix_sha"] = prefix_sha
    out.meta["context_turns"] = turn
    return out
