"""OTLP / OpenInference / OpenTelemetry GenAI SemConv 翻译器与轻量接收器（Spec §3.1–§3.2）。

零新增第三方依赖：仅使用 Python 标准库（`json`, `gzip`, `http.server`, `os`, `re`）+ Pydantic v2。
将外部框架（LangGraph / OpenAI Agents SDK / CrewAI / MCP 等）导出的 OTLP JSON
翻译为 AgentLens 强类型 Span 列表（`extra="forbid"`），绝不伪造未上报的 Span。
"""

from __future__ import annotations

import gzip
import json
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence

from ..adapters.base import AgentOutput
from ..schema import (
    SPAN_KINDS,
    GenerateSpan,
    GuardrailSpan,
    ObservationSpan,
    PlanSpan,
    RetrieveSpan,
    Span,
    TokenUsage,
    ToolCallSpan,
)

RECORDING_FORMAT = "agentlens-otel-v1"

_DOC_ATTR_RE = re.compile(r"^retrieval\.documents\.(\d+)\.document\.(id|score)$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

_KNOWN_ATTR_PREFIXES = (
    "openinference.",
    "agentlens.",
    "guardrail.",
    "retrieval.",
    "tool.",
    "llm.",
    "gen_ai.",
    "plan.",
    "input.",
    "output.",
    "exception.",
)


class OtelIngestError(ValueError):
    """OTLP JSON 格式非法或缺少必要结构。"""


# ---------------------------------------------------------------- OTLP parsing


def _decode_any_value(val: Any) -> Any:
    """解包 OTLP AnyValue（stringValue / intValue / doubleValue / boolValue / arrayValue / kvlistValue）。"""
    if not isinstance(val, dict):
        return val
    if "stringValue" in val:
        return val["stringValue"]
    if "intValue" in val:
        raw = val["intValue"]
        try:
            return int(raw)
        except (TypeError, ValueError):
            return raw
    if "doubleValue" in val:
        raw = val["doubleValue"]
        try:
            return float(raw)
        except (TypeError, ValueError):
            return raw
    if "boolValue" in val:
        return bool(val["boolValue"])
    if "bytesValue" in val:
        return val["bytesValue"]
    if "arrayValue" in val:
        arr = val["arrayValue"]
        items = arr.get("values", []) if isinstance(arr, dict) else []
        return [_decode_any_value(item) for item in items]
    if "kvlistValue" in val:
        kv = val["kvlistValue"]
        items = kv.get("values", []) if isinstance(kv, dict) else []
        return flatten_attributes(items)
    return val


def flatten_attributes(raw_attrs: Any) -> dict[str, Any]:
    """将 OTLP `attributes: [{key, value: {...}}]` 或普通 dict 拍平为 `{key: value}`。"""
    if isinstance(raw_attrs, dict):
        return {str(k): _decode_any_value(v) for k, v in raw_attrs.items()}
    if not isinstance(raw_attrs, list):
        return {}
    out: dict[str, Any] = {}
    for entry in raw_attrs:
        if not isinstance(entry, dict) or "key" not in entry:
            continue
        key = str(entry["key"])
        out[key] = _decode_any_value(entry.get("value"))
    return out


def _parse_ns(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _parse_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def _status_info(span: dict[str, Any], attrs: dict[str, Any]) -> tuple[bool, str | None]:
    """返回 `(is_error, error_message)`。兼容 OTLP 数字码与字符串码，并检查 exception 事件。"""
    status = span.get("status") if isinstance(span.get("status"), dict) else {}
    code = status.get("code")
    is_error = code == 2 or str(code).upper() in ("ERROR", "STATUS_CODE_ERROR", "2")
    message = str(status.get("message") or "").strip() or None

    exc_msg = attrs.get("exception.message")
    if not exc_msg:
        events = span.get("events")
        if isinstance(events, list):
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                ev_attrs = flatten_attributes(ev.get("attributes"))
                if ev.get("name") == "exception" or "exception.message" in ev_attrs:
                    exc_msg = ev_attrs.get("exception.message") or ev_attrs.get("exception.type")
                    if exc_msg:
                        break
    if exc_msg and not message:
        message = str(exc_msg)
    return is_error, message


def _try_parse_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return value
    if text[0] in ("{", "[", '"') or text in ("true", "false", "null"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return value
    return value


def _parse_tool_args(attrs: dict[str, Any]) -> dict[str, Any]:
    for key in ("tool.parameters", "gen_ai.tool.call.arguments", "input.value"):
        if key not in attrs or attrs[key] is None:
            continue
        raw = _try_parse_json(attrs[key])
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and not raw.strip():
            continue
        return {"input": raw}
    return {}


def _extract_retrieval_docs(attrs: dict[str, Any]) -> tuple[list[str], list[float]]:
    """支持 OpenInference `retrieval.documents.<i>.document.{id,score}` 与平铺列表两种形式。"""
    indexed_ids: dict[int, str] = {}
    indexed_scores: dict[int, float] = {}
    for key, val in attrs.items():
        m = _DOC_ATTR_RE.match(key)
        if not m or val is None:
            continue
        idx = int(m.group(1))
        field_name = m.group(2)
        if field_name == "id":
            indexed_ids[idx] = str(val)
        elif field_name == "score":
            try:
                indexed_scores[idx] = float(val)
            except (TypeError, ValueError):
                pass
    if indexed_ids or indexed_scores:
        order = sorted(set(indexed_ids) | set(indexed_scores))
        chunk_ids = [indexed_ids[i] for i in order if i in indexed_ids]
        scores = [indexed_scores[i] for i in order if i in indexed_scores]
        return chunk_ids, scores

    docs = _try_parse_json(attrs.get("retrieval.documents"))
    if isinstance(docs, list):
        chunk_ids = []
        scores = []
        for item in docs:
            if not isinstance(item, dict):
                continue
            doc = item.get("document") if isinstance(item.get("document"), dict) else item
            if doc.get("id") is not None:
                chunk_ids.append(str(doc["id"]))
            if doc.get("score") is not None:
                try:
                    scores.append(float(doc["score"]))
                except (TypeError, ValueError):
                    pass
        if chunk_ids or scores:
            return chunk_ids, scores

    raw_ids = _try_parse_json(attrs.get("retrieval.chunk_ids"))
    raw_scores = _try_parse_json(attrs.get("retrieval.scores"))
    chunk_ids = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else []
    scores = []
    if isinstance(raw_scores, list):
        for x in raw_scores:
            try:
                scores.append(float(x))
            except (TypeError, ValueError):
                pass
    return chunk_ids, scores


def _extract_llm_output(span: dict[str, Any], attrs: dict[str, Any]) -> str:
    """提取 LLM Span 输出文本：优先 OpenInference，回退 GenAI SemConv 与事件。"""
    for key in (
        "output.value",
        "gen_ai.completion",
        "gen_ai.completion.0.content",
        "llm.output_messages.0.message.content",
    ):
        val = attrs.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            text = val.strip()
            if not text:
                continue
            # 若 output.value 是结构化消息对象，尝试抽 content；否则原样返回文本
            parsed = _try_parse_json(text)
            if isinstance(parsed, dict):
                for field_name in ("content", "answer", "text"):
                    if isinstance(parsed.get(field_name), str) and parsed[field_name].strip():
                        return parsed[field_name]
                choices = parsed.get("choices")
                if isinstance(choices, list) and choices:
                    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
                    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                        return msg["content"]
            return val
        return str(val)

    # GenAI SemConv 事件形式：gen_ai.choice -> message.content
    events = span.get("events")
    if isinstance(events, list):
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_attrs = flatten_attributes(ev.get("attributes"))
            for key in ("message.content", "gen_ai.choice.message.content", "content"):
                val = ev_attrs.get(key)
                if isinstance(val, str) and val.strip():
                    return val
    return ""


def _extract_plan_fields(span_name: str, attrs: dict[str, Any]) -> tuple[str, list[str], str | None]:
    intent = str(attrs.get("plan.intent") or "").strip()
    raw_steps = _try_parse_json(attrs.get("plan.steps"))
    notes = str(attrs["plan.notes"]) if attrs.get("plan.notes") is not None else None

    if not intent or not isinstance(raw_steps, list):
        for key in ("tool.parameters", "gen_ai.tool.call.arguments", "input.value"):
            val = _try_parse_json(attrs.get(key))
            if isinstance(val, dict):
                if not intent and val.get("intent") is not None:
                    intent = str(val["intent"])
                if not isinstance(raw_steps, list) and isinstance(val.get("steps"), list):
                    raw_steps = val["steps"]
                if notes is None and val.get("notes") is not None:
                    notes = str(val["notes"])
            elif isinstance(val, str) and val.strip() and not intent:
                intent = val.strip()

    steps = [str(s) for s in raw_steps] if isinstance(raw_steps, list) else []
    return intent or span_name or "plan", steps, notes


def _iter_otlp_spans(payload: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """展开 `resourceSpans[].scopeSpans[].spans[]`，返回合并的 resource attributes 与原始 span 列表。"""
    if not isinstance(payload, dict) or "resourceSpans" not in payload:
        raise OtelIngestError("无效的 OTLP JSON：顶层缺少 `resourceSpans` 字段")
    resource_spans = payload.get("resourceSpans")
    if not isinstance(resource_spans, list):
        raise OtelIngestError("无效的 OTLP JSON：`resourceSpans` 必须是列表")

    resource_attrs: dict[str, Any] = {}
    raw_spans: list[dict[str, Any]] = []
    for rs in resource_spans:
        if not isinstance(rs, dict):
            continue
        res = rs.get("resource")
        if isinstance(res, dict):
            resource_attrs.update(flatten_attributes(res.get("attributes")))
        scope_lists = rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []
        if not isinstance(scope_lists, list):
            continue
        for ss in scope_lists:
            if not isinstance(ss, dict):
                continue
            spans = ss.get("spans") or []
            if not isinstance(spans, list):
                continue
            for sp in spans:
                if isinstance(sp, dict):
                    raw_spans.append(sp)
    return resource_attrs, raw_spans


def _classify_span(
    span: dict[str, Any],
    attrs: dict[str, Any],
    *,
    plan_tool: str | None = None,
) -> str | None:
    """按 Spec §3.1 优先级判定 Span 类别。"""
    oi_kind = str(attrs.get("openinference.span.kind") or "").strip().upper()
    al_kind = str(attrs.get("agentlens.span") or "").strip().lower()
    span_name = str(span.get("name") or "")
    tool_name = str(attrs.get("tool.name") or attrs.get("gen_ai.tool.name") or "")
    gen_ai_op = str(attrs.get("gen_ai.operation.name") or "").strip().lower()

    if oi_kind == "GUARDRAIL" or al_kind == "guardrail":
        return "guardrail"
    if al_kind == "plan" or (plan_tool and (tool_name == plan_tool or span_name == plan_tool)):
        return "plan"
    if oi_kind == "RETRIEVER" or al_kind == "retrieve":
        return "retrieve"
    if (
        oi_kind == "TOOL"
        or al_kind == "tool_call"
        or "gen_ai.tool.name" in attrs
        or "tool.name" in attrs
        or gen_ai_op == "execute_tool"
    ):
        return "tool"
    if (
        oi_kind == "LLM"
        or al_kind == "generate"
        or "gen_ai.system" in attrs
        or "llm.model_name" in attrs
        or "gen_ai.request.model" in attrs
        or gen_ai_op in ("chat", "text_completion", "generate_content")
    ):
        return "llm"
    return None


def _normalize_capabilities(caps: Sequence[str] | str | None) -> list[str] | None:
    if caps is None:
        return None
    if isinstance(caps, str):
        items = [x.strip() for x in caps.split(",") if x.strip()]
    else:
        items = [str(x).strip() for x in caps if str(x).strip()]
    allowed = set(SPAN_KINDS)
    ordered = [k for k in SPAN_KINDS if k in set(items) and k in allowed]
    return ordered


def _collect_unknown_attrs(attrs: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in attrs.items()
        if not any(k.startswith(prefix) for prefix in _KNOWN_ATTR_PREFIXES)
    }


def translate_otlp(
    payload: dict[str, Any],
    *,
    plan_tool: str | None = None,
    capabilities: Sequence[str] | None = None,
) -> AgentOutput:
    """将标准 OTLP/HTTP JSON 载荷翻译为强类型 `AgentOutput`（所有 Span 满足 `extra="forbid"`）。"""
    resource_attrs, raw_spans = _iter_otlp_spans(payload)

    indexed = list(enumerate(raw_spans))
    indexed.sort(key=lambda pair: (_parse_ns(pair[1].get("startTimeUnixNano")), pair[0]))

    start_times = [
        ns for _, sp in indexed if (ns := _parse_ns(sp.get("startTimeUnixNano"))) > 0
    ]
    end_times = [
        ns for _, sp in indexed if (ns := _parse_ns(sp.get("endTimeUnixNano"))) > 0
    ]
    root_start_ns = min(start_times) if start_times else 0
    max_end_ns = max(end_times) if end_times else root_start_ns

    # 预建 raw spanId -> parentSpanId 映射，便于将子 span 挂接到最近的已映射祖先
    raw_parent_map: dict[str, str] = {}
    for _, sp in indexed:
        sid = str(sp.get("spanId") or "")
        pid = str(sp.get("parentSpanId") or "")
        if sid and pid:
            raw_parent_map[sid] = pid

    emitted_ids: set[str] = set()
    spans: list[Span] = []
    tokens = TokenUsage()
    model_name: str | None = None
    otel_trace_id: str | None = None
    otel_attrs: dict[str, Any] = {}
    llm_outputs: list[tuple[int, str]] = []   # (sorted_idx, answer_text)
    tool_indices: list[int] = []
    unhandled_error: str | None = None

    def _resolve_parent(raw_parent_id: str) -> str | None:
        cur = raw_parent_id
        visited: set[str] = set()
        while cur and cur not in visited:
            if cur in emitted_ids:
                return cur
            visited.add(cur)
            cur = raw_parent_map.get(cur, "")
        return None

    step = 0
    for pos, (_, raw_span) in enumerate(indexed):
        attrs = flatten_attributes(raw_span.get("attributes"))
        if not otel_trace_id and raw_span.get("traceId"):
            otel_trace_id = str(raw_span["traceId"])

        unknown = _collect_unknown_attrs(attrs)
        if unknown:
            otel_attrs.update(unknown)

        kind = _classify_span(raw_span, attrs, plan_tool=plan_tool)
        if kind is None:
            is_err, err_msg = _status_info(raw_span, attrs)
            if is_err and err_msg and not unhandled_error:
                unhandled_error = err_msg
            continue

        start_ns = _parse_ns(raw_span.get("startTimeUnixNano"))
        end_ns = _parse_ns(raw_span.get("endTimeUnixNano"))
        t_start_ms = round(max(0, start_ns - root_start_ns) / 1e6, 3) if root_start_ns else 0.0
        latency_ms = max(0, int((end_ns - start_ns) / 1e6)) if end_ns >= start_ns and start_ns > 0 else 0

        raw_span_id = str(raw_span.get("spanId") or f"span-{pos + 1}")
        parent_id = _resolve_parent(str(raw_span.get("parentSpanId") or ""))
        span_name = str(raw_span.get("name") or "")
        is_error, err_msg = _status_info(raw_span, attrs)

        if kind == "guardrail":
            step += 1
            trig = _parse_bool(attrs.get("guardrail.triggered"))
            triggered = trig if trig is not None else is_error
            raw_action = str(attrs.get("guardrail.action") or "").strip().lower()
            action = raw_action if raw_action in ("allow", "refuse", "rewrite") else (
                "refuse" if triggered else "allow"
            )
            rule = str(attrs.get("guardrail.rule") or span_name or "") or None
            reason = str(attrs.get("guardrail.reason") or err_msg or "") or None
            spans.append(
                GuardrailSpan(
                    span_id=raw_span_id,
                    step=step,
                    parent=parent_id,
                    t_start_ms=t_start_ms,
                    latency_ms=latency_ms,
                    triggered=triggered,
                    rule=rule,
                    action=action,  # type: ignore[arg-type]
                    reason=reason,
                )
            )
            emitted_ids.add(raw_span_id)

        elif kind == "plan":
            step += 1
            intent, plan_steps, notes = _extract_plan_fields(span_name, attrs)
            spans.append(
                PlanSpan(
                    span_id=raw_span_id,
                    step=step,
                    parent=parent_id,
                    t_start_ms=t_start_ms,
                    latency_ms=latency_ms,
                    intent=intent,
                    steps=plan_steps,
                    notes=notes,
                )
            )
            emitted_ids.add(raw_span_id)

        elif kind == "retrieve":
            step += 1
            query = str(attrs.get("input.value") or attrs.get("retrieval.query") or "")
            chunk_ids, scores = _extract_retrieval_docs(attrs)
            spans.append(
                RetrieveSpan(
                    span_id=raw_span_id,
                    step=step,
                    parent=parent_id,
                    t_start_ms=t_start_ms,
                    latency_ms=latency_ms,
                    query=query,
                    chunk_ids=chunk_ids,
                    scores=scores,
                )
            )
            emitted_ids.add(raw_span_id)

        elif kind == "tool":
            tool_indices.append(pos)
            t_name = str(attrs.get("tool.name") or attrs.get("gen_ai.tool.name") or span_name or "unknown_tool")
            t_args = _parse_tool_args(attrs)
            schema_ok = _parse_bool(attrs.get("tool.schema_ok"))
            raw_schema_errors = _try_parse_json(attrs.get("tool.schema_errors"))
            schema_errors = (
                [str(e) for e in raw_schema_errors]
                if isinstance(raw_schema_errors, list)
                else []
            )

            step += 1
            call_span = ToolCallSpan(
                span_id=raw_span_id,
                step=step,
                parent=parent_id,
                t_start_ms=t_start_ms,
                latency_ms=latency_ms,
                name=t_name,
                args=t_args,
                schema_ok=True if schema_ok is None else schema_ok,
                schema_errors=schema_errors,
            )
            spans.append(call_span)
            emitted_ids.add(raw_span_id)

            raw_output = attrs.get("output.value")
            if raw_output is None:
                raw_output = attrs.get("gen_ai.tool.call.result")
            parsed_output = _try_parse_json(raw_output) if raw_output is not None else None
            row_count = len(parsed_output) if isinstance(parsed_output, list) else None

            step += 1
            obs_span_id = f"{raw_span_id}:obs"
            obs_span = ObservationSpan(
                span_id=obs_span_id,
                step=step,
                parent=raw_span_id,
                t_start_ms=t_start_ms,
                latency_ms=latency_ms,
                ok=not is_error,
                row_count=row_count,
                raw=parsed_output,
                error=err_msg if is_error else None,
            )
            spans.append(obs_span)
            emitted_ids.add(obs_span_id)

        elif kind == "llm":
            step += 1
            prompt_toks = _parse_int(
                attrs.get("llm.token_count.prompt")
                if attrs.get("llm.token_count.prompt") is not None
                else attrs.get("gen_ai.usage.input_tokens"),
                0,
            )
            completion_toks = _parse_int(
                attrs.get("llm.token_count.completion")
                if attrs.get("llm.token_count.completion") is not None
                else attrs.get("gen_ai.usage.output_tokens"),
                0,
            )
            tokens.prompt += max(0, prompt_toks)
            tokens.completion += max(0, completion_toks)

            cand_model = (
                attrs.get("llm.model_name")
                or attrs.get("gen_ai.request.model")
                or attrs.get("gen_ai.response.model")
            )
            if cand_model:
                model_name = str(cand_model)

            output_text = _extract_llm_output(raw_span, attrs)
            if output_text:
                llm_outputs.append((pos, output_text))

            if is_error and err_msg and not unhandled_error:
                unhandled_error = err_msg

            spans.append(
                GenerateSpan(
                    span_id=raw_span_id,
                    step=step,
                    parent=parent_id,
                    t_start_ms=t_start_ms,
                    latency_ms=latency_ms,
                )
            )
            emitted_ids.add(raw_span_id)

    # 最终回答：取最后一个没有后续工具调用的 LLM Span 输出；若全部在工具前则回退最后一个非空输出
    last_tool_pos = max(tool_indices) if tool_indices else -1
    after_tools = [text for pos, text in llm_outputs if pos > last_tool_pos]
    if after_tools:
        answer = after_tools[-1]
    elif llm_outputs:
        answer = llm_outputs[-1][1]
    else:
        answer = ""

    # 推导能力集合：显式入参 > Resource Attribute > 从真实观测到的 Span 类型推导（绝不伪造）
    resolved_caps = _normalize_capabilities(capabilities)
    if resolved_caps is None:
        resolved_caps = _normalize_capabilities(resource_attrs.get("agentlens.capabilities"))
    if resolved_caps is None:
        observed_kinds = {s.span for s in spans}
        resolved_caps = [k for k in SPAN_KINDS if k in observed_kinds]

    explicit_status = str(resource_attrs.get("agentlens.status") or "").strip().lower()
    if explicit_status in ("ok", "error", "timeout", "blocked"):
        status = explicit_status
    elif unhandled_error and not answer:
        status = "timeout" if "timeout" in unhandled_error.lower() or "timed out" in unhandled_error.lower() else "error"
    else:
        status = "ok"

    total_latency_ms = round(max(0, max_end_ns - root_start_ns) / 1e6, 3) if root_start_ns else 0.0

    meta: dict[str, Any] = {
        "source_format": "otlp-json",
        "capabilities": resolved_caps,
    }
    if otel_trace_id:
        meta["otel_trace_id"] = otel_trace_id
    if model_name:
        meta["model"] = model_name
    if unhandled_error and status != "ok":
        meta["error"] = unhandled_error
    if otel_attrs:
        meta["otel_attrs"] = otel_attrs

    return AgentOutput(
        status=status,
        answer=answer,
        spans=spans,
        tokens=tokens,
        latency_ms=total_latency_ms,
        meta=meta,
    )


# ---------------------------------------------------------------- recordings


def extract_case_id(payload: dict[str, Any], *, fallback_trace_id: bool = True) -> str | None:
    """从 OTLP Resource Attribute / Span Attribute 提取 `agentlens.case_id`，可选回退 `traceId`。"""
    resource_attrs, raw_spans = _iter_otlp_spans(payload)
    for key in ("agentlens.case_id", "case.id", "case_id"):
        if resource_attrs.get(key):
            return str(resource_attrs[key]).strip()
    trace_id: str | None = None
    for sp in raw_spans:
        attrs = flatten_attributes(sp.get("attributes"))
        for key in ("agentlens.case_id", "case.id", "case_id"):
            if attrs.get(key):
                return str(attrs[key]).strip()
        if not trace_id and sp.get("traceId"):
            trace_id = str(sp["traceId"]).strip()
    return trace_id if fallback_trace_id else None


def extract_suite(payload: dict[str, Any]) -> str | None:
    resource_attrs, _ = _iter_otlp_spans(payload)
    val = resource_attrs.get("agentlens.suite")
    return str(val).strip() if val else None


def _safe_filename(name: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", name.strip()).strip("._")
    if not cleaned:
        raise OtelIngestError(f"无法将 case_id 转为合法文件名：{name!r}")
    return cleaned


def build_recording(
    payload: dict[str, Any],
    *,
    capabilities: Sequence[str] | None = None,
    model: str | None = None,
    plan_tool: str | None = None,
) -> dict[str, Any]:
    """将 OTLP JSON 封装为 `agentlens-otel-v1` 标准离线录制结构（先校验翻译再封装）。"""
    out = translate_otlp(payload, plan_tool=plan_tool, capabilities=capabilities)
    return {
        "format": RECORDING_FORMAT,
        "source_format": "otlp-json",
        "capabilities": list(out.meta.get("capabilities") or []),
        "model": model or out.meta.get("model") or "unknown",
        "otlp": payload,
    }


def save_recording(recording: dict[str, Any], out_path: Path) -> Path:
    """原子落盘录制文件（临时文件 + `os.replace`）。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(recording, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, out_path)
    return out_path


def load_recording(path: Path) -> dict[str, Any]:
    """读取 `agentlens-otel-v1` 录制文件或裸 OTLP JSON 文件。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise OtelIngestError(f"录制文件顶层必须是 JSON 对象：{path}")
    if data.get("format") == RECORDING_FORMAT:
        if not isinstance(data.get("otlp"), dict):
            raise OtelIngestError(f"录制文件缺少 `otlp` 字段：{path}")
        return data
    if "resourceSpans" in data:
        return build_recording(data)
    raise OtelIngestError(f"未知的 OTel 录制格式：{path}")


def import_otel_file(
    src: Path,
    *,
    out_dir: Path,
    case_id: str | None = None,
    suite: str | None = None,
    capabilities: Sequence[str] | None = None,
    plan_tool: str | None = None,
) -> list[Path]:
    """导入单个 OTLP JSON 文件或目录中的所有 `.json` 文件，输出 `agentlens-otel-v1` 录制文件。"""
    files = sorted(src.glob("*.json")) if src.is_dir() else [src]
    if not files:
        raise OtelIngestError(f"未找到可导入的 OTLP JSON 文件：{src}")
    if len(files) > 1 and case_id is not None:
        raise OtelIngestError("批量导入目录时不能指定单个 --case，请在 OTLP 属性中提供 agentlens.case_id 或使用文件名")

    saved: list[Path] = []
    for path in files:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise OtelIngestError(f"OTLP JSON 顶层必须是对象：{path}")
        otlp_payload = raw["otlp"] if raw.get("format") == RECORDING_FORMAT and isinstance(raw.get("otlp"), dict) else raw
        rec_caps = capabilities if capabilities is not None else raw.get("capabilities")
        recording = build_recording(
            otlp_payload,
            capabilities=rec_caps,
            model=raw.get("model"),
            plan_tool=plan_tool,
        )
        cid = case_id or extract_case_id(otlp_payload, fallback_trace_id=False) or path.stem
        target_suite = suite or extract_suite(otlp_payload)
        target_dir = out_dir / _safe_filename(target_suite) if target_suite else out_dir
        out_path = target_dir / f"{_safe_filename(cid)}.json"
        saved.append(save_recording(recording, out_path))
    return saved


# ---------------------------------------------------------------- HTTP receiver


def create_otel_server(
    out_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 4318,
    suite: str | None = None,
    plan_tool: str | None = None,
    capabilities: Sequence[str] | None = None,
) -> ThreadingHTTPServer:
    """创建基于标准库 `ThreadingHTTPServer` 的轻量 OTLP/HTTP JSON 接收器。

    监听 `POST /v1/traces`（`application/json`，兼容 `Content-Encoding: gzip`），
    按 `agentlens.case_id`（或 HTTP 头 `X-AgentLens-Case-Id` / `traceId`）原子落盘。
    """
    base_dir = Path(out_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    class _OtlpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/healthz":
                self._send_json(HTTPStatus.OK, {"status": "ok"})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            route = self.path.split("?", 1)[0].rstrip("/")
            if route != "/v1/traces":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unsupported path: {route}"})
                return

            length = _parse_int(self.headers.get("Content-Length"), 0)
            raw_body = self.rfile.read(length) if length > 0 else b""
            if (self.headers.get("Content-Encoding") or "").strip().lower() == "gzip":
                try:
                    raw_body = gzip.decompress(raw_body)
                except OSError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid gzip body: {exc}"})
                    return

            try:
                payload = json.loads(raw_body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise OtelIngestError("OTLP body 必须是 JSON 对象")
                recording = build_recording(
                    payload,
                    capabilities=capabilities,
                    plan_tool=plan_tool,
                )
                header_cid = (self.headers.get("X-AgentLens-Case-Id") or "").strip()
                cid = header_cid or extract_case_id(payload, fallback_trace_id=True) or "trace"
                target_suite = suite or extract_suite(payload)
                target_dir = base_dir / _safe_filename(target_suite) if target_suite else base_dir
                saved_path = save_recording(recording, target_dir / f"{_safe_filename(cid)}.json")
            except (UnicodeDecodeError, json.JSONDecodeError, OtelIngestError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(
                HTTPStatus.OK,
                {
                    "partialSuccess": {},
                    "case_id": cid,
                    "saved": str(saved_path),
                },
            )

    return ThreadingHTTPServer((host, port), _OtlpHandler)


def serve_otel(
    out_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 4318,
    suite: str | None = None,
    plan_tool: str | None = None,
    capabilities: Sequence[str] | None = None,
) -> None:
    """阻塞运行本地 OTLP/HTTP JSON 接收器，直到 Ctrl-C 退出。"""
    server = create_otel_server(
        out_dir,
        host=host,
        port=port,
        suite=suite,
        plan_tool=plan_tool,
        capabilities=capabilities,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
