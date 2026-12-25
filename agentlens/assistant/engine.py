"""AI 助手 ReAct / Tool-Calling 编排引擎（SSE 事件生成器）。"""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from .config import AssistantConfig
from .llm_client import AssistantLLMError, AssistantTurn, call_assistant_llm
from .store import DEFAULT_SESSION_TITLE, AssistantStore
from .tools import (
    AssistantHost,
    execute_tool_call,
    get_tools_for_role,
    summarize_tool_result,
    tool_label,
)

MAX_TOOL_STEPS = 8
TURN_TIMEOUT_SECONDS = 180.0
MAX_HISTORY_MESSAGES = 12


def derive_session_title(first_user_message: str, *, max_len: int = 28) -> str:
    """从首条用户消息提炼会话标题（不额外调用 LLM）。"""
    text = re.sub(r"\s+", " ", str(first_user_message or "")).strip()
    if not text:
        return DEFAULT_SESSION_TITLE
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def build_system_prompt(
    *,
    user_role: str,
    runtime_mode: str,
    page_context: dict[str, Any] | None = None,
) -> str:
    lines = [
        "你是 AgentLens 智能体审计台的内置 AI 助手。",
        "你的职责是协助用户进行信息汇总、问题定位与受控变更提案。",
        "",
        "核心原则（必须严格遵守）：",
        "1. **严禁幻觉**：任何指标、通过率、失败数量、用例 ID、运行 ID、告警 ID 都必须来自本轮或历史工具查询的真实结果，未查询时先调用工具。",
        "2. **引用真实 ID**：回答中引用到的 `run_id`、`case_id`、`alert_id`、`suite_id` 必须准确原样写出，便于前端跳转。",
        "3. **隐私与安全**：绝不请求、猜测或泄露任何明文 API Key；若工具提示真实账号（`meta.account == \"real\"`）数据已被拦截或脱敏，如实向用户说明。",
        "4. **受控写入**：所有写入操作都不会直接落盘，只能调用 `propose_*` 工具生成确认卡片，由用户点击确认后执行；若工具返回参数或 Schema 校验错误，请根据错误信息自行修正后重试。",
        "5. **重点能力**：主动协助用户编写高质量、可通过 `Case.model_validate` 校验的 YAML 测试用例与子用例集（`propose_create_suite` / `propose_upsert_cases`），以及分析告警并调优/回滚护栏策略（`get_policy` / `propose_upsert_policy` / `propose_rollback_policy`）。",
        "6. **表达清晰**：默认使用简洁、有条理的中文 Markdown 输出，先给结论再给关键证据与可执行建议。",
        "",
        f"当前用户角色：`{user_role}`。",
        f"当前全局运行模式：`{runtime_mode}`（offline 表示评测运行默认走离线回放缓存，但本助手对话仍会调用已配置的模型接口）。",
    ]
    if isinstance(page_context, dict) and page_context.get("attach", True) is not False:
        ctx_items = []
        for k in ("route", "target", "run_id", "case_id", "suite_id", "alert_id", "filter"):
            val = page_context.get(k)
            if val is not None and str(val).strip():
                ctx_items.append(f"{k}={val}")
        if ctx_items:
            lines.append("")
            lines.append("用户当前附带的页面上下文：" + ", ".join(ctx_items))
    return "\n".join(lines)


