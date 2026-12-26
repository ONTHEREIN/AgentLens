"""主流外部 Agent 对话采集器（Claude Code / Codex CLI / Gemini CLI / Cursor / 通用推送）。

将外部 Agent 在本机产生的会话日志或实时推送的单轮对话，统一转换为 AgentLens 标准
Trace（含 plan / tool_call / observation / generate Span 链路与上下文），增量去重落盘到
`<root>/recordings/live_chats/<source>-<YYYYMMDD>.jsonl`，供审计台「线上对话」页面直接查看与归因。

零新增第三方依赖（纯 Python 标准库 + 现有 pydantic Trace Schema）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from ..schema import (
    GenerateSpan,
    ObservationSpan,
    PlanSpan,
    SCHEMA_VERSION,
    TokenUsage,
    ToolCallSpan,
    Trace,
)

MAX_TEXT_LEN = 8000
MAX_RAW_LEN = 3000
HOOK_MARKER = "agentlens-sync-hook"
SAFE_STEM = re.compile(r"[^0-9A-Za-z_-]+")

# 外部 Agent（WorkBuddy / Claude Code / Codex 等）常在 user 消息中注入大段 XML 系统上下文，
# 采集时必须剥离，只保留用户的真实提问，避免污染标题与归因。
_INJECTED_TAG_NAMES = (
    "system-reminder",
    "identity_context",
    "user_info",
    "environment_context",
    "permissions instructions",
    "collaboration_mode",
    "tone_and_style",
    "product_identity",
    "local-command-caveat",
    "command-message",
    "command-name",
    "command-args",
    "context",
    "workspace_context",
    "ide_opened_file",
    "ide_selection",
    "AGENTS.md",
    "task-notification",
)
_INJECTED_BLOCK_RES = [
    re.compile(rf"<{re.escape(tag)}(?:\s[^>]*)?>.*?</{re.escape(tag)}>", re.DOTALL | re.IGNORECASE)
    for tag in _INJECTED_TAG_NAMES
]
_INJECTED_OPEN_RES = [
    re.compile(rf"<{re.escape(tag)}(?:\s[^>]*)?>.*", re.DOTALL | re.IGNORECASE)
    for tag in _INJECTED_TAG_NAMES
]
_USER_QUERY_RE = re.compile(r"<user_query>(.*?)</user_query>", re.DOTALL | re.IGNORECASE)


def _clean_user_text(raw: str) -> str:
    """剥离外部 Agent 注入的隐藏系统标签块，只保留用户真实输入。"""
    if not raw:
        return ""
    text = raw
    # WorkBuddy 常把真实提问包在 <user_query>...</user_query> 中
    uq = _USER_QUERY_RE.findall(text)
    if uq:
        extracted = "\n\n".join(part.strip() for part in uq if part.strip()).strip()
        if extracted:
            return extracted
    for pat in _INJECTED_BLOCK_RES:
        text = pat.sub("", text)
    for pat in _INJECTED_OPEN_RES:
        text = pat.sub("", text)
    # 清理多余空白行
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


@dataclass(frozen=True)
class SourceSpec:
    id: str
    name: str
    description: str
    supports_hook: bool = False


SOURCE_SPECS: dict[str, SourceSpec] = {
    "claude-code": SourceSpec(
        id="claude-code",
        name="Claude Code",
        description="扫描 ~/.claude/projects/*/*.jsonl（含思考、工具调用与返回）",
        supports_hook=True,
    ),
    "codex": SourceSpec(
        id="codex",
        name="Codex CLI",
        description="扫描 ~/.codex/sessions/*/*/*/*.jsonl（含 reasoning 与函数调用）",
        supports_hook=False,
    ),
    "workbuddy": SourceSpec(
        id="workbuddy",
        name="WorkBuddy",
        description="扫描 ~/.workbuddy/projects/*/*.jsonl（含推理与函数调用链）",
        supports_hook=False,
    ),
    "opencode": SourceSpec(
        id="opencode",
        name="OpenCode",
        description="只读直连 ~/.local/share/opencode/opencode.db（SQLite 会话/推理/工具）",
        supports_hook=False,
    ),
    "dsh": SourceSpec(
        id="dsh",
        name="DeepSeek Harness",
        description="扫描 ~/.dsh/sessions/*/*/session.v*.jsonl[.zstd]",
        supports_hook=False,
    ),
    "gemini-cli": SourceSpec(
        id="gemini-cli",
        name="Gemini CLI",
        description="扫描 ~/.gemini/tmp/*/chats/session-*.json",
        supports_hook=False,
    ),
    "cursor": SourceSpec(
        id="cursor",
        name="Cursor",
        description="扫描 ~/.cursor/projects/*/agent-transcripts/*.jsonl",
        supports_hook=False,
    ),
}

SOURCE_ORDER = (
    "claude-code",
    "codex",
    "workbuddy",
    "opencode",
    "dsh",
    "gemini-cli",
    "cursor",
)


def _truncate(text: str, limit: int = MAX_TEXT_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（已截断，原始长度 {len(text)} 字符）"


def _safe_id(raw: str, max_len: int = 48) -> str:
    cleaned = SAFE_STEM.sub("-", raw.strip()).strip("-")
    if not cleaned:
        cleaned = "session"
    if len(cleaned) <= max_len:
        return cleaned
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[: max_len - 9]}-{digest}"


def _parse_iso_ts(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(val)
    except ValueError:
        return None


def _date_tag(dt: datetime | None, fallback_file: Path | None = None) -> str:
    if dt is not None:
        return dt.astimezone().strftime("%Y%m%d")
    if fallback_file is not None and fallback_file.exists():
        return datetime.fromtimestamp(fallback_file.stat().st_mtime).strftime("%Y%m%d")
    return datetime.now().strftime("%Y%m%d")


def _extract_text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            if item.strip():
                parts.append(item.strip())
        elif isinstance(item, dict):
            itype = item.get("type")
            if itype in ("text", "input_text", "output_text"):
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
    return "\n".join(parts).strip()


def _parse_args_dict(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        s = raw_args.strip()
        if not s:
            return {}
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed
            return {"input": parsed}
        except json.JSONDecodeError:
            return {"input": _truncate(s, 1000)}
    return {}


def _build_turn_trace(
    *,
    source: str,
    session_id: str,
    turn_index: int,
    date_str: str,
    model: str,
    user_text: str,
    history_messages: list[dict[str, str]],
    answer_text: str,
    thinking_notes: list[str],
    tool_events: list[dict[str, Any]],
    latency_ms: float = 0.0,
    tokens: tuple[int, int] = (0, 0),
    cwd: str | None = None,
    has_error: bool = False,
) -> dict[str, Any]:
    """将统一抽象的单轮外部 Agent 执行记录构造成通过严格校验的 AgentLens Trace。"""
    cleaned_user = _clean_user_text(user_text)
    if not cleaned_user and user_text:
        cleaned_user = _truncate(user_text.strip(), 200)
    run_id = f"chat-{source}-{date_str}"
    conv_id = _safe_id(f"{source}-{session_id}", max_len=56)
    case_id = _safe_id(f"{source}-{session_id}-t{turn_index}", max_len=64)

    spans: list[Any] = []
    step = 0

    if thinking_notes or tool_events:
        step += 1
        intent = _truncate(cleaned_user, 160) if cleaned_user else f"{source} turn {turn_index}"
        steps = [str(ev.get("name") or "tool") for ev in tool_events]
        notes = _truncate("\n".join(thinking_notes), 1200) if thinking_notes else None
        spans.append(
            PlanSpan(
                span_id=f"s{step}",
                step=step,
                intent=intent,
                steps=steps,
                notes=notes,
            )
        )

    any_tool_failed = False
    for ev in tool_events:
        step += 1
        call_id = f"s{step}"
        spans.append(
            ToolCallSpan(
                span_id=call_id,
                step=step,
                name=str(ev.get("name") or "tool"),
                args=_parse_args_dict(ev.get("args")),
            )
        )
        if ev.get("has_output"):
            step += 1
            ok = bool(ev.get("ok", True))
            if not ok:
                any_tool_failed = True
            raw_val = ev.get("output")
            if isinstance(raw_val, str):
                raw_val = _truncate(raw_val, MAX_RAW_LEN)
            err_msg = ev.get("error")
            if not ok and not err_msg and isinstance(raw_val, str):
                err_msg = _truncate(raw_val, 300)
            spans.append(
                ObservationSpan(
                    span_id=f"s{step}",
                    step=step,
                    parent=call_id,
                    ok=ok,
                    raw=raw_val,
                    error=str(err_msg) if err_msg else None,
                )
            )

    step += 1
    spans.append(
        GenerateSpan(
            span_id=f"s{step}",
            step=step,
        )
    )

    input_msgs = list(history_messages)
    if cleaned_user:
        input_msgs.append({"role": "user", "content": _truncate(cleaned_user, MAX_TEXT_LEN)})

    status = "error" if has_error else "ok"
    capabilities = ["tool_call", "observation", "generate"]
    if thinking_notes or tool_events:
        capabilities.insert(0, "plan")

    meta: dict[str, Any] = {
        "input": input_msgs,
        "agent_source": source,
        "capabilities": capabilities,
        "attribution_mode": "external_session",
    }
    if cwd:
        meta["cwd"] = cwd
    if any_tool_failed:
        meta["tool_errors"] = True

    trace = Trace(
        schema_version=SCHEMA_VERSION,
        run_id=run_id,
        case_id=case_id,
        adapter=source,
        conversation_id=conv_id,
        turn=turn_index,
        model=model or f"{source}@unknown",
        status=status,
        answer=_truncate(answer_text, MAX_TEXT_LEN),
        spans=spans,
        tokens=TokenUsage(prompt=max(0, int(tokens[0])), completion=max(0, int(tokens[1]))),
        latency_ms=round(max(0.0, float(latency_ms)), 1),
        meta=meta,
    )
    return trace.dump()


# --------------------------------------------------------------- Claude Code


def _claude_code_files(home: Path) -> list[Path]:
    root = home / ".claude" / "projects"
    if not root.is_dir():
        return []
    files = [
        p
        for p in root.glob("*/*.jsonl")
        if p.is_file() and p.stat().st_size > 0 and not p.name.startswith("agent-")
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def parse_claude_code_session(file: Path) -> list[dict[str, Any]]:
    """解析单个 Claude Code 会话 JSONL 文件为多条 AgentLens Trace（每轮用户提问一条）。"""
    records: list[dict[str, Any]] = []
    try:
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    except OSError:
        return []

    if not records:
        return []

    session_id = str(records[0].get("sessionId") or file.stem)
    cwd = next((str(r.get("cwd")) for r in records if r.get("cwd")), None)

    traces: list[dict[str, Any]] = []
    history: list[dict[str, str]] = []
    turn_idx = 0

    cur_user: str | None = None
    cur_start_dt: datetime | None = None
    cur_end_dt: datetime | None = None
    cur_model = "claude-code"
    cur_thinking: list[str] = []
    cur_tools: list[dict[str, Any]] = []
    cur_tool_by_id: dict[str, dict[str, Any]] = {}
    cur_answers: list[str] = []
    cur_prompt_tok = 0
    cur_comp_tok = 0
    cur_has_error = False

    def _flush_turn() -> None:
        nonlocal turn_idx, cur_user, cur_start_dt, cur_end_dt, cur_thinking, cur_tools, cur_tool_by_id, cur_answers
        nonlocal cur_prompt_tok, cur_comp_tok, cur_has_error
        if cur_user is None:
            return
        answer = "\n\n".join(a for a in cur_answers if a).strip()
        if not answer and not cur_tools:
            cur_user = None
            return
        latency_ms = 0.0
        if cur_start_dt and cur_end_dt and cur_end_dt >= cur_start_dt:
            latency_ms = (cur_end_dt - cur_start_dt).total_seconds() * 1000.0
        traces.append(
            _build_turn_trace(
                source="claude-code",
                session_id=session_id,
                turn_index=turn_idx,
                date_str=_date_tag(cur_start_dt, file),
                model=cur_model,
                user_text=cur_user,
                history_messages=history[-6:],
                answer_text=answer,
                thinking_notes=cur_thinking,
                tool_events=cur_tools,
                latency_ms=latency_ms,
                tokens=(cur_prompt_tok, cur_comp_tok),
                cwd=cwd,
                has_error=cur_has_error,
            )
        )
        history.append({"role": "user", "content": _truncate(cur_user, 600)})
        if answer:
            history.append({"role": "assistant", "content": _truncate(answer, 600)})
        turn_idx += 1
        cur_user = None
        cur_start_dt = None
        cur_end_dt = None
        cur_thinking = []
        cur_tools = []
        cur_tool_by_id = {}
        cur_answers = []
        cur_prompt_tok = 0
        cur_comp_tok = 0
        cur_has_error = False

    for rec in records:
        if rec.get("isSidechain"):
            continue
        rtype = rec.get("type")
        ts = _parse_iso_ts(rec.get("timestamp"))
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}

        if rtype == "user":
            content = msg.get("content")
            # 检查是否为工具返回（tool_result）而非新一轮用户输入
            if isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content
            ):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tid = str(block.get("tool_use_id") or "")
                    target = cur_tool_by_id.get(tid)
                    raw_out = block.get("content")
                    out_text = _extract_text_blocks(raw_out) if isinstance(raw_out, list) else str(raw_out or "")
                    is_err = bool(block.get("is_error"))
                    if target is not None:
                        target["has_output"] = True
                        target["ok"] = not is_err
                        target["output"] = out_text
                        if is_err:
                            target["error"] = _truncate(out_text, 300)
                if ts:
                    cur_end_dt = ts
                continue

            text = _clean_user_text(_extract_text_blocks(content))
            if not text:
                continue
            _flush_turn()
            cur_user = text
            cur_start_dt = ts
            cur_end_dt = ts

        elif rtype == "assistant":
            if cur_user is None:
                continue
            if msg.get("model"):
                cur_model = str(msg["model"])
            if rec.get("isApiErrorMessage") or rec.get("error"):
                cur_has_error = True
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            cur_prompt_tok += int(usage.get("input_tokens") or 0)
            cur_comp_tok += int(usage.get("output_tokens") or 0)
            if ts:
                cur_end_dt = ts

            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                cur_answers.append(content.strip())
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "thinking":
                        t = block.get("thinking")
                        if isinstance(t, str) and t.strip():
                            cur_thinking.append(t.strip())
                    elif btype == "tool_use":
                        tid = str(block.get("id") or f"tc-{len(cur_tools)}")
                        ev = {
                            "id": tid,
                            "name": str(block.get("name") or "tool"),
                            "args": block.get("input") or {},
                            "has_output": False,
                            "ok": True,
                            "output": None,
                        }
                        cur_tools.append(ev)
                        cur_tool_by_id[tid] = ev
                    elif btype == "text":
                        t = block.get("text")
                        if isinstance(t, str) and t.strip():
                            cur_answers.append(t.strip())

    _flush_turn()
    return traces


# --------------------------------------------------------------- Codex CLI


def _codex_files(home: Path) -> list[Path]:
    root = home / ".codex" / "sessions"
    if not root.is_dir():
        return []
    files = [p for p in root.rglob("*.jsonl") if p.is_file() and p.stat().st_size > 0]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def parse_codex_session(file: Path) -> list[dict[str, Any]]:
    """解析单个 Codex CLI 会话 JSONL 文件为多条 AgentLens Trace。"""
    records: list[dict[str, Any]] = []
    try:
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    except OSError:
        return []

    if not records:
        return []

    session_id = file.stem
    cwd: str | None = None
    model = "codex"
    for r in records[:20]:
        if r.get("type") == "session_meta" and isinstance(r.get("payload"), dict):
            p = r["payload"]
            if p.get("id"):
                session_id = str(p["id"])
            if p.get("cwd"):
                cwd = str(p["cwd"])
            if p.get("model_provider") and model == "codex":
                model = str(p["model_provider"])
        elif r.get("type") == "turn_context" and isinstance(r.get("payload"), dict):
            if r["payload"].get("model"):
                model = str(r["payload"]["model"])
            if r["payload"].get("cwd") and not cwd:
                cwd = str(r["payload"]["cwd"])

    traces: list[dict[str, Any]] = []
    history: list[dict[str, str]] = []
    turn_idx = 0

    cur_user: str | None = None
    cur_start_dt: datetime | None = None
    cur_end_dt: datetime | None = None
    cur_duration_ms: float | None = None
    cur_thinking: list[str] = []
    cur_tools: list[dict[str, Any]] = []
    cur_tool_by_id: dict[str, dict[str, Any]] = {}
    cur_answers: list[str] = []
    cur_prompt_tok = 0
    cur_comp_tok = 0

    def _flush_turn() -> None:
        nonlocal turn_idx, cur_user, cur_start_dt, cur_end_dt, cur_duration_ms
        nonlocal cur_thinking, cur_tools, cur_tool_by_id, cur_answers, cur_prompt_tok, cur_comp_tok
        if cur_user is None:
            return
        answer = "\n\n".join(a for a in cur_answers if a).strip()
        if not answer and not cur_tools:
            cur_user = None
            return
        latency_ms = 0.0
        if cur_duration_ms is not None:
            latency_ms = float(cur_duration_ms)
        elif cur_start_dt and cur_end_dt and cur_end_dt >= cur_start_dt:
            latency_ms = (cur_end_dt - cur_start_dt).total_seconds() * 1000.0
        traces.append(
            _build_turn_trace(
                source="codex",
                session_id=session_id,
                turn_index=turn_idx,
                date_str=_date_tag(cur_start_dt, file),
                model=model,
                user_text=cur_user,
                history_messages=history[-6:],
                answer_text=answer,
                thinking_notes=cur_thinking,
                tool_events=cur_tools,
                latency_ms=latency_ms,
                tokens=(cur_prompt_tok, cur_comp_tok),
                cwd=cwd,
            )
        )
        history.append({"role": "user", "content": _truncate(cur_user, 600)})
        if answer:
            history.append({"role": "assistant", "content": _truncate(answer, 600)})
        turn_idx += 1
        cur_user = None
        cur_start_dt = None
        cur_end_dt = None
        cur_duration_ms = None
        cur_thinking = []
        cur_tools = []
        cur_tool_by_id = {}
        cur_answers = []
        cur_prompt_tok = 0
        cur_comp_tok = 0

    for rec in records:
        rtype = rec.get("type")
        ts = _parse_iso_ts(rec.get("timestamp"))
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}

        if rtype == "turn_context" and payload.get("model"):
            model = str(payload["model"])
            continue

        if rtype == "token_usage_record":
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            cur_prompt_tok += int(usage.get("input_tokens") or 0)
            cur_comp_tok += int(usage.get("output_tokens") or 0)
            continue

        if rtype == "event_msg" and payload.get("type") == "task_complete":
            if payload.get("duration_ms") is not None:
                try:
                    cur_duration_ms = float(payload["duration_ms"])
                except (TypeError, ValueError):
                    pass
            if ts:
                cur_end_dt = ts
            continue

        if rtype != "response_item":
            continue

        ptype = payload.get("type")
        if ptype == "message":
            role = payload.get("role")
            text = _extract_text_blocks(payload.get("content"))
            if role == "user":
                cleaned = _clean_user_text(text)
                if cleaned:
                    _flush_turn()
                    cur_user = cleaned
                    cur_start_dt = ts
                    cur_end_dt = ts
            elif role == "assistant" and text and cur_user is not None:
                cur_answers.append(text)
                if ts:
                    cur_end_dt = ts
        elif ptype == "reasoning" and cur_user is not None:
            summary = payload.get("summary")
            if isinstance(summary, list):
                for item in summary:
                    if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                        cur_thinking.append(item["text"].strip())
        elif ptype in ("function_call", "custom_tool_call") and cur_user is not None:
            cid = str(payload.get("call_id") or payload.get("id") or f"tc-{len(cur_tools)}")
            raw_args = payload.get("arguments") if ptype == "function_call" else payload.get("input")
            ev = {
                "id": cid,
                "name": str(payload.get("name") or "tool"),
                "args": raw_args,
                "has_output": False,
                "ok": True,
                "output": None,
            }
            cur_tools.append(ev)
            cur_tool_by_id[cid] = ev
            if ts:
                cur_end_dt = ts
        elif ptype in ("function_call_output", "custom_tool_call_output") and cur_user is not None:
            cid = str(payload.get("call_id") or "")
            out_raw = payload.get("output")
            out_text = out_raw if isinstance(out_raw, str) else json.dumps(out_raw, ensure_ascii=False)
            target = cur_tool_by_id.get(cid)
            if target is not None:
                target["has_output"] = True
                target["output"] = out_text
                # Codex 工具退出码非 0 时通常含 "Process exited with code "
                m = re.search(r"Process exited with code (\d+)", out_text)
                if m and m.group(1) != "0":
                    target["ok"] = False
                    target["error"] = f"exit code {m.group(1)}"
            if ts:
                cur_end_dt = ts

    _flush_turn()
    return traces


# --------------------------------------------------------------- Gemini CLI


def _gemini_cli_files(home: Path) -> list[Path]:
    root = home / ".gemini" / "tmp"
    if not root.is_dir():
        return []
    files = [p for p in root.glob("*/chats/session-*.json") if p.is_file() and p.stat().st_size > 0]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def parse_gemini_cli_session(file: Path) -> list[dict[str, Any]]:
    """解析单个 Gemini CLI session-*.json 文件为多条 AgentLens Trace。"""
    try:
        doc = json.loads(file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(doc, dict) or not isinstance(doc.get("messages"), list):
        return []

    session_id = str(doc.get("sessionId") or file.stem)
    traces: list[dict[str, Any]] = []
    history: list[dict[str, str]] = []
    turn_idx = 0
    cur_user: str | None = None
    cur_dt: datetime | None = None

    for msg in doc["messages"]:
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        ts = _parse_iso_ts(msg.get("timestamp"))
        if mtype == "user":
            cleaned = _clean_user_text(_extract_text_blocks(msg.get("content")))
            if cleaned:
                cur_user = cleaned
                cur_dt = ts
        elif mtype == "gemini" and cur_user:
            answer = _extract_text_blocks(msg.get("content"))
            thoughts = [
                str(t.get("description") or t.get("subject") or "").strip()
                for t in (msg.get("thoughts") or [])
                if isinstance(t, dict)
            ]
            thoughts = [t for t in thoughts if t]
            tool_events: list[dict[str, Any]] = []
            for tc in msg.get("toolCalls") or []:
                if not isinstance(tc, dict):
                    continue
                status = str(tc.get("status") or "success").lower()
                ok = status not in ("error", "failed", "cancelled")
                res = tc.get("result")
                tool_events.append(
                    {
                        "name": str(tc.get("name") or "tool"),
                        "args": tc.get("args") or {},
                        "has_output": res is not None,
                        "ok": ok,
                        "output": res if isinstance(res, str) else json.dumps(res, ensure_ascii=False),
                    }
                )
            toks = msg.get("tokens") if isinstance(msg.get("tokens"), dict) else {}
            model = str(msg.get("model") or "gemini-cli")
            latency_ms = 0.0
            if cur_dt and ts and ts >= cur_dt:
                latency_ms = (ts - cur_dt).total_seconds() * 1000.0
            traces.append(
                _build_turn_trace(
                    source="gemini-cli",
                    session_id=session_id,
                    turn_index=turn_idx,
                    date_str=_date_tag(cur_dt or ts, file),
                    model=model,
                    user_text=cur_user,
                    history_messages=history[-6:],
                    answer_text=answer,
                    thinking_notes=thoughts,
                    tool_events=tool_events,
                    latency_ms=latency_ms,
                    tokens=(int(toks.get("input") or 0), int(toks.get("output") or 0)),
                )
            )
            history.append({"role": "user", "content": _truncate(cur_user, 600)})
            if answer:
                history.append({"role": "assistant", "content": _truncate(answer, 600)})
            turn_idx += 1
            cur_user = None

    return traces


# --------------------------------------------------------------- Cursor


def _cursor_files(home: Path) -> list[Path]:
    root = home / ".cursor" / "projects"
    if not root.is_dir():
        return []
    files = [
        p
        for p in root.glob("*/agent-transcripts/*.jsonl")
        if p.is_file() and p.stat().st_size > 0
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def parse_cursor_session(file: Path) -> list[dict[str, Any]]:
    """解析单个 Cursor agent-transcripts JSONL 文件为多条 AgentLens Trace。"""
    records: list[dict[str, Any]] = []
    try:
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    except OSError:
        return []

    traces: list[dict[str, Any]] = []
    history: list[dict[str, str]] = []
    turn_idx = 0
    cur_user: str | None = None
    cur_answers: list[str] = []
    cur_tools: list[dict[str, Any]] = []
    date_str = _date_tag(None, file)

    def _flush() -> None:
        nonlocal turn_idx, cur_user, cur_answers, cur_tools
        if not cur_user:
            return
        ans = "\n\n".join(cur_answers).strip()
        if not ans and not cur_tools:
            cur_user = None
            return
        traces.append(
            _build_turn_trace(
                source="cursor",
                session_id=file.stem,
                turn_index=turn_idx,
                date_str=date_str,
                model="cursor-agent",
                user_text=cur_user,
                history_messages=history[-6:],
                answer_text=ans,
                thinking_notes=[],
                tool_events=cur_tools,
            )
        )
        history.append({"role": "user", "content": _truncate(cur_user, 600)})
        if ans:
            history.append({"role": "assistant", "content": _truncate(ans, 600)})
        turn_idx += 1
        cur_user = None
        cur_answers = []
        cur_tools = []

    for rec in records:
        role = rec.get("role") or (rec.get("message") or {}).get("role")
        content = rec.get("content") if "content" in rec else (rec.get("message") or {}).get("content")
        text = _extract_text_blocks(content)
        if role == "user":
            cleaned = _clean_user_text(text)
            if cleaned:
                _flush()
                cur_user = cleaned
        elif role == "assistant" and cur_user:
            if text:
                cur_answers.append(text)
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        cur_tools.append(
                            {
                                "name": str(block.get("name") or "tool"),
                                "args": block.get("input") or {},
                                "has_output": False,
                                "ok": True,
                            }
                        )
    _flush()
    return traces


# --------------------------------------------------------------- WorkBuddy


def _workbuddy_files(home: Path) -> list[Path]:
    root = home / ".workbuddy" / "projects"
    if not root.is_dir():
        return []
    files = [p for p in root.glob("*/*.jsonl") if p.is_file() and p.stat().st_size > 0]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def parse_workbuddy_session(file: Path) -> list[dict[str, Any]]:
    """解析单个 WorkBuddy 会话 JSONL 文件为多条 AgentLens Trace。"""
    records: list[dict[str, Any]] = []
    try:
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    except OSError:
        return []

    if not records:
        return []

    session_id = str(next((r.get("sessionId") for r in records if r.get("sessionId")), file.stem))
    cwd = next((str(r.get("cwd")) for r in records if r.get("cwd")), None)

    traces: list[dict[str, Any]] = []
    history: list[dict[str, str]] = []
    turn_idx = 0

    cur_user: str | None = None
    cur_start_dt: datetime | None = None
    cur_end_dt: datetime | None = None
    cur_model = "workbuddy"
    cur_thinking: list[str] = []
    cur_tools: list[dict[str, Any]] = []
    cur_tool_by_id: dict[str, dict[str, Any]] = {}
    cur_answers: list[str] = []

    def _flush() -> None:
        nonlocal turn_idx, cur_user, cur_start_dt, cur_end_dt, cur_thinking, cur_tools, cur_tool_by_id, cur_answers
        if cur_user is None:
            return
        ans = "\n\n".join(a for a in cur_answers if a).strip()
        if not ans and not cur_tools:
            cur_user = None
            return
        latency_ms = 0.0
        if cur_start_dt and cur_end_dt and cur_end_dt >= cur_start_dt:
            latency_ms = (cur_end_dt - cur_start_dt).total_seconds() * 1000.0
        traces.append(
            _build_turn_trace(
                source="workbuddy",
                session_id=session_id,
                turn_index=turn_idx,
                date_str=_date_tag(cur_start_dt, file),
                model=cur_model,
                user_text=cur_user,
                history_messages=history[-6:],
                answer_text=ans,
                thinking_notes=cur_thinking,
                tool_events=cur_tools,
                latency_ms=latency_ms,
                cwd=cwd,
            )
        )
        history.append({"role": "user", "content": _truncate(cur_user, 600)})
        if ans:
            history.append({"role": "assistant", "content": _truncate(ans, 600)})
        turn_idx += 1
        cur_user = None
        cur_start_dt = None
        cur_end_dt = None
        cur_thinking = []
        cur_tools = []
        cur_tool_by_id = {}
        cur_answers = []

    for rec in records:
        rtype = rec.get("type")
        ts = _parse_iso_ts(rec.get("timestamp"))
        meta = rec.get("_meta") if isinstance(rec.get("_meta"), dict) else {}
        if meta.get("model"):
            cur_model = str(meta["model"])

        if rtype == "message":
            role = rec.get("role")
            text = _extract_text_blocks(rec.get("content"))
            if role == "user":
                cleaned = _clean_user_text(text)
                if cleaned:
                    _flush()
                    cur_user = cleaned
                    cur_start_dt = ts
                    cur_end_dt = ts
            elif role == "assistant" and text and cur_user is not None:
                cur_answers.append(text)
                if ts:
                    cur_end_dt = ts
        elif rtype == "reasoning" and cur_user is not None:
            t = _extract_text_blocks(rec.get("content") or rec.get("rawContent"))
            if t:
                cur_thinking.append(t)
            if ts:
                cur_end_dt = ts
        elif rtype == "function_call" and cur_user is not None:
            cid = str(rec.get("callId") or rec.get("id") or f"tc-{len(cur_tools)}")
            ev = {
                "id": cid,
                "name": str(rec.get("name") or "tool"),
                "args": rec.get("arguments") or {},
                "has_output": False,
                "ok": True,
                "output": None,
            }
            cur_tools.append(ev)
            cur_tool_by_id[cid] = ev
            if ts:
                cur_end_dt = ts
        elif rtype == "function_call_result" and cur_user is not None:
            cid = str(rec.get("callId") or "")
            out_raw = rec.get("output")
            out_text = out_raw if isinstance(out_raw, str) else json.dumps(out_raw, ensure_ascii=False)
            status = str(rec.get("status") or "success").lower()
            ok = status not in ("error", "failed", "denied")
            target = cur_tool_by_id.get(cid)
            if target is not None:
                target["has_output"] = True
                target["ok"] = ok
                target["output"] = out_text
                if not ok:
                    target["error"] = _truncate(out_text, 300)
            if ts:
                cur_end_dt = ts

    _flush()
    return traces


# --------------------------------------------------------------- OpenCode (SQLite)


def _opencode_db_path(home: Path) -> Path | None:
    env_data = os.environ.get("OPENCODE_DATA", "").strip()
    candidates = []
    if env_data and home == Path.home().resolve():
        candidates.append(Path(env_data) / "opencode.db")
    candidates.append(home / ".local" / "share" / "opencode" / "opencode.db")
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "opencode" / "opencode.db")
    for c in candidates:
        if c.is_file() and c.stat().st_size > 0:
            return c
    return None


def _opencode_files(home: Path) -> list[Path]:
    db = _opencode_db_path(home)
    return [db] if db is not None else []


def _epoch_ms_to_dt(val: Any) -> datetime | None:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    if num > 1e12:
        num /= 1000.0
    try:
        return datetime.fromtimestamp(num, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _sqlite_readonly_uri(db_path: Path | str) -> str:
    """构造跨平台只读 SQLite file URI（正斜杠 + URI 编码）。

    Windows 路径（``C:\\Users\\...\\opencode.db``）若直接拼进 ``file:`` URI 会因反斜杠/
    空格/特殊字符导致打开失败或解析歧义，这里统一转为正斜杠并做 percent-encoding。
    """
    if os.name == "nt":
        raw = Path(db_path).resolve().as_posix()
    else:
        # 非 Windows 主机上也可能收到 Windows 形态的路径字符串（测试/远端路径），统一反斜杠
        raw = str(db_path).replace("\\", "/")
    return f"file:{quote(raw, safe='/:')}?mode=ro"


def parse_opencode_db(db_path: Path, *, limit_sessions: int = 20) -> list[dict[str, Any]]:
    """以只读方式解析 OpenCode SQLite 数据库中的最近会话。"""
    try:
        conn = sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True, timeout=2.0)
    except sqlite3.Error:
        return []

    traces: list[dict[str, Any]] = []
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"session", "message", "part"}.issubset(tables):
            return []

        sessions = conn.execute(
            "SELECT id, directory, model, time_updated FROM session ORDER BY time_updated DESC LIMIT ?",
            (max(1, int(limit_sessions)),),
        ).fetchall()

        for sid, directory, sess_model, _ in sessions:
            msgs = conn.execute(
                "SELECT id, time_created, data FROM message WHERE session_id = ? ORDER BY time_created ASC",
                (sid,),
            ).fetchall()
            parts_rows = conn.execute(
                "SELECT message_id, data FROM part WHERE session_id = ? ORDER BY time_created ASC",
                (sid,),
            ).fetchall()
            parts_by_msg: dict[str, list[dict[str, Any]]] = {}
            for mid, pdata in parts_rows:
                try:
                    pobj = json.loads(pdata)
                except json.JSONDecodeError:
                    continue
                if isinstance(pobj, dict):
                    parts_by_msg.setdefault(mid, []).append(pobj)

            history: list[dict[str, str]] = []
            turn_idx = 0
            cur_user: str | None = None
            cur_start_dt: datetime | None = None
            cur_end_dt: datetime | None = None
            cur_model = str(sess_model or "opencode")
            cur_thinking: list[str] = []
            cur_tools: list[dict[str, Any]] = []
            cur_answers: list[str] = []
            cur_prompt_tok = 0
            cur_comp_tok = 0

            def _flush() -> None:
                nonlocal turn_idx, cur_user, cur_start_dt, cur_end_dt, cur_thinking, cur_tools, cur_answers
                nonlocal cur_prompt_tok, cur_comp_tok
                if cur_user is None:
                    return
                ans = "\n\n".join(a for a in cur_answers if a).strip()
                if not ans and not cur_tools:
                    cur_user = None
                    return
                latency_ms = 0.0
                if cur_start_dt and cur_end_dt and cur_end_dt >= cur_start_dt:
                    latency_ms = (cur_end_dt - cur_start_dt).total_seconds() * 1000.0
                traces.append(
                    _build_turn_trace(
                        source="opencode",
                        session_id=str(sid),
                        turn_index=turn_idx,
                        date_str=_date_tag(cur_start_dt, db_path),
                        model=cur_model,
                        user_text=cur_user,
                        history_messages=history[-6:],
                        answer_text=ans,
                        thinking_notes=cur_thinking,
                        tool_events=cur_tools,
                        latency_ms=latency_ms,
                        tokens=(cur_prompt_tok, cur_comp_tok),
                        cwd=str(directory) if directory else None,
                    )
                )
                history.append({"role": "user", "content": _truncate(cur_user, 600)})
                if ans:
                    history.append({"role": "assistant", "content": _truncate(ans, 600)})
                turn_idx += 1
                cur_user = None
                cur_start_dt = None
                cur_end_dt = None
                cur_thinking = []
                cur_tools = []
                cur_answers = []
                cur_prompt_tok = 0
                cur_comp_tok = 0

            for mid, t_created, mdata in msgs:
                try:
                    mobj = json.loads(mdata)
                except json.JSONDecodeError:
                    continue
                if not isinstance(mobj, dict):
                    continue
                role = mobj.get("role")
                mparts = parts_by_msg.get(mid, [])
                dt = _epoch_ms_to_dt((mobj.get("time") or {}).get("created") or t_created)
                dt_end = _epoch_ms_to_dt((mobj.get("time") or {}).get("completed")) or dt

                if role == "user":
                    texts = [
                        str(p.get("text") or "").strip()
                        for p in mparts
                        if p.get("type") == "text" and str(p.get("text") or "").strip()
                    ]
                    utext = _clean_user_text("\n".join(texts).strip())
                    if not utext:
                        continue
                    _flush()
                    cur_user = utext
                    cur_start_dt = dt
                    cur_end_dt = dt
                elif role == "assistant" and cur_user is not None:
                    if mobj.get("modelID"):
                        cur_model = str(mobj["modelID"])
                    toks = mobj.get("tokens") if isinstance(mobj.get("tokens"), dict) else {}
                    cur_prompt_tok += int(toks.get("input") or 0)
                    cur_comp_tok += int(toks.get("output") or 0)
                    if dt_end:
                        cur_end_dt = dt_end
                    for p in mparts:
                        ptype = p.get("type")
                        if ptype == "text":
                            t = str(p.get("text") or "").strip()
                            if t:
                                cur_answers.append(t)
                        elif ptype == "reasoning":
                            t = str(p.get("text") or "").strip()
                            if t:
                                cur_thinking.append(t)
                        elif ptype == "tool":
                            state = p.get("state") if isinstance(p.get("state"), dict) else {}
                            st = str(state.get("status") or "completed").lower()
                            ok = st not in ("error", "failed")
                            out = state.get("output") if "output" in state else state.get("error")
                            cur_tools.append(
                                {
                                    "name": str(p.get("tool") or "tool"),
                                    "args": state.get("input") or {},
                                    "has_output": out is not None or st in ("completed", "error", "failed"),
                                    "ok": ok,
                                    "output": out if isinstance(out, str) else json.dumps(out, ensure_ascii=False),
                                    "error": str(state.get("error")) if state.get("error") else None,
                                }
                            )
            _flush()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return traces


# --------------------------------------------------------------- DeepSeek Harness (DSH)


def _dsh_files(home: Path) -> list[Path]:
    root = home / ".dsh" / "sessions"
    if not root.is_dir():
        return []
    files = [
        p
        for p in root.rglob("session.v*.jsonl*")
        if p.is_file()
        and p.stat().st_size > 0
        and (p.name.endswith(".jsonl") or p.name.endswith(".jsonl.zstd"))
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def _read_dsh_events(file: Path) -> list[dict[str, Any]]:
    raw_text = ""
    if file.name.endswith(".zstd"):
        zstdcat = shutil.which("zstdcat") or shutil.which("zstd")
        if not zstdcat:
            return []
        # 兼容 Windows 的 zstdcat.exe；先统一分隔符，保证非 Windows 主机收到反斜杠路径也能判断
        zstd_name = Path(str(zstdcat).replace("\\", "/")).stem.lower()
        cmd = [zstdcat, str(file)] if zstd_name == "zstdcat" else [zstdcat, "-dc", str(file)]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            if proc.returncode != 0:
                return []
            raw_text = proc.stdout
        except (OSError, subprocess.SubprocessError):
            return []
    else:
        try:
            raw_text = file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []

    events: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def parse_dsh_session(file: Path) -> list[dict[str, Any]]:
    """解析 DeepSeek Harness (DSH) 会话日志为标准 AgentLens Trace。"""
    events = _read_dsh_events(file)
    if not events:
        return []

    session_id = file.parent.name or file.stem
    cwd: str | None = None
    model = "deepseek-harness"
    for ev in events[:10]:
        if ev.get("sessionId"):
            session_id = str(ev["sessionId"])
        if ev.get("cwd") and not cwd:
            cwd = str(ev["cwd"])
        if ev.get("model"):
            model = str(ev["model"])

    traces: list[dict[str, Any]] = []
    history: list[dict[str, str]] = []
    turn_idx = 0

    cur_user: str | None = None
    cur_start_dt: datetime | None = None
    cur_end_dt: datetime | None = None
    cur_thinking: list[str] = []
    cur_tools: list[dict[str, Any]] = []
    cur_tool_by_id: dict[str, dict[str, Any]] = {}
    cur_answers: list[str] = []

    def _flush() -> None:
        nonlocal turn_idx, cur_user, cur_start_dt, cur_end_dt, cur_thinking, cur_tools, cur_tool_by_id, cur_answers
        if cur_user is None:
            return
        ans = "\n\n".join(a for a in cur_answers if a).strip()
        if not ans and not cur_tools:
            cur_user = None
            return
        latency_ms = 0.0
        if cur_start_dt and cur_end_dt and cur_end_dt >= cur_start_dt:
            latency_ms = (cur_end_dt - cur_start_dt).total_seconds() * 1000.0
        traces.append(
            _build_turn_trace(
                source="dsh",
                session_id=session_id,
                turn_index=turn_idx,
                date_str=_date_tag(cur_start_dt, file),
                model=model,
                user_text=cur_user,
                history_messages=history[-6:],
                answer_text=ans,
                thinking_notes=cur_thinking,
                tool_events=cur_tools,
                latency_ms=latency_ms,
                cwd=cwd,
            )
        )
        history.append({"role": "user", "content": _truncate(cur_user, 600)})
        if ans:
            history.append({"role": "assistant", "content": _truncate(ans, 600)})
        turn_idx += 1
        cur_user = None
        cur_start_dt = None
        cur_end_dt = None
        cur_thinking = []
        cur_tools = []
        cur_tool_by_id = {}
        cur_answers = []

    for ev in events:
        etype = ev.get("type")
        ts = _parse_iso_ts(ev.get("timestamp") or ev.get("ts") or ev.get("time"))
        data = ev.get("data") if isinstance(ev.get("data"), dict) else ev

        if etype == "request/context":
            if data.get("model"):
                model = str(data["model"])
            continue

        if etype == "user/message":
            # DSH 会注入 runtime/system 类型的 user/message（如时间戳、skill 列表），只采真正的用户提问
            src = data.get("source")
            if isinstance(src, dict):
                kind = src.get("kind")
                if kind and kind != "user":
                    continue
            elif isinstance(src, str) and src and src != "user":
                continue
            text = _clean_user_text(_extract_text_blocks(data.get("content") or data.get("text")))
            if text:
                _flush()
                cur_user = text
                cur_start_dt = ts
                cur_end_dt = ts
        elif etype == "todo/write" and cur_user is not None:
            items = data.get("todos") or data.get("items") or []
            if isinstance(items, list):
                notes = [str(it.get("content") or it) for it in items if it]
                if notes:
                    cur_thinking.append("; ".join(notes))
        elif etype == "tool/call" and cur_user is not None:
            cid = str(data.get("callId") or data.get("toolCallId") or data.get("id") or f"tc-{len(cur_tools)}")
            t_ev = {
                "id": cid,
                "name": str(data.get("name") or data.get("tool") or "tool"),
                "args": data.get("args") or data.get("arguments") or data.get("input") or {},
                "has_output": False,
                "ok": True,
                "output": None,
            }
            cur_tools.append(t_ev)
            cur_tool_by_id[cid] = t_ev
            if ts:
                cur_end_dt = ts
        elif etype == "tool/result" and cur_user is not None:
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            cid = str(msg.get("toolCallId") or data.get("callId") or data.get("id") or "")
            is_err = bool(msg.get("isError") or data.get("isError") or data.get("error"))
            if msg and "content" in msg:
                out_text = _extract_text_blocks(msg.get("content"))
            else:
                out = data.get("output") if "output" in data else data.get("content")
                out_text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            target = cur_tool_by_id.get(cid)
            if target is not None:
                target["has_output"] = True
                target["ok"] = not is_err
                target["output"] = out_text
                if is_err:
                    target["error"] = str(data.get("error") or _truncate(out_text, 300))
            if ts:
                cur_end_dt = ts
        elif etype == "assistant/message" and cur_user is not None:
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            blocks = msg.get("content") if isinstance(msg.get("content"), list) else data.get("content")
            if isinstance(blocks, list):
                for b in blocks:
                    if not isinstance(b, dict):
                        continue
                    btype = b.get("type")
                    if btype == "reasoning":
                        rt = str(b.get("text") or "").strip()
                        if rt:
                            cur_thinking.append(rt)
                    elif btype == "text":
                        tt = str(b.get("text") or "").strip()
                        if tt:
                            cur_answers.append(tt)
            else:
                text = _extract_text_blocks(blocks or data.get("text"))
                if text:
                    cur_answers.append(text)
            if data.get("model"):
                model = str(data["model"])
            if ts:
                cur_end_dt = ts

    _flush()
    return traces


_SOURCE_FINDERS: dict[str, Callable[[Path], list[Path]]] = {
    "claude-code": _claude_code_files,
    "codex": _codex_files,
    "workbuddy": _workbuddy_files,
    "opencode": _opencode_files,
    "dsh": _dsh_files,
    "gemini-cli": _gemini_cli_files,
    "cursor": _cursor_files,
}

_SOURCE_PARSERS: dict[str, Callable[[Path], list[dict[str, Any]]]] = {
    "claude-code": parse_claude_code_session,
    "codex": parse_codex_session,
    "workbuddy": parse_workbuddy_session,
    "opencode": parse_opencode_db,
    "dsh": parse_dsh_session,
    "gemini-cli": parse_gemini_cli_session,
    "cursor": parse_cursor_session,
}


# ------------------------------------------------- 通用 JSONL preset (generic-jsonl)


def _generic_record_text(value: Any) -> str:
    """从字符串 / 块列表 / 嵌套消息字典中尽力提取纯文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return _extract_text_blocks(value)
    if isinstance(value, dict):
        for key in ("content", "text", "message"):
            if key in value:
                return _generic_record_text(value[key])
        return ""
    return str(value).strip()


