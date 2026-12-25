"""纯标准库多协议 Tool-Calling LLM 客户端（completion / response / anthropic）。

支持：
- OpenAI `/chat/completions`（`completion`）
- OpenAI `/responses`（`response`）
- Anthropic `/messages`（`anthropic`）
- SSE 流式文本增量解析，上游不支持流式 tool call 或返回 JSON 时优雅回退非流式
- 出站 URL SSRF 防护（复用 `agentlens.cloud.validate_outbound_url`）
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..cloud import SSRFError, allow_private_urls, validate_outbound_url
from .config import AssistantConfig

DEFAULT_TIMEOUT_S = 120.0
DEFAULT_MAX_TOKENS = 4096
_STREAM_FALLBACK_STATUSES = frozenset({400, 404, 415, 422, 501})


class AssistantLLMError(RuntimeError):
    """LLM 请求失败（错误消息已脱敏，绝不含 API Key）。"""

    def __init__(self, message: str, *, status_code: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


@dataclass
class ToolCall:
    """规范化的工具调用结构。"""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass
class AssistantTurn:
    """屏蔽三协议差异的单轮模型响应。"""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str = ""


def _sanitize_error(text: str, api_key: str) -> str:
    msg = str(text or "")
    if api_key:
        msg = msg.replace(api_key, "***")
    if len(msg) > 500:
        msg = msg[:500] + "…"
    return msg


def _safe_parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"_raw_arguments": raw}
        if isinstance(parsed, dict):
            return parsed
        return {"_raw_arguments": parsed}
    return {"_raw_arguments": raw}


def _endpoint_and_headers(
    config: AssistantConfig,
    *,
    stream: bool,
) -> tuple[str, dict[str, str]]:
    base = config.base_url.rstrip("/")
    proto = config.protocol or "completion"
    if proto == "anthropic":
        endpoint = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": config.api_key,
            "anthropic-version": "2023-06-01",
            "Accept": "text/event-stream" if stream else "application/json",
        }
        return endpoint, headers
    if proto == "response":
        endpoint = f"{base}/responses"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
            "Accept": "text/event-stream" if stream else "application/json",
        }
        return endpoint, headers
    endpoint = f"{base}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {config.api_key}",
        "Accept": "text/event-stream" if stream else "application/json",
    }
    return endpoint, headers


def _build_completion_body(
    config: AssistantConfig,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    stream: bool,
    max_tokens: int,
) -> dict[str, Any]:
    out_msgs: list[dict[str, Any]] = []
    if system.strip():
        out_msgs.append({"role": "system", "content": system})
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            out_msgs.append({"role": "user", "content": str(msg.get("content") or "")})
        elif role == "assistant":
            tcs = msg.get("tool_calls") or []
            item: dict[str, Any] = {
                "role": "assistant",
                "content": msg.get("content") if msg.get("content") else (None if tcs else ""),
            }
            if tcs:
                item["tool_calls"] = [
                    {
                        "id": str(tc.get("id") or f"call_{idx}"),
                        "type": "function",
                        "function": {
                            "name": str(tc["name"]),
                            "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                        },
                    }
                    for idx, tc in enumerate(tcs)
                ]
            out_msgs.append(item)
        elif role == "tool":
            out_msgs.append({
                "role": "tool",
                "tool_call_id": str(msg.get("tool_call_id") or ""),
                "content": str(msg.get("content") or "{}"),
            })
    body: dict[str, Any] = {
        "model": config.model,
        "messages": out_msgs,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                },
            }
            for t in tools
        ]
    return body


def _build_response_body(
    config: AssistantConfig,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    stream: bool,
    max_tokens: int,
) -> dict[str, Any]:
    inp: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            inp.append({"role": "user", "content": str(msg.get("content") or "")})
        elif role == "assistant":
            text = str(msg.get("content") or "")
            if text:
                inp.append({"role": "assistant", "content": text})
            for idx, tc in enumerate(msg.get("tool_calls") or []):
                inp.append({
                    "type": "function_call",
                    "call_id": str(tc.get("id") or f"call_{idx}"),
                    "name": str(tc["name"]),
                    "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                })
        elif role == "tool":
            inp.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id") or ""),
                "output": str(msg.get("content") or "{}"),
            })
    body: dict[str, Any] = {
        "model": config.model,
        "input": inp,
        "max_output_tokens": max_tokens,
        "stream": stream,
    }
    if system.strip():
        body["instructions"] = system
    if tools:
        body["tools"] = [
            {
                "type": "function",
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            }
            for t in tools
        ]
    return body


def _build_anthropic_body(
    config: AssistantConfig,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    stream: bool,
    max_tokens: int,
) -> dict[str, Any]:
    out_msgs: list[dict[str, Any]] = []

    def _append_user_block(block: dict[str, Any]) -> None:
        if out_msgs and out_msgs[-1]["role"] == "user" and isinstance(out_msgs[-1]["content"], list):
            out_msgs[-1]["content"].append(block)
        elif out_msgs and out_msgs[-1]["role"] == "user" and isinstance(out_msgs[-1]["content"], str):
            prev_text = out_msgs[-1]["content"]
            blocks: list[dict[str, Any]] = []
            if prev_text:
                blocks.append({"type": "text", "text": prev_text})
            blocks.append(block)
            out_msgs[-1]["content"] = blocks
        else:
            out_msgs.append({"role": "user", "content": [block]})

    for msg in messages:
        role = msg.get("role")
        if role == "user":
            text = str(msg.get("content") or "")
            if out_msgs and out_msgs[-1]["role"] == "user":
                _append_user_block({"type": "text", "text": text})
            else:
                out_msgs.append({"role": "user", "content": text})
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = str(msg.get("content") or "")
            if text:
                blocks.append({"type": "text", "text": text})
            for idx, tc in enumerate(msg.get("tool_calls") or []):
                blocks.append({
                    "type": "tool_use",
                    "id": str(tc.get("id") or f"toolu_{idx}"),
                    "name": str(tc["name"]),
                    "input": tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {},
                })
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            out_msgs.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            _append_user_block({
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "content": str(msg.get("content") or "{}"),
            })

    body: dict[str, Any] = {
        "model": config.model,
        "max_tokens": max_tokens,
        "messages": out_msgs,
        "stream": stream,
    }
    if system.strip():
        body["system"] = system
    if tools:
        body["tools"] = [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "input_schema": t.get("parameters") or {"type": "object", "properties": {}},
            }
            for t in tools
        ]
    return body


def _parse_completion_json(payload: dict[str, Any]) -> AssistantTurn:
    choices = payload.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    raw_content = message.get("content")
    if isinstance(raw_content, list):
        text = "".join(str(p.get("text") or "") for p in raw_content if isinstance(p, dict))
    else:
        text = str(raw_content or "")
    tool_calls: list[ToolCall] = []
    for idx, tc in enumerate(message.get("tool_calls") or []):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = str(fn.get("name") or tc.get("name") or "").strip()
        if not name:
            continue
        tool_calls.append(ToolCall(
            id=str(tc.get("id") or f"call_{idx}"),
            name=name,
            arguments=_safe_parse_args(fn.get("arguments")),
        ))
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    finish_reason = str(choice.get("finish_reason") or ("tool_calls" if tool_calls else "stop"))
    return AssistantTurn(text=text, tool_calls=tool_calls, usage=usage, finish_reason=finish_reason)


def _parse_response_json(payload: dict[str, Any]) -> AssistantTurn:
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    for idx, item in enumerate(payload.get("output") or []):
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "function_call":
            name = str(item.get("name") or "").strip()
            if name:
                tool_calls.append(ToolCall(
                    id=str(item.get("call_id") or item.get("id") or f"call_{idx}"),
                    name=name,
                    arguments=_safe_parse_args(item.get("arguments")),
                ))
        elif itype == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    if part.get("text"):
                        text_parts.append(str(part["text"]))
    text = "".join(text_parts)
    if not text and payload.get("output_text"):
        text = str(payload.get("output_text") or "")
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    finish_reason = str(payload.get("status") or ("tool_calls" if tool_calls else "stop"))
    return AssistantTurn(text=text, tool_calls=tool_calls, usage=usage, finish_reason=finish_reason)


def _parse_anthropic_json(payload: dict[str, Any]) -> AssistantTurn:
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    for idx, block in enumerate(payload.get("content") or []):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            if block.get("text"):
                text_parts.append(str(block["text"]))
        elif btype == "tool_use":
            name = str(block.get("name") or "").strip()
            if name:
                tool_calls.append(ToolCall(
                    id=str(block.get("id") or f"toolu_{idx}"),
                    name=name,
                    arguments=_safe_parse_args(block.get("input")),
                ))
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    finish_reason = str(payload.get("stop_reason") or ("tool_use" if tool_calls else "end_turn"))
    return AssistantTurn(
        text="".join(text_parts),
        tool_calls=tool_calls,
        usage=usage,
        finish_reason=finish_reason,
    )


def _parse_json_by_protocol(protocol: str, payload: dict[str, Any]) -> AssistantTurn:
    if protocol == "anthropic":
        return _parse_anthropic_json(payload)
    if protocol == "response":
        return _parse_response_json(payload)
    return _parse_completion_json(payload)


def _iter_sse_events(resp: Any) -> Any:
    """按 SSE 协议解析 (event_name, data_str) 元组（兼容按行或任意分块迭代）。"""
    event_name = ""
    data_lines: list[str] = []
    buf = ""
    for raw_chunk in resp:
        text = (
            raw_chunk.decode("utf-8", errors="replace")
            if isinstance(raw_chunk, (bytes, bytearray))
            else str(raw_chunk)
        )
        buf += text
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            stripped = line.rstrip("\r")
            if not stripped:
                if data_lines:
                    yield event_name, "\n".join(data_lines)
                    event_name = ""
                    data_lines = []
                continue
            if stripped.startswith(":"):
                continue
            if stripped.startswith("event:"):
                event_name = stripped[6:].strip()
            elif stripped.startswith("data:"):
                data_lines.append(stripped[5:].lstrip())
    if buf.strip():
        stripped = buf.rstrip("\r")
        if stripped.startswith("data:"):
            data_lines.append(stripped[5:].lstrip())
    if data_lines:
        yield event_name, "\n".join(data_lines)


def _parse_sse_completion(
    resp: Any,
    on_delta: Callable[[str], None] | None,
) -> tuple[AssistantTurn, bool]:
    text_parts: list[str] = []
    tc_slots: dict[int, dict[str, str]] = {}
    usage: dict[str, Any] = {}
    finish_reason = ""
    emitted = False
    for _, data_str in _iter_sse_events(resp):
        if data_str.strip() == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(chunk, dict):
            continue
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            content_piece = delta.get("content")
            if isinstance(content_piece, str) and content_piece:
                text_parts.append(content_piece)
                emitted = True
                if on_delta:
                    on_delta(content_piece)
            for tc_delta in delta.get("tool_calls") or []:
                if not isinstance(tc_delta, dict):
                    continue
                idx = int(tc_delta.get("index", 0))
                slot = tc_slots.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if tc_delta.get("id"):
                    slot["id"] = str(tc_delta["id"])
                fn = tc_delta.get("function") if isinstance(tc_delta.get("function"), dict) else {}
                if fn.get("name"):
                    slot["name"] += str(fn["name"])
                if fn.get("arguments"):
                    slot["arguments"] += str(fn["arguments"])
    tool_calls: list[ToolCall] = []
    for idx in sorted(tc_slots):
        slot = tc_slots[idx]
        name = slot["name"].strip()
        if not name:
            continue
        tool_calls.append(ToolCall(
            id=slot["id"] or f"call_{idx}",
            name=name,
            arguments=_safe_parse_args(slot["arguments"]),
        ))
    turn = AssistantTurn(
        text="".join(text_parts),
        tool_calls=tool_calls,
        usage=usage,
        finish_reason=finish_reason or ("tool_calls" if tool_calls else "stop"),
    )
    return turn, emitted


def _parse_sse_response(
    resp: Any,
    on_delta: Callable[[str], None] | None,
) -> tuple[AssistantTurn, bool]:
    text_parts: list[str] = []
    fc_slots: dict[str, dict[str, Any]] = {}
    fc_order: list[str] = []
    usage: dict[str, Any] = {}
    finish_reason = ""
    emitted = False
    completed_payload: dict[str, Any] | None = None

    for event_name, data_str in _iter_sse_events(resp):
        if data_str.strip() == "[DONE]":
            break
        try:
            evt = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        etype = str(evt.get("type") or event_name or "")
        if etype == "response.output_text.delta":
            piece = evt.get("delta")
            if isinstance(piece, str) and piece:
                text_parts.append(piece)
                emitted = True
                if on_delta:
                    on_delta(piece)
        elif etype == "response.output_item.added":
            item = evt.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                key = str(item.get("id") or item.get("call_id") or f"idx_{evt.get('output_index', len(fc_order))}")
                fc_slots[key] = {
                    "id": str(item.get("call_id") or item.get("id") or f"call_{len(fc_order)}"),
                    "name": str(item.get("name") or ""),
                    "arguments": str(item.get("arguments") or ""),
                }
                if key not in fc_order:
                    fc_order.append(key)
        elif etype == "response.function_call_arguments.delta":
            key = str(evt.get("item_id") or f"idx_{evt.get('output_index', 0)}")
            slot = fc_slots.setdefault(key, {"id": key, "name": "", "arguments": ""})
            if key not in fc_order:
                fc_order.append(key)
            if isinstance(evt.get("delta"), str):
                slot["arguments"] += evt["delta"]
        elif etype == "response.output_item.done":
            item = evt.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                key = str(item.get("id") or item.get("call_id") or f"idx_{evt.get('output_index', len(fc_order))}")
                fc_slots[key] = {
                    "id": str(item.get("call_id") or item.get("id") or key),
                    "name": str(item.get("name") or fc_slots.get(key, {}).get("name", "")),
                    "arguments": str(item.get("arguments") or fc_slots.get(key, {}).get("arguments", "")),
                }
                if key not in fc_order:
                    fc_order.append(key)
        elif etype == "response.completed":
            r_obj = evt.get("response")
            if isinstance(r_obj, dict):
                completed_payload = r_obj
                if isinstance(r_obj.get("usage"), dict):
                    usage = r_obj["usage"]
                if r_obj.get("status"):
                    finish_reason = str(r_obj["status"])
        elif etype == "error":
            err = evt.get("error")
            err_msg = err.get("message") if isinstance(err, dict) else str(err or "上游返回错误")
            raise AssistantLLMError(str(err_msg))

    if completed_payload is not None and not text_parts and not fc_order:
        turn = _parse_response_json(completed_payload)
        if turn.text and on_delta:
            on_delta(turn.text)
            emitted = True
        return turn, emitted

    tool_calls: list[ToolCall] = []
    for idx, key in enumerate(fc_order):
        slot = fc_slots[key]
        name = str(slot["name"]).strip()
        if not name:
            continue
        tool_calls.append(ToolCall(
            id=str(slot["id"] or f"call_{idx}"),
            name=name,
            arguments=_safe_parse_args(slot["arguments"]),
        ))
    turn = AssistantTurn(
        text="".join(text_parts),
        tool_calls=tool_calls,
        usage=usage,
        finish_reason=finish_reason or ("tool_calls" if tool_calls else "stop"),
    )
    return turn, emitted


def _parse_sse_anthropic(
    resp: Any,
    on_delta: Callable[[str], None] | None,
) -> tuple[AssistantTurn, bool]:
    text_parts: list[str] = []
    block_slots: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    finish_reason = ""
    emitted = False

    for event_name, data_str in _iter_sse_events(resp):
        try:
            evt = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        etype = str(evt.get("type") or event_name or "")
        if etype == "message_start":
            msg = evt.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                usage.update(msg["usage"])
        elif etype == "content_block_start":
            idx = int(evt.get("index", 0))
            block = evt.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                block_slots[idx] = {
                    "type": "tool_use",
                    "id": str(block.get("id") or f"toolu_{idx}"),
                    "name": str(block.get("name") or ""),
                    "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                    "partial_json": "",
                }
            elif isinstance(block, dict) and block.get("type") == "text":
                initial = str(block.get("text") or "")
                if initial:
                    text_parts.append(initial)
                    emitted = True
                    if on_delta:
                        on_delta(initial)
        elif etype == "content_block_delta":
            idx = int(evt.get("index", 0))
            delta = evt.get("delta")
            if not isinstance(delta, dict):
                continue
            dtype = delta.get("type")
            if dtype == "text_delta":
                piece = delta.get("text")
                if isinstance(piece, str) and piece:
                    text_parts.append(piece)
                    emitted = True
                    if on_delta:
                        on_delta(piece)
            elif dtype == "input_json_delta":
                slot = block_slots.get(idx)
                if slot is not None and isinstance(delta.get("partial_json"), str):
                    slot["partial_json"] += delta["partial_json"]
        elif etype == "message_delta":
            delta = evt.get("delta")
            if isinstance(delta, dict) and delta.get("stop_reason"):
                finish_reason = str(delta["stop_reason"])
            if isinstance(evt.get("usage"), dict):
                usage.update(evt["usage"])
        elif etype == "error":
            err = evt.get("error")
            err_msg = err.get("message") if isinstance(err, dict) else str(err or "上游返回错误")
            raise AssistantLLMError(str(err_msg))

    tool_calls: list[ToolCall] = []
    for idx in sorted(block_slots):
        slot = block_slots[idx]
        if slot.get("type") != "tool_use":
            continue
        name = str(slot.get("name") or "").strip()
        if not name:
            continue
        partial = str(slot.get("partial_json") or "").strip()
        args = _safe_parse_args(partial) if partial else _safe_parse_args(slot.get("input"))
        tool_calls.append(ToolCall(
            id=str(slot.get("id") or f"toolu_{idx}"),
            name=name,
            arguments=args,
        ))
    turn = AssistantTurn(
        text="".join(text_parts),
        tool_calls=tool_calls,
        usage=usage,
        finish_reason=finish_reason or ("tool_use" if tool_calls else "end_turn"),
    )
    return turn, emitted


def _read_http_error_body(exc: urllib.error.HTTPError, api_key: str) -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:
        raw = ""
    detail = ""
    if raw:
        try:
            doc = json.loads(raw)
            if isinstance(doc, dict):
                err = doc.get("error")
                if isinstance(err, dict) and err.get("message"):
                    detail = str(err["message"])
                elif doc.get("message"):
                    detail = str(doc["message"])
                else:
                    detail = raw
            else:
                detail = raw
        except json.JSONDecodeError:
            detail = raw
    return _sanitize_error(detail or str(exc.reason or exc), api_key)


def _send_once(
    config: AssistantConfig,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    stream: bool,
    on_delta: Callable[[str], None] | None,
    timeout_s: float,
    max_tokens: int,
    allow_private: bool,
) -> tuple[AssistantTurn, bool]:
    proto = config.protocol or "completion"
    endpoint, headers = _endpoint_and_headers(config, stream=stream)
    try:
        validate_outbound_url(endpoint, allow_private=allow_private)
    except SSRFError as exc:
        raise AssistantLLMError(f"助手模型地址未通过安全校验：{exc}") from exc

    if proto == "anthropic":
        body_dict = _build_anthropic_body(config, system, messages, tools, stream=stream, max_tokens=max_tokens)
    elif proto == "response":
        body_dict = _build_response_body(config, system, messages, tools, stream=stream, max_tokens=max_tokens)
    else:
        body_dict = _build_completion_body(config, system, messages, tools, stream=stream, max_tokens=max_tokens)

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body_dict, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            ctype = ""
            if hasattr(resp, "headers") and resp.headers is not None:
                for hk, hv in (resp.headers.items() if hasattr(resp.headers, "items") else ()):
                    if str(hk).lower() == "content-type":
                        ctype = str(hv or "").lower()
                        break
            if stream and "text/event-stream" in ctype:
                if proto == "anthropic":
                    return _parse_sse_anthropic(resp, on_delta)
                if proto == "response":
                    return _parse_sse_response(resp, on_delta)
                return _parse_sse_completion(resp, on_delta)

            raw_bytes = resp.read()
            payload = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(payload, dict):
                raise AssistantLLMError("上游模型返回了非对象 JSON")
            turn = _parse_json_by_protocol(proto, payload)
            emitted = False
            if turn.text and on_delta:
                on_delta(turn.text)
                emitted = True
            return turn, emitted
    except urllib.error.HTTPError as exc:
        msg = _read_http_error_body(exc, config.api_key)
        raise AssistantLLMError(
            f"模型接口返回 HTTP {exc.code}：{msg}",
            status_code=exc.code,
            retryable=exc.code in _STREAM_FALLBACK_STATUSES,
        ) from exc
    except (OSError, http.client.HTTPException, json.JSONDecodeError, ValueError) as exc:
        raise AssistantLLMError(
            f"调用模型接口失败：{_sanitize_error(str(exc), config.api_key)}",
            retryable=True,
        ) from exc


def call_assistant_llm(
    config: AssistantConfig,
    *,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    stream: bool = True,
    on_delta: Callable[[str], None] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    deploy_mode: str | None = None,
    allow_private: bool | None = None,
) -> AssistantTurn:
    """调用助手 LLM；流式失败且尚未输出增量时自动回退非流式请求。"""
    if not config.configured:
        raise AssistantLLMError("助手模型尚未配置，请在设置中配置助手或裁判模型")
    permit_private = allow_private_urls(deploy_mode) if allow_private is None else bool(allow_private)
    tool_list = list(tools or ())

    if not stream:
        turn, _ = _send_once(
            config,
            system,
            messages,
            tool_list,
            stream=False,
            on_delta=on_delta,
            timeout_s=timeout_s,
            max_tokens=max_tokens,
            allow_private=permit_private,
        )
        return turn

    any_emitted = False

    def _tracked_delta(chunk: str) -> None:
        nonlocal any_emitted
        if chunk:
            any_emitted = True
            if on_delta is not None:
                on_delta(chunk)

    try:
        turn, emitted = _send_once(
            config,
            system,
            messages,
            tool_list,
            stream=True,
            on_delta=_tracked_delta if on_delta is not None else None,
            timeout_s=timeout_s,
            max_tokens=max_tokens,
            allow_private=permit_private,
        )
        # 极少数上游在流式 + tool_calls 下返回空响应：回退非流式再试一次
        if not emitted and not turn.text and not turn.tool_calls:
            fallback_turn, _ = _send_once(
                config,
                system,
                messages,
                tool_list,
                stream=False,
                on_delta=on_delta,
                timeout_s=timeout_s,
                max_tokens=max_tokens,
                allow_private=permit_private,
            )
            return fallback_turn
        return turn
    except AssistantLLMError as exc:
        if any_emitted or exc.status_code in (401, 403) or "安全校验" in str(exc) or not exc.retryable:
            raise
        fallback_turn, _ = _send_once(
            config,
            system,
            messages,
            tool_list,
            stream=False,
            on_delta=on_delta,
            timeout_s=timeout_s,
            max_tokens=max_tokens,
            allow_private=permit_private,
        )
        return fallback_turn