def _build_history_messages(raw_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保留最近 `MAX_HISTORY_MESSAGES` 条消息；较早消息里的 tool_events 压缩为简短摘要。"""
    window = raw_messages[-MAX_HISTORY_MESSAGES:]
    out: list[dict[str, Any]] = []
    cutoff = max(0, len(window) - 4)
    for idx, msg in enumerate(window):
        role = str(msg.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        content = str(msg.get("content") or "")
        if role == "assistant":
            events = msg.get("tool_events") or []
            if events:
                if idx < cutoff:
                    names = ", ".join(str(e.get("name") or "") for e in events[:5] if isinstance(e, dict))
                    suffix = f"…等 {len(events)} 项" if len(events) > 5 else ""
                    content = f"{content}\n[历史工具摘要：{names}{suffix}]".strip()
                else:
                    parts = [
                        f"{e.get('name')}({e.get('summary') or ('成功' if e.get('ok') else '失败')})"
                        for e in events
                        if isinstance(e, dict)
                    ]
                    if parts:
                        content = f"{content}\n[本轮已调用工具：{'；'.join(parts)}]".strip()
        out.append({"role": role, "content": content})
    return out


def _sse(event: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"event": event, "data": data}


def run_assistant_turn(
    store: AssistantStore,
    host: AssistantHost,
    config: AssistantConfig,
    *,
    session_id: str,
    user: dict[str, Any],
    content: str,
    page_context: dict[str, Any] | None = None,
    llm_call: Callable[..., AssistantTurn] | None = None,
    cancel_event: threading.Event | None = None,
    max_tool_steps: int = MAX_TOOL_STEPS,
    timeout_s: float = TURN_TIMEOUT_SECONDS,
) -> Iterator[dict[str, Any]]:
    """执行一轮对话并产出 SSE 就绪的事件字典流。"""
    text_in = str(content or "").strip()
    if not text_in:
        yield _sse("error", {"message": "消息内容不能为空"})
        return

    user_id = user["id"]
    user_role = str(user.get("role") or "viewer")
    session = store.get_session(session_id, user_id)
    if session is None:
        yield _sse("error", {"message": "会话不存在或无权访问"})
        return

    # 持久化本轮用户输入
    history_before = store.list_messages(session_id, user_id)
    store.append_message(session_id, user_id, "user", text_in)

    if not config.configured:
        yield _sse("error", {"message": "助手模型尚未配置，请先在「设置」中配置助手模型或裁判模型"})
        return

    system_prompt = build_system_prompt(
        user_role=user_role,
        runtime_mode=host.runtime_mode,
        page_context=page_context,
    )
    llm_messages = _build_history_messages(history_before)
    llm_messages.append({"role": "user", "content": text_in})

    visible_tools = get_tools_for_role(user_role)
    tool_schemas = [spec.to_llm_schema() for spec in visible_tools]
    invoke = llm_call or call_assistant_llm

    deadline = time.monotonic() + float(timeout_s)
    tool_events: list[dict[str, Any]] = []
    action_ids: list[str] = []
    answer_chunks: list[str] = []
    step_num = 0

    yield _sse("status", {"text": "正在思考并分析请求…"})

    try:
        for _ in range(max_tool_steps + 1):
            if cancel_event is not None and cancel_event.is_set():
                yield _sse("error", {"message": "已停止生成"})
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                yield _sse("error", {"message": f"对话超时（已超过 {int(timeout_s)} 秒），请缩小问题范围后重试"})
                return

            delta_q: queue.Queue[str | None] = queue.Queue()
            result_box: dict[str, Any] = {}
            step_emitted = False

            def _on_delta(chunk: str) -> None:
                if chunk:
                    delta_q.put(chunk)

            def _worker() -> None:
                try:
                    result_box["turn"] = invoke(
                        config,
                        system=system_prompt,
                        messages=llm_messages,
                        tools=tool_schemas,
                        stream=True,
                        on_delta=_on_delta,
                        timeout_s=max(5.0, min(remaining, 120.0)),
                        deploy_mode=host.deploy_mode,
                    )
                except Exception as exc:
                    result_box["error"] = exc
                finally:
                    delta_q.put(None)

            worker = threading.Thread(target=_worker, daemon=True)
            worker.start()

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    yield _sse("error", {"message": "已停止生成"})
                    return
                try:
                    item = delta_q.get(timeout=0.05)
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        yield _sse("error", {"message": f"对话超时（已超过 {int(timeout_s)} 秒）"})
                        return
                    continue
                if item is None:
                    break
                step_emitted = True
                answer_chunks.append(item)
                yield _sse("delta", {"text": item})

            worker.join(timeout=1.0)
            if "error" in result_box:
                err = result_box["error"]
                msg = str(err) if isinstance(err, AssistantLLMError) else f"调用模型失败：{err}"
                yield _sse("error", {"message": msg})
                return

            turn: AssistantTurn = result_box["turn"]
            if turn.text and not step_emitted:
                answer_chunks.append(turn.text)
                yield _sse("delta", {"text": turn.text})

            if not turn.tool_calls:
                break

            if step_num >= max_tool_steps:
                yield _sse("error", {"message": f"工具调用步数已达上限（{max_tool_steps} 步），请缩小问题范围"})
                return

            llm_messages.append({
                "role": "assistant",
                "content": turn.text,
                "tool_calls": [tc.to_dict() for tc in turn.tool_calls],
            })

            for tc in turn.tool_calls:
                if cancel_event is not None and cancel_event.is_set():
                    yield _sse("error", {"message": "已停止生成"})
                    return
                step_num += 1
                label = tool_label(tc.name)
                yield _sse("tool_call", {"step": step_num, "name": tc.name, "label": label})
                yield _sse("status", {"text": f"正在{label}…"})

                ok, result_dict, proposed_action = execute_tool_call(
                    tc.name,
                    tc.arguments,
                    host=host,
                    store=store,
                    session_id=session_id,
                    user=user,
                )
                summary = summarize_tool_result(tc.name, result_dict, ok=ok)
                evt_record = {
                    "step": step_num,
                    "name": tc.name,
                    "label": label,
                    "ok": ok,
                    "summary": summary,
                }
                tool_events.append(evt_record)
                yield _sse("tool_result", evt_record)

                if proposed_action is not None:
                    action_ids.append(proposed_action["id"])
                    yield _sse("action_proposal", proposed_action)

                llm_messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": tc.name,
                    "content": json.dumps(result_dict, ensure_ascii=False, default=str),
                })

            yield _sse("status", {"text": "正在整理分析结果…"})
    except Exception as exc:
        yield _sse("error", {"message": f"助手执行异常：{exc}"})
        return

    final_text = "".join(answer_chunks).strip()
    if not final_text and action_ids:
        final_text = "已为你生成待确认操作卡片，请核对预览内容后点击「确认执行」或「取消」。"
    assistant_msg = store.append_message(
        session_id,
        user_id,
        "assistant",
        final_text,
        tool_events=tool_events,
        action_ids=action_ids,
    )

    title = session["title"]
    if not history_before and (not title or title == DEFAULT_SESSION_TITLE):
        new_title = derive_session_title(text_in)
        updated = store.update_session_title(session_id, user_id, new_title)
        if updated is not None:
            title = updated["title"]

    yield _sse("done", {
        "message_id": assistant_msg["id"],
        "title": title,
        "action_ids": action_ids,
    })