def _generic_record_ts(rec: dict[str, Any]) -> datetime | None:
    raw: Any = rec.get("timestamp")
    if raw is None:
        raw = rec.get("ts")
    if raw is None:
        raw = rec.get("time")
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return _epoch_ms_to_dt(raw)
    return _parse_iso_ts(str(raw))


def _generic_thinking_notes(rec: dict[str, Any]) -> list[str]:
    raw = rec.get("thinking")
    if raw is None:
        raw = rec.get("reasoning")
    if isinstance(raw, str):
        txt = raw.strip()
        return [txt] if txt else []
    if isinstance(raw, list):
        notes: list[str] = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                notes.append(item.strip())
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content") or item.get("description")
                if isinstance(txt, str) and txt.strip():
                    notes.append(txt.strip())
        return notes
    return []


def _generic_tool_events(rec: dict[str, Any], content: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    raw_tools = rec.get("tool_calls")
    if raw_tools is None:
        raw_tools = rec.get("toolCalls")
    if raw_tools is None:
        raw_tools = rec.get("tools")
    if isinstance(raw_tools, list):
        for tc in raw_tools:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(tc.get("name") or fn.get("name") or "tool")
            if "args" in tc:
                args = tc.get("args")
            elif "arguments" in fn:
                args = fn.get("arguments")
            else:
                args = tc.get("arguments")
            output: Any = None
            has_output = False
            for key in ("output", "result", "observation"):
                if key in tc and tc.get(key) is not None:
                    output = tc.get(key)
                    has_output = True
                    break
            status = str(tc.get("status") or "").strip().lower()
            ok_val = tc.get("ok")
            if ok_val is None:
                ok_val = status not in ("error", "failed", "failure", "cancelled")
            events.append(
                {
                    "name": name,
                    "args": args if isinstance(args, dict) else (args or {}),
                    "has_output": has_output,
                    "ok": bool(ok_val),
                    "output": output,
                }
            )
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("tool_use", "tool_call"):
                events.append(
                    {
                        "name": str(block.get("name") or "tool"),
                        "args": block.get("input") or block.get("args") or {},
                        "has_output": False,
                        "ok": True,
                    }
                )
    return events


def parse_generic_jsonl_session(file: Path) -> list[dict[str, Any]]:
    """解析通用逐行 JSON 会话日志为多条 AgentLens Trace（每个用户提问一轮）。

    每行一条 JSON 记录，兼容以下形态（可混用）：

    - ``{"role": "user"|"assistant", "content"|"text": ...}``
    - ``{"user": ...}`` / ``{"assistant": ...}``（纯键，单行可同时带 user+assistant）
    - 助手记录可携带 ``tool_calls`` / ``tools``：
      ``[{"name","args","output","ok"}]`` 或 ``content`` 中的 ``tool_use`` 块
    - 可选 ``thinking`` / ``reasoning``、``model``、``timestamp`` / ``ts``、
      ``session_id`` / ``sessionId``、``cwd``
    """
    records: list[dict[str, Any]] = []
    try:
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    except OSError:
        return []
    if not records:
        return []

    session_id = ""
    cwd: str | None = None
    default_model = "generic-jsonl"
    for rec in records:
        if not session_id:
            for key in (
                "session_id",
                "sessionId",
                "conversation_id",
                "conversationId",
                "session",
            ):
                val = rec.get(key)
                if isinstance(val, str) and val.strip():
                    session_id = val.strip()
                    break
        if cwd is None:
            for key in ("cwd", "working_directory", "directory"):
                val = rec.get(key)
                if isinstance(val, str) and val.strip():
                    cwd = val.strip()
                    break
        if rec.get("model"):
            default_model = str(rec["model"])
    if not session_id:
        session_id = file.stem

    traces: list[dict[str, Any]] = []
    history: list[dict[str, str]] = []
    turn_idx = 0
    cur_user: str | None = None
    cur_dt: datetime | None = None
    cur_end_dt: datetime | None = None
    cur_model = default_model
    cur_thinking: list[str] = []
    cur_tools: list[dict[str, Any]] = []
    cur_answers: list[str] = []
    cur_has_error = False

    def _reset() -> None:
        nonlocal cur_user, cur_dt, cur_end_dt, cur_model, cur_thinking, cur_tools, cur_answers, cur_has_error
        cur_user = None
        cur_dt = None
        cur_end_dt = None
        cur_model = default_model
        cur_thinking = []
        cur_tools = []
        cur_answers = []
        cur_has_error = False

    def _flush() -> None:
        nonlocal turn_idx
        if cur_user is None:
            return
        answer = "\n\n".join(a for a in cur_answers if a).strip()
        if not answer and not cur_tools:
            _reset()
            return
        latency_ms = 0.0
        if cur_dt and cur_end_dt and cur_end_dt >= cur_dt:
            latency_ms = (cur_end_dt - cur_dt).total_seconds() * 1000.0
        traces.append(
            _build_turn_trace(
                source="generic-jsonl",
                session_id=session_id,
                turn_index=turn_idx,
                date_str=_date_tag(cur_dt, file),
                model=cur_model,
                user_text=cur_user,
                history_messages=history[-6:],
                answer_text=answer,
                thinking_notes=list(cur_thinking),
                tool_events=list(cur_tools),
                latency_ms=latency_ms,
                tokens=(0, 0),
                cwd=cwd,
                has_error=cur_has_error,
            )
        )
        history.append({"role": "user", "content": _truncate(cur_user, 600)})
        if answer:
            history.append({"role": "assistant", "content": _truncate(answer, 600)})
        turn_idx += 1
        _reset()

    for rec in records:
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        role = str(rec.get("role") or msg.get("role") or rec.get("type") or "").strip().lower()
        ts = _generic_record_ts(rec)
        content = rec.get("content") if "content" in rec else msg.get("content")
        if content is None and "text" in rec:
            content = rec.get("text")

        # 用户输入：纯 user 键优先，其次 role=user
        user_text: str | None = None
        if "user" in rec:
            user_text = _generic_record_text(rec.get("user"))
        elif role in ("user", "human", "input"):
            user_text = _generic_record_text(content)
        if user_text is not None and user_text.strip():
            cleaned = _clean_user_text(user_text)
            if cleaned:
                if cur_user is not None:
                    _flush()
                cur_user = cleaned
                cur_dt = ts
                cur_end_dt = None
                cur_model = default_model
                cur_thinking = []
                cur_tools = []
                cur_answers = []
                cur_has_error = False

        # 助手输出：纯 assistant 键优先，其次 role=assistant
        asst_present = False
        asst_text = ""
        if "assistant" in rec:
            asst_present = True
            asst_text = _generic_record_text(rec.get("assistant"))
        elif role in ("assistant", "ai", "model", "output", "completion"):
            asst_present = True
            asst_text = _generic_record_text(content)
        if asst_present and cur_user is not None:
            if asst_text:
                cur_answers.append(asst_text)
            tool_events = _generic_tool_events(rec, content)
            cur_tools.extend(tool_events)
            cur_thinking.extend(_generic_thinking_notes(rec))
            if rec.get("model"):
                cur_model = str(rec["model"])
            if asst_text or tool_events:
                if ts is not None:
                    cur_end_dt = ts
                if cur_dt is None:
                    cur_dt = ts
            if rec.get("error") or str(rec.get("status") or "").strip().lower() in (
                "error",
                "failed",
                "failure",
            ):
                cur_has_error = True
    _flush()
    return traces


PRESET_PARSERS: dict[str, Callable[..., list[dict[str, Any]]]] = {
    "claude-code": parse_claude_code_session,
    "codex": parse_codex_session,
    "workbuddy": parse_workbuddy_session,
    "opencode": parse_opencode_db,
    "dsh": parse_dsh_session,
    "gemini-cli": parse_gemini_cli_session,
    "cursor": parse_cursor_session,
    "generic-jsonl": parse_generic_jsonl_session,
}


@dataclass(frozen=True)
class SourceEntry:
    """运行时源表条目：内置源或自定义智能体实例。"""

    id: str
    kind: str  # "builtin" | "custom"
    preset: str
    name: str
    finder: Callable[..., list[Path]]
    parser: Callable[..., list[dict[str, Any]]]
    paths: tuple[str, ...] = ()
    supports_hook: bool = False
    description: str = ""
    custom_agent: Any = None


def _builtin_default_paths(source_id: str, home_dir: Path) -> list[str]:
    mapping: dict[str, Path] = {
        "claude-code": home_dir / ".claude" / "projects",
        "codex": home_dir / ".codex" / "sessions",
        "workbuddy": home_dir / ".workbuddy" / "projects",
        "opencode": home_dir / ".local" / "share" / "opencode" / "opencode.db",
        "dsh": home_dir / ".dsh" / "sessions",
        "gemini-cli": home_dir / ".gemini" / "tmp",
        "cursor": home_dir / ".cursor" / "projects",
    }
    if source_id == "opencode":
        try:
            db = _opencode_db_path(home_dir)
        except OSError:
            db = None
        if db is not None:
            return [str(db)]
    target = mapping.get(source_id)
    return [str(target)] if target is not None else []


def _custom_source_entry(agent: Any, parser: Callable[..., list[dict[str, Any]]]) -> SourceEntry:
    preset = str(getattr(agent, "preset", "") or "")
    paths = tuple(str(p) for p in (getattr(agent, "paths", None) or []))

    def _finder(_home: Path | None = None, _agent: Any = agent) -> list[Path]:
        from agentlens.probe.custom import find_agent_files

        return find_agent_files(_agent)[0]

    description = f"custom · {preset} · " + (", ".join(paths) if paths else "(no paths)")
    return SourceEntry(
        id=str(agent.id),
        kind="custom",
        preset=preset,
        name=str(getattr(agent, "name", "") or agent.id),
        finder=_finder,
        parser=parser,
        paths=paths,
        supports_hook=preset == "claude-code",
        description=description,
        custom_agent=agent,
    )


def build_source_table(
    home: Path | str | None = None,
    custom_agents: list[Any] | None = None,
) -> dict[str, SourceEntry]:
    """构建运行时源表：内置 7 源（实时候选 ``_SOURCE_FINDERS``/``_SOURCE_PARSERS``）+ 自定义实例。

    自定义实例只按自身 ``paths + glob`` 查找，不叠加内置默认路径；同 id 重复或与内置冲突时忽略后者。
    """
    home_dir = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    table: dict[str, SourceEntry] = {}
    for sid in SOURCE_ORDER:
        spec = SOURCE_SPECS[sid]
        table[sid] = SourceEntry(
            id=sid,
            kind="builtin",
            preset=sid,
            name=spec.name,
            finder=_SOURCE_FINDERS[sid],
            parser=_SOURCE_PARSERS[sid],
            paths=tuple(_builtin_default_paths(sid, home_dir)),
            supports_hook=spec.supports_hook,
            description=spec.description,
        )
    for agent in custom_agents or []:
        agent_id = str(getattr(agent, "id", "") or "")
        if not agent_id or agent_id in table:
            continue
        preset = str(getattr(agent, "preset", "") or "")
        parser = PRESET_PARSERS.get(preset)
        if parser is None:
            continue
        table[agent_id] = _custom_source_entry(agent, parser)
    return table


def rewrite_trace_source(
    trace: dict[str, Any],
    *,
    source_id: str,
    preset: str | None = None,
) -> dict[str, Any]:
    """把某 preset 解析出的 trace 重写为自定义源命名空间（adapter/run_id/case_id/conversation_id）。"""
    if not isinstance(trace, dict):
        return trace
    out = dict(trace)
    out["adapter"] = source_id
    run_id = str(out.get("run_id") or "")
    if run_id:
        if preset and run_id.startswith(f"chat-{preset}-"):
            out["run_id"] = f"chat-{source_id}-" + run_id[len(f"chat-{preset}-") :]
        elif run_id.startswith("chat-") and not run_id.startswith(f"chat-{source_id}-"):
            out["run_id"] = f"chat-{source_id}-" + run_id[len("chat-") :]
    conv = str(out.get("conversation_id") or "")
    if conv and not conv.startswith(f"{source_id}-"):
        out["conversation_id"] = _safe_id(f"{source_id}-{conv}", 56)
    cid = str(out.get("case_id") or "")
    if cid and not cid.startswith(f"{source_id}-"):
        out["case_id"] = _safe_id(f"{source_id}-{cid}", 64)
    meta = out.get("meta")
    if isinstance(meta, dict):
        meta = dict(meta)
        meta["agent_source"] = source_id
        out["meta"] = meta
    return out


# ------------------------------------------------------- 增量去重落盘 & 通用推送


def live_chats_dir(root: Path) -> Path:
    return Path(root).resolve() / "recordings" / "live_chats"


_SERVER_ALERT_META_KEYS = ("sensitive_redacted", "matched_keywords", "alert_ids")


def _trace_merge_equal(stored: dict[str, Any], incoming: dict[str, Any]) -> bool:
    """判断重解析的 trace 与已存 trace 是否内容等价（忽略服务端写入的告警装饰字段）。

    扫描策略后会往 meta 写入 sensitive_redacted / matched_keywords / alert_ids；
    下次解析源文件得到的是不带这些装饰的原始 trace，不能因此把历史轮次判为“更新”
    并重新送进护栏。
    """
    if stored == incoming:
        return True
    stored_body = {k: v for k, v in stored.items() if k != "meta"}
    incoming_body = {k: v for k, v in incoming.items() if k != "meta"}
    if stored_body != incoming_body:
        return False
    stored_meta = stored.get("meta") if isinstance(stored.get("meta"), dict) else {}
    incoming_meta = incoming.get("meta") if isinstance(incoming.get("meta"), dict) else {}
    stored_clean = {k: v for k, v in stored_meta.items() if k not in _SERVER_ALERT_META_KEYS}
    incoming_clean = {k: v for k, v in incoming_meta.items() if k not in _SERVER_ALERT_META_KEYS}
    return stored_clean == incoming_clean


def _merge_traces_to_file(
    file: Path,
    traces: list[dict[str, Any]],
    *,
    fresh_ids: set[str] | None = None,
) -> tuple[int, int]:
    """按 case_id 幂等合并 Trace 到 JSONL 文件，返回 (added, updated)。

    传入 ``fresh_ids`` 时，把本次新增或内容发生变化的 trace case_id 收集进去；
    调用方据此只护栏新轮次，不追溯历史会话。
    """
    existing: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    if file.is_file():
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            cid = str(obj.get("case_id") or "")
            if cid:
                if cid not in existing:
                    order.append(cid)
                existing[cid] = obj

    added = 0
    updated = 0
    for t in traces:
        cid = str(t["case_id"])
        if cid not in existing:
            order.append(cid)
            existing[cid] = t
            added += 1
            if fresh_ids is not None:
                fresh_ids.add(cid)
        elif not _trace_merge_equal(existing[cid], t):
            existing[cid] = t
            updated += 1
            if fresh_ids is not None:
                fresh_ids.add(cid)

    if added or updated or not file.is_file():
        file.parent.mkdir(parents=True, exist_ok=True)
        tmp = file.with_name(f".{file.name}.tmp")
        tmp.write_text(
            "\n".join(json.dumps(existing[cid], ensure_ascii=False) for cid in order) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, file)
    return added, updated


def sync_sessions(
    *,
    root: Path,
    source: str = "all",
    limit_sessions: int = 20,
    home: Path | None = None,
) -> dict[str, Any]:
    """扫描并增量同步本地主流外部 Agent 对话到 <root>/recordings/live_chats/。"""
    if source != "all" and source not in SOURCE_SPECS:
        raise ValueError(f"不支持的采集源：{source!r}（支持：all, {', '.join(SOURCE_ORDER)}）")
    home_dir = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    out_dir = live_chats_dir(root)
    targets = list(SOURCE_ORDER) if source == "all" else [source]

    per_source: dict[str, dict[str, Any]] = {}
    total_added = 0
    total_updated = 0
    total_turns = 0
    touched_runs: list[str] = []
    fresh_traces: dict[str, list[str]] = {}

    for sid in targets:
        files = _SOURCE_FINDERS[sid](home_dir)[: max(1, int(limit_sessions))]
        parser = _SOURCE_PARSERS[sid]
        by_run: dict[str, list[dict[str, Any]]] = {}
        parsed_turns = 0
        for f in files:
            parsed = (
                parse_opencode_db(f, limit_sessions=limit_sessions)
                if sid == "opencode"
                else parser(f)
            )
            for trace in parsed:
                by_run.setdefault(trace["run_id"], []).append(trace)
                parsed_turns += 1

        s_added = 0
        s_updated = 0
        s_runs: list[str] = []
        for run_id, bucket in sorted(by_run.items(), reverse=True):
            stem = run_id.removeprefix("chat-")
            run_fresh: set[str] = set()
            a, u = _merge_traces_to_file(
                out_dir / f"{stem}.jsonl", bucket, fresh_ids=run_fresh
            )
            if run_fresh:
                fresh_traces[run_id] = sorted(run_fresh)
            s_added += a
            s_updated += u
            s_runs.append(run_id)
            if run_id not in touched_runs:
                touched_runs.append(run_id)

        per_source[sid] = {
            "sessions_scanned": len(files),
            "turns_parsed": parsed_turns,
            "added": s_added,
            "updated": s_updated,
            "runs": s_runs,
        }
        total_added += s_added
        total_updated += s_updated
        total_turns += parsed_turns

    touched_runs.sort(reverse=True)
    return {
        "ok": True,
        "out_dir": str(out_dir),
        "total_turns": total_turns,
        "added": total_added,
        "updated": total_updated,
        "latest_run_id": touched_runs[0] if touched_runs else None,
        "runs": touched_runs,
        "fresh_traces": fresh_traces,
        "sources": per_source,
    }


def ingest_external_turn(
    payload: dict[str, Any],
    *,
    root: Path,
) -> dict[str, Any]:
    """接收任意外部 Agent 实时 POST 上报的单轮对话（简洁格式或标准 Trace），落盘到 live_chats/。"""
    if not isinstance(payload, dict):
        raise ValueError("上报负载必须是 JSON 对象")

    out_dir = live_chats_dir(root)

    # 若调用方直接发了完整 AgentLens Trace
    if "schema_version" in payload and "spans" in payload and "case_id" in payload:
        trace_obj = Trace.model_validate(payload)
        run_id = trace_obj.run_id
        if not run_id.startswith("chat-"):
            run_id = f"chat-{_safe_id(trace_obj.adapter, 24)}-{datetime.now().strftime('%Y%m%d')}"
            trace_obj = trace_obj.model_copy(update={"run_id": run_id})
        dumped = trace_obj.dump()
    else:
        agent = _safe_id(str(payload.get("agent") or payload.get("source") or "external"), 24)
        session_id = str(payload.get("session_id") or payload.get("conversation_id") or datetime.now().strftime("%H%M%S"))
        turn = int(payload.get("turn") or 0)
        user_text = str(payload.get("user") or payload.get("prompt") or payload.get("input") or "").strip()
        answer_text = str(payload.get("answer") or payload.get("output") or payload.get("assistant") or "").strip()
        if not user_text and not answer_text:
            raise ValueError("至少需要提供 user（用户输入）或 answer（助手回答）字段")
        model = str(payload.get("model") or f"{agent}@live")
        latency_ms = float(payload.get("latency_ms") or 0.0)
        status_raw = str(payload.get("status") or "ok").lower()
        has_error = status_raw not in ("ok", "success")
        thinking_raw = payload.get("thinking") or payload.get("plan")
        thinking_notes = (
            [str(x) for x in thinking_raw if str(x).strip()]
            if isinstance(thinking_raw, list)
            else ([str(thinking_raw)] if thinking_raw else [])
        )
        raw_tools = payload.get("tool_calls") or payload.get("tools") or []
        tool_events: list[dict[str, Any]] = []
        if isinstance(raw_tools, list):
            for tc in raw_tools:
                if not isinstance(tc, dict):
                    continue
                has_out = "output" in tc or "result" in tc or "error" in tc
                out_val = tc.get("output") if "output" in tc else tc.get("result")
                tool_events.append(
                    {
                        "name": str(tc.get("name") or "tool"),
                        "args": tc.get("args") or tc.get("arguments") or tc.get("input") or {},
                        "has_output": has_out,
                        "ok": bool(tc.get("ok", not bool(tc.get("error")))),
                        "output": out_val,
                        "error": tc.get("error"),
                    }
                )
        toks_raw = payload.get("tokens") if isinstance(payload.get("tokens"), dict) else {}
        tokens = (int(toks_raw.get("prompt") or 0), int(toks_raw.get("completion") or 0))
        date_str = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d")
        dumped = _build_turn_trace(
            source=agent,
            session_id=session_id,
            turn_index=turn,
            date_str=date_str,
            model=model,
            user_text=user_text,
            history_messages=[],
            answer_text=answer_text,
            thinking_notes=thinking_notes,
            tool_events=tool_events,
            latency_ms=latency_ms,
            tokens=tokens,
            cwd=str(payload["cwd"]) if payload.get("cwd") else None,
            has_error=has_error,
        )

    stem = dumped["run_id"].removeprefix("chat-")
    added, updated = _merge_traces_to_file(out_dir / f"{stem}.jsonl", [dumped])
    return {
        "ok": True,
        "run_id": dumped["run_id"],
        "case_id": dumped["case_id"],
        "added": added,
        "updated": updated,
    }


# ------------------------------------------------------- Claude Code 实时 Hook


def _claude_settings_path(home: Path) -> Path:
    return home / ".claude" / "settings.json"


def _is_claude_hook_installed(home: Path) -> bool:
    p = _claude_settings_path(home)
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    hooks = (data.get("hooks") or {}).get("Stop") if isinstance(data, dict) else None
    if not isinstance(hooks, list):
        return False
    return any(HOOK_MARKER in json.dumps(item, ensure_ascii=False) for item in hooks)


def install_claude_code_hook(
    *,
    sync_url: str = "http://127.0.0.1:8765/api/ingest/sync",
    home: Path | None = None,
) -> dict[str, Any]:
    """在 ~/.claude/settings.json 的 Stop Hook 中安装非阻塞自动同步命令。"""
    home_dir = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    p = _claude_settings_path(home_dir)
    data: dict[str, Any] = {}
    if p.is_file():
        raw = p.read_text(encoding="utf-8")
        if raw.strip():
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"{p} 不是 JSON 对象，已中止写入")
            data = parsed

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{p} 的 hooks 字段不是对象")
    stop_list = hooks.setdefault("Stop", [])
    if not isinstance(stop_list, list):
        raise ValueError(f"{p} 的 hooks.Stop 字段不是数组")

    # 先清理旧的 AgentLens Hook，保证幂等
    stop_list[:] = [
        item for item in stop_list if HOOK_MARKER not in json.dumps(item, ensure_ascii=False)
    ]
    # 异步静默触发增量同步：绝不阻塞 Claude Code 交互
    cmd = (
        f"({HOOK_MARKER}=1 curl -sS -m 3 -X POST {sync_url} "
        f"-H 'Content-Type: application/json' -H 'X-AgentLens-Hook: 1' "
        f"-d '{{\"source\":\"claude-code\",\"limit\":5}}' >/dev/null 2>&1 &)"
    )
    stop_list.append(
        {
            "matcher": "",
            "hooks": [
                {
                    "type": "command",
                    "command": cmd,
                }
            ],
        }
    )
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.agentlens.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return {
        "ok": True,
        "enabled": True,
        "settings_path": str(p),
        "sync_url": sync_url,
    }


def uninstall_claude_code_hook(*, home: Path | None = None) -> dict[str, Any]:
    """从 ~/.claude/settings.json 中移除 AgentLens 实时同步 Hook，保留其他配置。"""
    home_dir = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    p = _claude_settings_path(home_dir)
    if not p.is_file():
        return {"ok": True, "enabled": False, "removed": False, "settings_path": str(p)}
    raw = p.read_text(encoding="utf-8")
    if not raw.strip():
        return {"ok": True, "enabled": False, "removed": False, "settings_path": str(p)}
    data = json.loads(raw)
    hooks = data.get("hooks") if isinstance(data, dict) else None
    stop_list = hooks.get("Stop") if isinstance(hooks, dict) else None
    if not isinstance(stop_list, list):
        return {"ok": True, "enabled": False, "removed": False, "settings_path": str(p)}
    before = len(stop_list)
    stop_list[:] = [
        item for item in stop_list if HOOK_MARKER not in json.dumps(item, ensure_ascii=False)
    ]
    removed = len(stop_list) < before
    if removed:
        tmp = p.with_name(f".{p.name}.agentlens.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)
    return {"ok": True, "enabled": False, "removed": removed, "settings_path": str(p)}


def _synced_live_stats(source_id: str, out_dir: Path) -> tuple[int, int]:
    """统计 live_chats/ 中该源已落盘的 runs 数与 turns 数。"""
    synced_files = sorted(out_dir.glob(f"{source_id}-*.jsonl")) if out_dir.is_dir() else []
    synced_turns = 0
    for sf in synced_files:
        try:
            synced_turns += sum(
                1 for ln in sf.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()
            )
        except OSError:
            pass
    return len(synced_files), synced_turns


def detect_session_sources(
    root: Path,
    home: Path | None = None,
    custom_agents: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """探测本机内置 7 源与自定义被控智能体的会话日志目录及同步状态。

    返回项在原有字段上统一追加 ``custom`` / ``preset`` / ``paths`` / ``errors``；
    自定义项的自定义检测失败以错误码区分（``path_not_found`` / ``permission_denied`` /
    ``no_files`` / ``disabled``），不静默。
    """
    home_dir = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    out_dir = live_chats_dir(root)
    hook_enabled = _is_claude_hook_installed(home_dir)
    agents = list(custom_agents or [])
    table = build_source_table(home_dir, agents)

    items: list[dict[str, Any]] = []
    for sid in SOURCE_ORDER:
        entry = table.get(sid)
        if entry is None:
            continue
        spec = SOURCE_SPECS[sid]
        files = entry.finder(home_dir)
        synced_runs, synced_turns = _synced_live_stats(sid, out_dir)
        items.append(
            {
                "id": spec.id,
                "name": spec.name,
                "description": spec.description,
                "detected": len(files) > 0,
                "sessions_found": _count_sessions(sid, files, entry.preset),
                "synced_runs": synced_runs,
                "synced_turns": synced_turns,
                "supports_hook": spec.supports_hook,
                "hook_enabled": hook_enabled if spec.id == "claude-code" else False,
                "custom": False,
                "preset": entry.preset,
                "paths": list(entry.paths),
                "errors": [],
            }
        )

    if agents:
        from agentlens.probe.custom import find_agent_files

    for agent in agents:
        agent_id = str(getattr(agent, "id", "") or "")
        entry = table.get(agent_id)
        if entry is None or entry.kind != "custom":
            continue
        if any(item["id"] == agent_id for item in items):
            continue
        files, errors, expanded = find_agent_files(entry.custom_agent)
        synced_runs, synced_turns = _synced_live_stats(agent_id, out_dir)
        items.append(
            {
                "id": agent_id,
                "name": entry.name,
                "description": entry.description,
                "detected": len(files) > 0,
                "sessions_found": _count_sessions(agent_id, files, entry.preset),
                "synced_runs": synced_runs,
                "synced_turns": synced_turns,
                "supports_hook": entry.supports_hook,
                "hook_enabled": False,
                "custom": True,
                "preset": entry.preset,
                "paths": expanded,
                "errors": errors,
            }
        )
    return items


def _count_sessions(source_id: str, files: list[Path], preset: str | None = None) -> int:
    """统计会话数：``opencode`` preset（按 preset 或源 id 判定）读 SQLite session 表，其余返回文件数。"""
    effective_preset = preset or source_id
    if effective_preset != "opencode" or not files:
        return len(files)
    try:
        conn = sqlite3.connect(_sqlite_readonly_uri(files[0]), uri=True, timeout=1.0)
        try:
            row = conn.execute("SELECT count(*) FROM session").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return len(files)


# ------------------------------------------------------- 后台增量实时监听


class SessionWatcher:
    """轻量后台增量监听器（每 interval_s 秒仅 stat 检查 mtime/size，无变化零开销）。

    任一主流外部 Agent 写入新对话时自动增量解析落盘，并通过 on_change 回调通知 SSE 广播。
    """

    def __init__(
        self,
        *,
        root: Path,
        home: Path | None = None,
        interval_s: float = 2.0,
        limit_per_source: int = 8,
        on_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.home = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
        self.interval_s = max(0.5, float(interval_s))
        self.limit_per_source = max(1, int(limit_per_source))
        self.on_change = on_change

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._enabled = False
        self._fingerprints: dict[str, tuple[float, int]] = {}
        self._last_sync_at: str | None = None

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def last_sync_at(self) -> str | None:
        with self._lock:
            return self._last_sync_at

    def start(self, *, sync_immediately: bool = False) -> None:
        with self._lock:
            if self._enabled:
                return
            self._enabled = True
            self._stop_event.clear()
            if not sync_immediately:
                # 首次建立基线快照，避免启动时全量扫旧文件；之后只同步新增变化
                self._snapshot_fingerprints()
            self._thread = threading.Thread(
                target=self._loop,
                name="agentlens-session-watcher",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._enabled = False
            self._stop_event.set()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def _file_sig(self, p: Path) -> tuple[float, int] | None:
        try:
            st = p.stat()
            sig_m, sig_s = st.st_mtime, st.st_size
            # SQLite WAL 模式下变化可能先落到 -wal 文件
            wal = p.with_name(p.name + "-wal")
            if wal.is_file():
                wst = wal.stat()
                sig_m = max(sig_m, wst.st_mtime)
                sig_s += wst.st_size
            return (sig_m, sig_s)
        except OSError:
            return None

    def _snapshot_fingerprints(self) -> None:
        snap: dict[str, tuple[float, int]] = {}
        for sid in SOURCE_ORDER:
            for f in _SOURCE_FINDERS[sid](self.home)[: self.limit_per_source]:
                sig = self._file_sig(f)
                if sig is not None:
                    snap[f"{sid}:{f}"] = sig
        self._fingerprints = snap

    def poll_once(self) -> dict[str, Any] | None:
        """检查一次所有来源的文件变更；仅增量解析发生变化的来源。"""
        out_dir = live_chats_dir(self.root)
        changed_runs: list[str] = []
        fresh_by_run: dict[str, list[str]] = {}
        total_added = 0
        total_updated = 0
        changed_sources: list[str] = []

        for sid in SOURCE_ORDER:
            files = _SOURCE_FINDERS[sid](self.home)[: self.limit_per_source]
            dirty_files: list[Path] = []
            for f in files:
                key = f"{sid}:{f}"
                sig = self._file_sig(f)
                if sig is None:
                    continue
                if self._fingerprints.get(key) != sig:
                    self._fingerprints[key] = sig
                    dirty_files.append(f)

            if not dirty_files:
                continue

            by_run: dict[str, list[dict[str, Any]]] = {}
            for f in dirty_files:
                parsed = (
                    parse_opencode_db(f, limit_sessions=self.limit_per_source)
                    if sid == "opencode"
                    else _SOURCE_PARSERS[sid](f)
                )
                for tr in parsed:
                    by_run.setdefault(tr["run_id"], []).append(tr)

            s_changed = False
            for run_id, bucket in by_run.items():
                stem = run_id.removeprefix("chat-")
                run_fresh: set[str] = set()
                a, u = _merge_traces_to_file(
                    out_dir / f"{stem}.jsonl", bucket, fresh_ids=run_fresh
                )
                if a or u:
                    total_added += a
                    total_updated += u
                    s_changed = True
                    if run_id not in changed_runs:
                        changed_runs.append(run_id)
                    if run_fresh:
                        fresh_by_run.setdefault(run_id, [])
                        fresh_by_run[run_id] = sorted(
                            set(fresh_by_run[run_id]) | run_fresh
                        )
            if s_changed:
                changed_sources.append(sid)

        if not (total_added or total_updated):
            return None

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._last_sync_at = now_iso
        changed_runs.sort(reverse=True)
        event = {
            "type": "chats_updated",
            "added": total_added,
            "updated": total_updated,
            "sources": changed_sources,
            "runs": changed_runs,
            "fresh_traces": fresh_by_run,
            "latest_run_id": changed_runs[0] if changed_runs else None,
            "at": now_iso,
        }
        if self.on_change is not None:
            try:
                self.on_change(event)
            except Exception:
                pass
        return event

    def _loop(self) -> None:
        while not self._stop_event.wait(self.interval_s):
            try:
                self.poll_once()
            except Exception:
                pass


def ensure_external_agent_registered(registry: Any, source_id: str) -> bool:
    """确保已同步对话的外部 Agent 注册进 AgentRegistry，从而出现在「被测智能体」与对象切换栏中。

    返回 True 表示本次新建了注册项，False 表示已存在或无需注册。
    """
    agent_id = _safe_id(source_id.lower(), max_len=32)
    if len(agent_id) < 2:
        return False
    try:
        if registry.get_agent(agent_id) is not None:
            return False
    except Exception:
        return False

    spec = SOURCE_SPECS.get(source_id)
    display_name = spec.name if spec else source_id
    desc = spec.description if spec else f"通过外部实时采集接入的智能体（{source_id}）"
    payload = {
        "id": agent_id,
        "name": display_name,
        "short": display_name,
        "description": desc,
        "adapter_type": "otel",
        "enabled": True,
        "cases_dir": f"cases/{agent_id}",
        "recordings_dir": f"recordings/live_chats",
        "capabilities": ["plan", "tool_call", "observation", "generate"],
        "judge_profile": "general",
    }
    try:
        registry.create_agent(payload, init_scaffold=False)
        return True
    except Exception:
        return False
