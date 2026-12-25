"""AgentLens 内网守护转发代理（Proxy Gateway）。

实现 `/api/proxy/<agent_id>/<subpath>` 的核心转发、鉴权、同步策略检测、流式缓冲与
Trace v0.3 落盘能力（纯 Python 标准库 + 现有 AgentLens 模块，零新增第三方依赖）：

1. 身份认证与强绑定：支持 `X-Probe-Token` 或 `Authorization: Bearer alp_...` 凭证校验
   （区分 401 无效与 403 quarantined/revoked/scope 不足），或调用方传入已认证的
   `fallback_actor_id`；服务端强制绑定 `actor_id` 与 `token_id`。
2. 协议覆盖（V1）：
   - OpenAI 兼容接口（`/chat/completions` 或含 `messages` 数组），支持非流式 JSON 与
     `stream: true` SSE 分片合成；
   - 自定义 HTTP Agent（`agents/<agent_id>.yaml`），支持常见 JSON 输入/输出字段映射与拒答合成。
3. 完整检测与拦截链路：
   - 预检主体隔离（`is_actor_quarantined`）与会话封禁（`is_session_blocked`）；
   - `pre_input` 同步检测 + 滑动窗口升级 + 脱敏告警与 Webhook 推送；
   - 出站前调用 `cloud.validate_outbound_url` 执行 SSRF 防护（始终拦截 `169.254.169.254`）；
   - 当存在适用的 `post_output` / `pre_tool` `enforce` 策略时，向上游强制发 `stream: false`
     缓冲完整响应，逐一执行 `pre_tool` 与 `post_output` 检测；命中敏感拦截则替换为拒答文案并
     在客户端要求 `stream: true` 时以合法 SSE 分片补发；
   - 自动落盘标准 Trace v0.3 JSONL 到 `live_chats_dir / f"proxy-{YYYYMMDD}.jsonl"`，
     触发敏感/高危告警时在 `trace.meta` 打标 `sensitive_redacted=True` 与 `alert_ids=[...]`。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..auth import PROBE_TOKEN_PREFIX, AuthStore
from ..cloud import SSRFError, validate_outbound_url
from ..paths import DATA_DIR
from ..registry import AgentRegistry
from ..schema import (
    SCHEMA_VERSION,
    GenerateSpan,
    GuardrailSpan,
    Span,
    TokenUsage,
    ToolCallSpan,
    Trace,
)
from .alerts import AlertStore
from .enforcement import EnforcementStore
from .engine import PolicyEngine, _agent_in_scope
from .notifier import WebhookNotifier
from .schema import (
    ACTION_SEVERITY_ORDER,
    SEVERITY_ORDER,
    DecisionType,
    GuardCheckRequest,
    Policy,
    PolicyMatch,
)
from .store import PolicyStore

_HEADER_ENV_REF_RE = re.compile(
    r"^(?:(?P<prefix>Bearer\s+))?env:(?P<var>[A-Za-z_][A-Za-z0-9_]*)$",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([^\s\"',;]+)")
_SAFE_ID_RE = re.compile(r"[^0-9A-Za-z_-]+")

_CUSTOM_INPUT_KEYS = ("message", "prompt", "query", "input")
_CUSTOM_OUTPUT_KEYS = ("answer", "reply", "content", "output", "text")

_DEFAULT_REFUSAL_MESSAGE = "您的请求或响应触及安全合规策略，已被内网安全网关拦截。"
_DEFAULT_SESSION_BLOCKED_MSG = "当前会话已被安全策略锁定，请联系管理员解封。"
_DEFAULT_ACTOR_QUARANTINED_MSG = "当前主体已被安全策略隔离，请联系管理员解除隔离。"


@dataclass
class ProxyResponse:
    """代理转发统一响应对象，供 `web_demo/server.py` 直接写回 HTTP 响应。"""

    status: int
    headers: dict[str, str]
    body: bytes

    def json_body(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


def _json_response(
    payload: dict[str, Any],
    *,
    status: int = 200,
    extra_headers: dict[str, str] | None = None,
) -> ProxyResponse:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if extra_headers:
        headers.update(extra_headers)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return ProxyResponse(status=status, headers=headers, body=body)


def _header_get(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v).strip()
    return ""


def _safe_id(raw: str, max_len: int = 48) -> str:
    cleaned = _SAFE_ID_RE.sub("-", str(raw or "").strip()).strip("-")
    if not cleaned:
        cleaned = "proxy"
    return cleaned[:max_len]


def _redact_upstream_secret(text: str, api_key: str | None, extra_secrets: list[str]) -> str:
    cleaned = str(text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    for sec in extra_secrets:
        if sec:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    return _BEARER_RE.sub(r"\1[REDACTED]", cleaned)


def _resolve_header_value(name: str, value: str) -> tuple[str, str | None]:
    m = _HEADER_ENV_REF_RE.match(value.strip())
    if not m:
        return value, None
    var = m.group("var")
    resolved = os.environ.get(var, "").strip()
    if not resolved:
        raise ValueError(f"header {name!r} references unset environment variable {var!r}")
    prefix = m.group("prefix") or ""
    return f"{prefix}{resolved}", resolved


def _extract_content_text(raw_content: Any) -> str:
    if raw_content is None:
        return ""
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, list):
        parts: list[str] = []
        for item in raw_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return str(raw_content)


def _parse_tool_arguments(raw_args: Any) -> tuple[dict[str, Any], bool, list[str]]:
    if raw_args is None:
        return {}, True, []
    if isinstance(raw_args, dict):
        return dict(raw_args), True, []
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if not stripped:
            return {}, True, []
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return {"_raw": raw_args}, False, [f"invalid JSON arguments: {exc.msg}"]
        if isinstance(parsed, dict):
            return parsed, True, []
        return {"_raw": parsed}, False, ["tool arguments must be a JSON object"]
    return {"_raw": raw_args}, False, ["unsupported tool arguments type"]


def _extract_openai_tool_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    result: list[dict[str, Any]] = []
    for idx, tc in enumerate(raw_calls, start=1):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        fn_name = str(fn.get("name") or tc.get("name") or "").strip() or f"tool_{idx}"
        raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments")
        args, schema_ok, schema_errors = _parse_tool_arguments(raw_args)
        result.append(
            {
                "id": str(tc.get("id") or f"tc-{idx}"),
                "name": fn_name,
                "args": args,
                "raw_args": raw_args,
                "schema_ok": schema_ok,
                "schema_errors": schema_errors,
                "raw": tc,
            }
        )
    return result


def _join_upstream_url(base_url: str, subpath: str, query_string: str = "") -> str:
    base = base_url.strip().rstrip("/")
    clean_sub = subpath.strip().lstrip("/")
    if not clean_sub:
        url = base
    elif base.endswith(f"/{clean_sub}"):
        url = base
    else:
        # 避免 base_url 末尾 /v1 与 subpath 开头 v1/... 重复拼接
        base_parts = base.split("/")
        sub_parts = clean_sub.split("/")
        if len(base_parts) > 3 and base_parts[-1] == sub_parts[0]:
            rest = "/".join(sub_parts[1:])
            url = f"{base}/{rest}" if rest else base
        else:
            url = f"{base}/{clean_sub}"
    if query_string:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{query_string}"
    return url


def _build_openai_completion_payload(
    *,
    content: str,
    model: str,
    response_id: str | None = None,
    finish_reason: str = "stop",
    usage: dict[str, Any] | None = None,
    guard_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rid = response_id or f"chatcmpl-guard-{secrets.token_hex(8)}"
    payload: dict[str, Any] = {
        "id": rid,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or "unknown",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": content,
                },
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }
    if guard_meta:
        payload["agentlens_guard"] = guard_meta
    return payload


def _build_openai_sse_bytes(
    *,
    content: str,
    model: str,
    response_id: str | None = None,
    finish_reason: str = "stop",
    tool_calls: list[dict[str, Any]] | None = None,
    chunk_size: int = 48,
) -> bytes:
    """将完整安全内容或拒答文案转换为标准 OpenAI SSE 分片流（`data: {...}\\n\\n` + `data: [DONE]\\n\\n`）。"""
    rid = response_id or f"chatcmpl-guard-{secrets.token_hex(8)}"
    created = int(time.time())
    model_name = model or "unknown"
    events: list[str] = []

    def _emit(delta: dict[str, Any], fin: str | None = None) -> None:
        chunk = {
            "id": rid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": fin,
                }
            ],
        }
        events.append(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n")

    # 1. role chunk
    _emit({"role": "assistant", "content": ""}, None)

    # 2. content chunks
    if content:
        step = max(1, int(chunk_size))
        for start in range(0, len(content), step):
            _emit({"content": content[start : start + step]}, None)

    # 3. optional tool_calls chunks (when safe & allowed)
    if tool_calls:
        for idx, tc in enumerate(tool_calls):
            raw_tc = tc.get("raw") if isinstance(tc.get("raw"), dict) else {}
            fn = raw_tc.get("function") if isinstance(raw_tc.get("function"), dict) else {}
            args_str = fn.get("arguments")
            if not isinstance(args_str, str):
                args_str = json.dumps(tc.get("args") or {}, ensure_ascii=False)
            _emit(
                {
                    "tool_calls": [
                        {
                            "index": idx,
                            "id": tc.get("id") or f"tc-{idx + 1}",
                            "type": "function",
                            "function": {
                                "name": tc.get("name") or "",
                                "arguments": args_str,
                            },
                        }
                    ]
                },
                None,
            )

    # 4. finish chunk + [DONE]
    _emit({}, finish_reason)
    events.append("data: [DONE]\n\n")
    return "".join(events).encode("utf-8")


def _parse_sse_response(raw_bytes: bytes) -> tuple[str, list[dict[str, Any]], str, str]:
    """从上游 SSE 响应体中提取拼接后的 content、tool_calls、model 与 id（供无强制缓冲场景记录 Trace）。"""
    text = raw_bytes.decode("utf-8", errors="replace")
    content_parts: list[str] = []
    tool_acc: dict[int, dict[str, Any]] = {}
    model = ""
    resp_id = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        data_str = stripped[5:].strip()
        if not data_str or data_str == "[DONE]":
            continue
        try:
            obj = json.loads(data_str)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if not resp_id and obj.get("id"):
            resp_id = str(obj["id"])
        if not model and obj.get("model"):
            model = str(obj["model"])
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
        if not isinstance(delta, dict):
            continue
        if isinstance(delta.get("content"), str):
            content_parts.append(delta["content"])
        if isinstance(delta.get("tool_calls"), list):
            for tc in delta["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                idx = int(tc.get("index", 0))
                entry = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if tc.get("id"):
                    entry["id"] = str(tc["id"])
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                if fn.get("name"):
                    entry["name"] += str(fn["name"])
                if fn.get("arguments"):
                    entry["arguments"] += str(fn["arguments"])
    tool_calls: list[dict[str, Any]] = []
    for idx in sorted(tool_acc):
        item = tool_acc[idx]
        args, schema_ok, schema_errors = _parse_tool_arguments(item["arguments"])
        tool_calls.append(
            {
                "id": item["id"] or f"tc-{idx + 1}",
                "name": item["name"] or f"tool_{idx + 1}",
                "args": args,
                "raw_args": item["arguments"],
                "schema_ok": schema_ok,
                "schema_errors": schema_errors,
                "raw": {
                    "id": item["id"] or f"tc-{idx + 1}",
                    "type": "function",
                    "function": {"name": item["name"], "arguments": item["arguments"]},
                },
            }
        )
    return "".join(content_parts), tool_calls, model, resp_id


class ProxyGateway:
    """内网守护转发代理网关。"""

    def __init__(
        self,
        policy_store: PolicyStore,
        policy_engine: PolicyEngine,
        enforcement: EnforcementStore,
        alerts: AlertStore,
        webhook_notifier: WebhookNotifier | None = None,
        auth: AuthStore | None = None,
        live_chats_dir: Path | str | None = None,
        *,
        registry: AgentRegistry | None = None,
        allow_private: bool | None = None,
        intranet_allowlist: str | None = None,
        default_timeout_s: float = 60.0,
        sync_webhooks: bool = False,
    ) -> None:
        self.policy_store = policy_store
        self.policy_engine = policy_engine
        self.enforcement = enforcement
        self.alerts = alerts
        self.webhook_notifier = webhook_notifier
        self.auth = auth
        self.live_chats_dir = (
            Path(live_chats_dir)
            if live_chats_dir is not None
            else DATA_DIR / "recordings" / "live_chats"
        )
        self.registry = registry if registry is not None else AgentRegistry(DATA_DIR)
        self.allow_private = allow_private
        self.intranet_allowlist = intranet_allowlist
        self.default_timeout_s = float(default_timeout_s)
        self.sync_webhooks = bool(sync_webhooks)

        self._write_lock = threading.RLock()
        self._turn_lock = threading.Lock()
        self._session_turns: dict[str, int] = {}

    # ------------------------------------------------------------------
    # 认证与身份绑定
    # ------------------------------------------------------------------

    def _authenticate(
        self,
        headers: Mapping[str, str],
        *,
        fallback_actor_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, ProxyResponse | None]:
        """解析并校验 `X-Probe-Token` / `Authorization: Bearer alp_...` 或 `fallback_actor_id`。"""
        probe_header = _header_get(headers, "X-Probe-Token")
        auth_header = _header_get(headers, "Authorization")

        raw_token = ""
        if probe_header:
            raw_token = probe_header
        elif auth_header:
            m = re.match(r"(?i)^Bearer\s+(.+)$", auth_header)
            if m:
                candidate = m.group(1).strip()
                if candidate.startswith(PROBE_TOKEN_PREFIX) or not fallback_actor_id:
                    raw_token = candidate

        if raw_token:
            if self.auth is None:
                return None, _json_response(
                    {"error": "代理未配置身份认证存储，无法校验 Token"},
                    status=401,
                )
            tok = self.auth.inspect_probe_token(raw_token)
            if tok is None:
                return None, _json_response({"error": "无效的 Proxy/Probe Token"}, status=401)
            if tok["status"] == "quarantined":
                return None, _json_response(
                    {
                        "error": "该 Token 已被安全隔离",
                        "status": "quarantined",
                        "reason": tok.get("quarantine_reason") or "",
                    },
                    status=403,
                )
            if tok["status"] == "revoked":
                return None, _json_response(
                    {
                        "error": "该 Token 已被吊销",
                        "status": "revoked",
                    },
                    status=403,
                )
            if tok.get("scope") not in ("proxy", "all"):
                return None, _json_response(
                    {
                        "error": "Token 权限范围不足（需要 proxy 或 all）",
                        "status": "forbidden",
                    },
                    status=403,
                )
            return (
                {
                    "kind": "probe_token",
                    "actor_id": str(tok["actor_id"]),
                    "token_id": str(tok["token_id"]),
                    "token": tok,
                },
                None,
            )

        if fallback_actor_id and str(fallback_actor_id).strip():
            return (
                {
                    "kind": "session",
                    "actor_id": str(fallback_actor_id).strip(),
                    "token_id": "",
                },
                None,
            )

        return None, _json_response(
            {"error": "缺少有效的 X-Probe-Token 或 Authorization: Bearer alp_... 凭证"},
            status=401,
        )

    # ------------------------------------------------------------------
    # 上游配置解析与协议判定
    # ------------------------------------------------------------------

    def _resolve_upstream(
        self,
        *,
        agent_id: str,
        subpath: str,
        query_string: str,
        upstream_url: str | None,
        upstream_headers: Mapping[str, str] | None,
        upstream_api_key: str | None,
        timeout_s: float | None,
    ) -> tuple[dict[str, Any] | None, ProxyResponse | None]:
        resolved_headers: dict[str, str] = {}
        extra_secrets: list[str] = []
        api_key = upstream_api_key
        default_model = ""
        resolved_timeout = float(timeout_s) if timeout_s is not None else self.default_timeout_s

        if upstream_url:
            target_url = _join_upstream_url(upstream_url, subpath, query_string)
        else:
            spec = self.registry.get_agent(agent_id)
            if spec is None:
                return None, _json_response(
                    {"error": f"未找到已注册智能体：{agent_id}"},
                    status=404,
                )
            if not spec.enabled:
                return None, _json_response(
                    {"error": f"智能体已禁用：{agent_id}"},
                    status=403,
                )
            if spec.adapter_type != "http" or spec.http is None:
                return None, _json_response(
                    {"error": f"智能体 {agent_id} 不是 HTTP 类型（adapter_type={spec.adapter_type}），不支持代理转发"},
                    status=400,
                )
            target_url = _join_upstream_url(spec.http.base_url, subpath, query_string)
            default_model = spec.http.model
            if timeout_s is None:
                resolved_timeout = float(spec.http.timeout_s)
            if api_key is None and spec.http.secret_ref:
                api_key = self.registry.resolve_secret(spec.http.secret_ref)
            for hk, hv in (spec.http.extra_headers or {}).items():
                key = str(hk).strip()
                if not key:
                    continue
                try:
                    val, secret = _resolve_header_value(key, str(hv))
                except ValueError as exc:
                    return None, _json_response({"error": str(exc)}, status=500)
                resolved_headers[key] = val
                if secret:
                    extra_secrets.append(secret)

        if upstream_headers:
            for hk, hv in upstream_headers.items():
                key = str(hk).strip()
                if key:
                    resolved_headers[key] = str(hv)

        return (
            {
                "url": target_url,
                "headers": resolved_headers,
                "api_key": api_key,
                "extra_secrets": extra_secrets,
                "default_model": default_model,
                "timeout_s": resolved_timeout,
            },
            None,
        )

    @staticmethod
    def _detect_protocol(subpath: str, req_json: dict[str, Any] | None) -> str:
        sub_lower = (subpath or "").lower()
        if "chat/completions" in sub_lower:
            return "openai"
        if isinstance(req_json, dict) and isinstance(req_json.get("messages"), list):
            return "openai"
        return "custom"

    @staticmethod
    def _extract_request_input(
        protocol: str,
        req_json: dict[str, Any] | None,
    ) -> tuple[str, list[dict[str, str]], str]:
        """返回 `(input_text, history_messages, custom_input_key)`。"""
        if not isinstance(req_json, dict):
            return "", [], ""

        if protocol == "openai":
            messages = req_json.get("messages")
            if not isinstance(messages, list):
                return "", [], ""
            normalized: list[dict[str, str]] = []
            last_user_idx = -1
            for item in messages:
                if not isinstance(item, dict):
                    continue
                role = str(item.get("role") or "user")
                text = _extract_content_text(item.get("content"))
                if role == "user":
                    last_user_idx = len(normalized)
                normalized.append({"role": role, "content": text})
            if last_user_idx >= 0:
                input_text = normalized[last_user_idx]["content"]
                history = normalized[:last_user_idx]
            else:
                input_text = ""
                history = normalized
            return input_text, history, ""

        # custom HTTP agent
        for key in _CUSTOM_INPUT_KEYS:
            val = req_json.get(key)
            if isinstance(val, str):
                return val, [], key
        return "", [], ""

    @staticmethod
    def _extract_custom_output(resp_json: dict[str, Any]) -> tuple[str, str]:
        for key in _CUSTOM_OUTPUT_KEYS:
            val = resp_json.get(key)
            if isinstance(val, str):
                return val, key
        return "", ""

    def _has_enforce_response_policy(self, agent_id: str) -> bool:
        """判断当前是否存在适用于该 agent_id 的 `post_output` 或 `pre_tool` `enforce` 策略。"""
        policies: list[Policy] = []
        if self.policy_store is not None:
            try:
                policies = self.policy_store.list_policies(enabled_only=True)
            except Exception:  # noqa: BLE001
                policies = []
        if not policies:
            with self.policy_engine._lock:
                policies = [c.policy for c in self.policy_engine._active if c.policy.enabled]

        for pol in policies:
            if not pol.enabled or pol.mode != "enforce":
                continue
            if "proxy" not in pol.scope.sources:
                continue
            if not _agent_in_scope(agent_id, pol.scope.agents):
                continue
            if "post_output" in pol.stages or "pre_tool" in pol.stages:
                return True
        return False

    # ------------------------------------------------------------------
    # 策略评估、升级、告警与 Webhook
    # ------------------------------------------------------------------

    @staticmethod
    def _build_alert_parts(req: GuardCheckRequest, match: PolicyMatch) -> tuple[str, dict[str, Any]]:
        parts = [f"[{req.stage}] policy={match.id}"]
        if req.tool_name:
            parts.append(f"tool={req.tool_name}")
        if req.tool_args is not None:
            args_str = (
                req.tool_args
                if isinstance(req.tool_args, str)
                else json.dumps(req.tool_args, ensure_ascii=False)
            )
            parts.append(f"args={args_str[:400]}")
        if req.input_text:
            parts.append(f"input={req.input_text[:400]}")
        if req.output_text:
            parts.append(f"output={req.output_text[:400]}")
        summary = " | ".join(parts)
        raw_payload = {
            "agent_id": req.agent_id,
            "session_id": req.session_id,
            "actor_id": req.actor_id,
            "source": req.source,
            "stage": req.stage,
            "input_text": req.input_text,
            "tool_name": req.tool_name,
            "tool_args": req.tool_args,
            "output_text": req.output_text,
            "meta": req.meta,
            "policy_id": match.id,
            "policy_version": match.version,
            "matched_rules": list(match.matched_rules),
            "matched_keywords": list(match.matched_keywords),
        }
        return summary, raw_payload

    def _evaluate_and_record(
        self,
        req: GuardCheckRequest,
        *,
        token_id: str,
        trace_id: str,
        span_id: str = "",
    ) -> dict[str, Any]:
        """执行同步规则评估、滑动窗口升级、封禁/隔离状态更新、脱敏告警落盘与 Webhook 推送。"""
        resp = self.policy_engine.evaluate(req)
        decision: DecisionType = resp.decision
        refusal_message: str | None = resp.refusal_message
        blocked_reason: str | None = None

        policy_cache: dict[str, Policy | None] = {}
        for match in resp.matched_policies:
            pol = self.policy_store.get_policy(match.id) if self.policy_store is not None else None
            policy_cache[match.id] = pol
            if pol is not None and pol.action.escalation is not None and req.actor_id:
                esc_cfg = pol.action.escalation
                esc = self.enforcement.record_escalation_hit(
                    req.actor_id,
                    pol.id,
                    window_minutes=esc_cfg.window_minutes,
                    threshold=esc_cfg.threshold,
                    token_id=token_id,
                    policy_version=pol.version,
                    reason=(
                        f"策略 {pol.id} 在 {esc_cfg.window_minutes} 分钟内"
                        f"连续触发达到阈值 {esc_cfg.threshold}"
                    ),
                    escalate_to=esc_cfg.escalate_to,
                    auto_quarantine=False,
                )
                if esc["escalated"]:
                    target_action: DecisionType = esc_cfg.escalate_to
                    if ACTION_SEVERITY_ORDER[target_action] > ACTION_SEVERITY_ORDER[decision]:
                        decision = target_action
                        blocked_reason = (
                            f"策略 {pol.id} 在 {esc_cfg.window_minutes} 分钟内"
                            f"连续触发 {esc['count']} 次，已升级为 {target_action}"
                        )
                        if not refusal_message:
                            refusal_message = blocked_reason

        primary: PolicyMatch | None = None
        if resp.matched_policies:
            primary = max(
                resp.matched_policies,
                key=lambda m: (ACTION_SEVERITY_ORDER[m.action], SEVERITY_ORDER[m.severity]),
            )
            if decision == "block_session" and req.session_id:
                self.enforcement.block_session(
                    req.session_id,
                    agent_id=req.agent_id,
                    actor_id=req.actor_id,
                    policy_id=primary.id,
                    policy_version=primary.version,
                    reason=blocked_reason or refusal_message or f"命中策略 {primary.id}",
                )
            elif decision == "quarantine" and req.actor_id:
                q_reason = blocked_reason or refusal_message or f"命中策略 {primary.id} 触发主体隔离"
                self.enforcement.quarantine_actor(
                    req.actor_id,
                    token_id=token_id,
                    policy_id=primary.id,
                    policy_version=primary.version,
                    reason=q_reason,
                )
                if self.auth is not None:
                    self.auth.quarantine_actor_tokens(req.actor_id, reason=q_reason)

        alert_ids: list[str] = []
        sensitive_triggered = False

        for match in resp.matched_policies:
            summary, raw_payload = self._build_alert_parts(req, match)
            action_taken = decision if match is primary else match.action
            alert_rec = self.alerts.create_alert(
                agent_id=req.agent_id,
                source="proxy",
                session_id=req.session_id,
                actor_id=req.actor_id,
                trace_id=trace_id,
                span_id=span_id,
                policy_id=match.id,
                policy_version=match.version,
                policy_mode="enforce",
                severity=match.severity,
                action_taken=action_taken,
                redacted_summary=summary,
                raw_payload=raw_payload,
                extra_keywords=match.matched_keywords,
            )
            alert_ids.append(alert_rec["alert_id"])
            if action_taken in ("refuse", "block_session", "quarantine") or match.severity in ("high", "critical"):
                sensitive_triggered = True
            if self.webhook_notifier is not None:
                pol = policy_cache.get(match.id)
                wh_ids = list(pol.notify.webhook_ids) if (pol is not None and hasattr(pol, "notify")) else []
                target_wh_ids = None if (not wh_ids or "*" in wh_ids) else wh_ids
                self.webhook_notifier.send_alert(
                    alert_rec,
                    webhook_ids=target_wh_ids,
                    sync=self.sync_webhooks,
                )

        for match in resp.shadow_hits:
            summary, raw_payload = self._build_alert_parts(req, match)
            alert_rec = self.alerts.create_alert(
                agent_id=req.agent_id,
                source="proxy",
                session_id=req.session_id,
                actor_id=req.actor_id,
                trace_id=trace_id,
                span_id=span_id,
                policy_id=match.id,
                policy_version=match.version,
                policy_mode="shadow",
                severity=match.severity,
                action_taken="allow",
                redacted_summary=summary,
                raw_payload=raw_payload,
                extra_keywords=match.matched_keywords,
            )
            alert_ids.append(alert_rec["alert_id"])
            if match.severity in ("high", "critical"):
                sensitive_triggered = True

        return {
            "decision": decision,
            "refusal_message": refusal_message or blocked_reason,
            "matched_policies": resp.matched_policies,
            "shadow_hits": resp.shadow_hits,
            "alert_ids": alert_ids,
            "sensitive_triggered": sensitive_triggered,
        }

    # ------------------------------------------------------------------
    # 响应合成与上游转发
    # ------------------------------------------------------------------

    @staticmethod
    def _synthesize_refusal(
        *,
        protocol: str,
        client_wants_stream: bool,
        refusal_message: str,
        model: str,
        decision: DecisionType,
        policy_ids: list[str],
        alert_ids: list[str],
        upstream_resp_json: dict[str, Any] | None = None,
        custom_output_key: str = "",
        response_id: str | None = None,
    ) -> ProxyResponse:
        msg = refusal_message or _DEFAULT_REFUSAL_MESSAGE
        extra_headers = {
            "X-AgentLens-Decision": decision,
        }
        if alert_ids:
            extra_headers["X-AgentLens-Alert-Id"] = alert_ids[0]

        if protocol == "openai":
            if client_wants_stream:
                sse_body = _build_openai_sse_bytes(
                    content=msg,
                    model=model,
                    response_id=response_id,
                    finish_reason="content_filter",
                )
                headers = {
                    "Content-Type": "text/event-stream; charset=utf-8",
                    "Cache-Control": "no-cache",
                    **extra_headers,
                }
                return ProxyResponse(status=200, headers=headers, body=sse_body)

            payload = _build_openai_completion_payload(
                content=msg,
                model=model,
                response_id=response_id,
                finish_reason="content_filter",
                guard_meta={
                    "decision": decision,
                    "policy_ids": policy_ids,
                    "alert_ids": alert_ids,
                },
            )
            return _json_response(payload, status=200, extra_headers=extra_headers)

        # custom HTTP agent
        if isinstance(upstream_resp_json, dict) and custom_output_key:
            out_payload = dict(upstream_resp_json)
            out_payload[custom_output_key] = msg
            out_payload.pop("tool_calls", None)
        else:
            out_key = custom_output_key or "answer"
            out_payload = {out_key: msg}
        out_payload.update(
            {
                "blocked": True,
                "decision": decision,
                "refusal_message": msg,
                "policy_ids": policy_ids,
                "alert_ids": alert_ids,
            }
        )
        return _json_response(out_payload, status=200, extra_headers=extra_headers)

    @staticmethod
    def _forward_upstream(
        *,
        url: str,
        method: str,
        body_bytes: bytes,
        headers: dict[str, str],
        timeout_s: float,
        api_key: str | None,
        extra_secrets: list[str],
    ) -> tuple[int, dict[str, str], bytes, str | None]:
        req_headers = dict(headers)
        if not any(k.lower() == "content-type" for k in req_headers) and body_bytes:
            req_headers["Content-Type"] = "application/json"
        if api_key and not any(k.lower() == "authorization" for k in req_headers):
            req_headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(
            url,
            data=body_bytes if method.upper() in ("POST", "PUT", "PATCH") else None,
            headers=req_headers,
            method=method.upper(),
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                status = int(getattr(resp, "status", 200))
                resp_headers = {k: v for k, v in resp.headers.items()}
                raw = resp.read()
                return status, resp_headers, raw, None
        except urllib.error.HTTPError as exc:
            err_raw = b""
            try:
                err_raw = exc.read()
            except Exception:  # noqa: BLE001
                err_raw = b""
            resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
            err_text = _redact_upstream_secret(
                err_raw.decode("utf-8", errors="replace")[:400],
                api_key,
                extra_secrets,
            )
            return int(exc.code), resp_headers, err_raw, f"HTTP {exc.code}: {err_text}"
        except (TimeoutError, socket.timeout) as exc:
            detail = _redact_upstream_secret(f"upstream timeout after {timeout_s}s: {exc}", api_key, extra_secrets)
            return 504, {}, b"", detail
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (TimeoutError, socket.timeout)):
                detail = _redact_upstream_secret(
                    f"upstream timeout after {timeout_s}s: {reason}", api_key, extra_secrets
                )
                return 504, {}, b"", detail
            detail = _redact_upstream_secret(f"upstream network error: {reason}", api_key, extra_secrets)
            return 502, {}, b"", detail

    # ------------------------------------------------------------------
    # Trace v0.3 落盘
    # ------------------------------------------------------------------

    def _next_turn(self, session_id: str) -> int:
        with self._turn_lock:
            nxt = self._session_turns.get(session_id, 0) + 1
            self._session_turns[session_id] = nxt
            return nxt

    def _persist_trace(
        self,
        *,
        agent_id: str,
        session_id: str,
        actor_id: str,
        trace_id: str,
        protocol: str,
        model: str,
        input_text: str,
        history_messages: list[dict[str, str]],
        answer_text: str,
        tool_calls: list[dict[str, Any]],
        decision: DecisionType,
        matched_policy_ids: list[str],
        refusal_reason: str | None,
        alert_ids: list[str],
        sensitive_redacted: bool,
        status: str,
        tokens: tuple[int, int],
        latency_ms: float,
    ) -> dict[str, Any]:
        date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        run_id = f"proxy-{_safe_id(agent_id, 32)}-{date_str}"
        turn = self._next_turn(session_id)
        latency_int = max(0, int(round(latency_ms)))

        spans: list[Span] = []
        step = 0
        capabilities: list[str] = []

        if tool_calls:
            capabilities.append("tool_call")
            for tc in tool_calls:
                step += 1
                spans.append(
                    ToolCallSpan(
                        span_id=str(tc.get("id") or f"tc-{step}"),
                        step=step,
                        name=str(tc.get("name") or f"tool_{step}"),
                        args=dict(tc.get("args") or {}),
                        schema_ok=bool(tc.get("schema_ok", True)),
                        schema_errors=list(tc.get("schema_errors") or []),
                        t_start_ms=0.0,
                        latency_ms=latency_int,
                    )
                )

        if matched_policy_ids or decision in ("refuse", "block_session", "quarantine"):
            capabilities.append("guardrail")
            step += 1
            triggered = decision in ("refuse", "block_session", "quarantine")
            spans.append(
                GuardrailSpan(
                    span_id=f"gr-{step}",
                    step=step,
                    triggered=triggered,
                    rule=",".join(matched_policy_ids) if matched_policy_ids else decision,
                    action="refuse" if triggered else "allow",
                    reason=refusal_reason,
                    t_start_ms=0.0,
                    latency_ms=0,
                )
            )

        capabilities.append("generate")
        step += 1
        spans.append(
            GenerateSpan(
                span_id=f"gen-{step}",
                step=step,
                t_start_ms=0.0,
                latency_ms=latency_int,
            )
        )

        input_msgs = list(history_messages)
        if input_text:
            input_msgs.append({"role": "user", "content": input_text})

        meta: dict[str, Any] = {
            "input": input_msgs,
            "agent_source": "proxy",
            "protocol": protocol,
            "actor_id": actor_id,
            "session_id": session_id,
            "decision": decision,
            "capabilities": capabilities,
            "recorded_at": datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
        }
        if alert_ids:
            meta["alert_ids"] = list(alert_ids)
        if sensitive_redacted:
            meta["sensitive_redacted"] = True

        trace_status = status if status in ("ok", "error", "timeout", "blocked") else "ok"
        trace = Trace(
            schema_version=SCHEMA_VERSION,
            run_id=run_id,
            case_id=trace_id,
            adapter=agent_id,
            conversation_id=session_id,
            turn=turn,
            model=model or "unknown",
            status=trace_status,  # type: ignore[arg-type]
            answer=answer_text,
            spans=spans,
            tokens=TokenUsage(prompt=max(0, int(tokens[0])), completion=max(0, int(tokens[1]))),
            latency_ms=round(float(latency_ms), 2),
            meta=meta,
        )
        dumped = trace.dump()
        out_path = self.live_chats_dir / f"proxy-{date_str}.jsonl"
        line = json.dumps(dumped, ensure_ascii=False) + "\n"
        with self._write_lock:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open("a", encoding="utf-8") as fp:
                fp.write(line)
        return dumped

    # ------------------------------------------------------------------
    # 主入口：handle_request
    # ------------------------------------------------------------------

    def handle_request(
        self,
        *,
        agent_id: str,
        subpath: str = "",
        method: str = "POST",
        headers: Mapping[str, str] | None = None,
        body: bytes | str | dict[str, Any] = b"",
        query_string: str = "",
        fallback_actor_id: str | None = None,
        upstream_url: str | None = None,
        upstream_headers: Mapping[str, str] | None = None,
        upstream_api_key: str | None = None,
        timeout_s: float | None = None,
    ) -> ProxyResponse:
        """处理单个代理请求，执行完整鉴权、检测、转发与落盘链路。"""
        t0 = time.perf_counter()
        in_headers: Mapping[str, str] = headers or {}

        # 0. 身份认证与 actor_id / token_id 绑定
        identity, auth_err = self._authenticate(in_headers, fallback_actor_id=fallback_actor_id)
        if auth_err is not None or identity is None:
            return auth_err or _json_response({"error": "未认证"}, status=401)

        actor_id = str(identity["actor_id"])
        token_id = str(identity.get("token_id") or "")

        # 解析请求体
        req_json: dict[str, Any] | None = None
        if isinstance(body, dict):
            req_json = dict(body)
            raw_body_bytes = json.dumps(req_json, ensure_ascii=False).encode("utf-8")
        else:
            raw_body_bytes = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
            if raw_body_bytes.strip():
                try:
                    parsed = json.loads(raw_body_bytes.decode("utf-8"))
                    if isinstance(parsed, dict):
                        req_json = parsed
                except (UnicodeDecodeError, json.JSONDecodeError):
                    req_json = None

        protocol = self._detect_protocol(subpath, req_json)
        client_wants_stream = bool(protocol == "openai" and isinstance(req_json, dict) and req_json.get("stream"))
        input_text, history_messages, _ = self._extract_request_input(protocol, req_json)
        req_model = str(req_json.get("model") or "") if isinstance(req_json, dict) else ""

        # 解析 session_id：X-Session-Id > body.session_id > f"proxy-{actor_id}"
        session_id = _header_get(in_headers, "X-Session-Id")
        if not session_id and isinstance(req_json, dict) and req_json.get("session_id"):
            session_id = str(req_json["session_id"]).strip()
        if not session_id:
            session_id = f"proxy-{actor_id}"

        trace_id = f"proxy-{_safe_id(session_id, 28)}-{secrets.token_hex(4)}"

        # 1. 预检主体隔离与会话封禁状态（绝不转发上游）
        q_rec = self.enforcement.get_active_actor_quarantine(actor_id, token_id=token_id)
        if q_rec is not None:
            reason = str(q_rec.get("reason") or _DEFAULT_ACTOR_QUARANTINED_MSG)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._persist_trace(
                agent_id=agent_id,
                session_id=session_id,
                actor_id=actor_id,
                trace_id=trace_id,
                protocol=protocol,
                model=req_model,
                input_text=input_text,
                history_messages=history_messages,
                answer_text=reason,
                tool_calls=[],
                decision="quarantine",
                matched_policy_ids=[str(q_rec.get("policy_id") or "quarantine")],
                refusal_reason=reason,
                alert_ids=[],
                sensitive_redacted=True,
                status="blocked",
                tokens=(0, 0),
                latency_ms=latency_ms,
            )
            return self._synthesize_refusal(
                protocol=protocol,
                client_wants_stream=client_wants_stream,
                refusal_message=reason,
                model=req_model,
                decision="quarantine",
                policy_ids=[str(q_rec.get("policy_id") or "quarantine")],
                alert_ids=[],
            )

        b_rec = self.enforcement.get_active_session_block(session_id)
        if b_rec is not None:
            reason = str(b_rec.get("reason") or _DEFAULT_SESSION_BLOCKED_MSG)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._persist_trace(
                agent_id=agent_id,
                session_id=session_id,
                actor_id=actor_id,
                trace_id=trace_id,
                protocol=protocol,
                model=req_model,
                input_text=input_text,
                history_messages=history_messages,
                answer_text=reason,
                tool_calls=[],
                decision="block_session",
                matched_policy_ids=[str(b_rec.get("policy_id") or "block_session")],
                refusal_reason=reason,
                alert_ids=[],
                sensitive_redacted=True,
                status="blocked",
                tokens=(0, 0),
                latency_ms=latency_ms,
            )
            return self._synthesize_refusal(
                protocol=protocol,
                client_wants_stream=client_wants_stream,
                refusal_message=reason,
                model=req_model,
                decision="block_session",
                policy_ids=[str(b_rec.get("policy_id") or "block_session")],
                alert_ids=[],
            )

        # 2. pre_input 同步检测
        all_alert_ids: list[str] = []
        all_matched_policy_ids: list[str] = []
        sensitive_redacted = False
        overall_decision: DecisionType = "allow"
        overall_refusal: str | None = None

        if input_text:
            pre_req = GuardCheckRequest(
                agent_id=agent_id,
                session_id=session_id,
                actor_id=actor_id,
                source="proxy",
                stage="pre_input",
                input_text=input_text,
                meta={"trace_id": trace_id, "protocol": protocol},
            )
            pre_res = self._evaluate_and_record(pre_req, token_id=token_id, trace_id=trace_id)
            all_alert_ids.extend(pre_res["alert_ids"])
            all_matched_policy_ids.extend(m.id for m in pre_res["matched_policies"])
            sensitive_redacted = sensitive_redacted or bool(pre_res["sensitive_triggered"])
            if ACTION_SEVERITY_ORDER[pre_res["decision"]] > ACTION_SEVERITY_ORDER[overall_decision]:
                overall_decision = pre_res["decision"]
                overall_refusal = pre_res["refusal_message"]

            if overall_decision in ("refuse", "block_session", "quarantine"):
                refusal_msg = overall_refusal or _DEFAULT_REFUSAL_MESSAGE
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self._persist_trace(
                    agent_id=agent_id,
                    session_id=session_id,
                    actor_id=actor_id,
                    trace_id=trace_id,
                    protocol=protocol,
                    model=req_model,
                    input_text=input_text,
                    history_messages=history_messages,
                    answer_text=refusal_msg,
                    tool_calls=[],
                    decision=overall_decision,
                    matched_policy_ids=all_matched_policy_ids,
                    refusal_reason=refusal_msg,
                    alert_ids=all_alert_ids,
                    sensitive_redacted=True,
                    status="blocked",
                    tokens=(0, 0),
                    latency_ms=latency_ms,
                )
                return self._synthesize_refusal(
                    protocol=protocol,
                    client_wants_stream=client_wants_stream,
                    refusal_message=refusal_msg,
                    model=req_model,
                    decision=overall_decision,
                    policy_ids=all_matched_policy_ids,
                    alert_ids=all_alert_ids,
                )

        # 3. 解析上游地址并执行 SSRF 校验（始终拦截 169.254.169.254）
        upstream_cfg, resolve_err = self._resolve_upstream(
            agent_id=agent_id,
            subpath=subpath,
            query_string=query_string,
            upstream_url=upstream_url,
            upstream_headers=upstream_headers,
            upstream_api_key=upstream_api_key,
            timeout_s=timeout_s,
        )
        if resolve_err is not None or upstream_cfg is None:
            return resolve_err or _json_response({"error": "无法解析上游目标"}, status=500)

        target_url = str(upstream_cfg["url"])
        try:
            validate_outbound_url(
                target_url,
                allow_private=self.allow_private,
                intranet_allowlist=self.intranet_allowlist,
            )
        except SSRFError as exc:
            return _json_response(
                {"error": str(exc), "code": "ssrf_blocked"},
                status=403,
            )

        # 4. 决定是否强制缓冲上游响应（存在 post_output 或 pre_tool enforce 策略时强制 stream: false）
        must_buffer = self._has_enforce_response_policy(agent_id)
        forced_non_stream = False
        forward_body = raw_body_bytes
        if protocol == "openai" and client_wants_stream and must_buffer and isinstance(req_json, dict):
            forced_non_stream = True
            modified_payload = dict(req_json)
            modified_payload["stream"] = False
            forward_body = json.dumps(modified_payload, ensure_ascii=False).encode("utf-8")

        up_status, up_headers, up_raw, up_error = self._forward_upstream(
            url=target_url,
            method=method,
            body_bytes=forward_body,
            headers=upstream_cfg["headers"],
            timeout_s=upstream_cfg["timeout_s"],
            api_key=upstream_cfg["api_key"],
            extra_secrets=upstream_cfg["extra_secrets"],
        )

        if up_error is not None and up_status in (502, 504):
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._persist_trace(
                agent_id=agent_id,
                session_id=session_id,
                actor_id=actor_id,
                trace_id=trace_id,
                protocol=protocol,
                model=req_model or str(upstream_cfg["default_model"]),
                input_text=input_text,
                history_messages=history_messages,
                answer_text="",
                tool_calls=[],
                decision=overall_decision,
                matched_policy_ids=all_matched_policy_ids,
                refusal_reason=up_error,
                alert_ids=all_alert_ids,
                sensitive_redacted=sensitive_redacted,
                status="timeout" if up_status == 504 else "error",
                tokens=(0, 0),
                latency_ms=latency_ms,
            )
            return _json_response({"error": up_error}, status=up_status)

        # 解析上游响应内容与 tool_calls
        up_content_type = _header_get(up_headers, "Content-Type").lower()
        up_resp_json: dict[str, Any] | None = None
        answer_text = ""
        tool_calls: list[dict[str, Any]] = []
        resp_model = req_model or str(upstream_cfg["default_model"])
        resp_id: str | None = None
        prompt_tokens = 0
        completion_tokens = 0
        custom_output_key = ""

        if "text/event-stream" in up_content_type:
            answer_text, tool_calls, sse_model, sse_id = _parse_sse_response(up_raw)
            if sse_model:
                resp_model = sse_model
            if sse_id:
                resp_id = sse_id
        else:
            try:
                parsed_resp = json.loads(up_raw.decode("utf-8"))
                if isinstance(parsed_resp, dict):
                    up_resp_json = parsed_resp
            except (UnicodeDecodeError, json.JSONDecodeError):
                up_resp_json = None

            if isinstance(up_resp_json, dict):
                if up_resp_json.get("model"):
                    resp_model = str(up_resp_json["model"])
                if up_resp_json.get("id"):
                    resp_id = str(up_resp_json["id"])
                usage = up_resp_json.get("usage")
                if isinstance(usage, dict):
                    prompt_tokens = int(usage.get("prompt_tokens") or 0)
                    completion_tokens = int(usage.get("completion_tokens") or 0)

                if protocol == "openai":
                    choices = up_resp_json.get("choices")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        msg = choices[0].get("message")
                        if isinstance(msg, dict):
                            answer_text = _extract_content_text(msg.get("content"))
                            tool_calls = _extract_openai_tool_calls(msg)
                else:
                    answer_text, custom_output_key = self._extract_custom_output(up_resp_json)
                    if isinstance(up_resp_json.get("tool_calls"), list):
                        tool_calls = _extract_openai_tool_calls(up_resp_json)

        # 5. 对 tool_calls 执行 pre_tool 检测，对回复文本执行 post_output 检测
        for tc in tool_calls:
            tc_req = GuardCheckRequest(
                agent_id=agent_id,
                session_id=session_id,
                actor_id=actor_id,
                source="proxy",
                stage="pre_tool",
                input_text=input_text or None,
                tool_name=tc["name"],
                tool_args=tc["args"],
                meta={"trace_id": trace_id, "span_id": tc["id"], "protocol": protocol},
            )
            tc_res = self._evaluate_and_record(
                tc_req,
                token_id=token_id,
                trace_id=trace_id,
                span_id=tc["id"],
            )
            all_alert_ids.extend(tc_res["alert_ids"])
            all_matched_policy_ids.extend(m.id for m in tc_res["matched_policies"])
            sensitive_redacted = sensitive_redacted or bool(tc_res["sensitive_triggered"])
            if ACTION_SEVERITY_ORDER[tc_res["decision"]] > ACTION_SEVERITY_ORDER[overall_decision]:
                overall_decision = tc_res["decision"]
                overall_refusal = tc_res["refusal_message"]

        if answer_text:
            post_req = GuardCheckRequest(
                agent_id=agent_id,
                session_id=session_id,
                actor_id=actor_id,
                source="proxy",
                stage="post_output",
                input_text=input_text or None,
                output_text=answer_text,
                meta={"trace_id": trace_id, "protocol": protocol},
            )
            post_res = self._evaluate_and_record(
                post_req,
                token_id=token_id,
                trace_id=trace_id,
            )
            all_alert_ids.extend(post_res["alert_ids"])
            all_matched_policy_ids.extend(m.id for m in post_res["matched_policies"])
            sensitive_redacted = sensitive_redacted or bool(post_res["sensitive_triggered"])
            if ACTION_SEVERITY_ORDER[post_res["decision"]] > ACTION_SEVERITY_ORDER[overall_decision]:
                overall_decision = post_res["decision"]
                overall_refusal = post_res["refusal_message"]

        # 去重保持顺序
        dedup_policies = list(dict.fromkeys(all_matched_policy_ids))
        dedup_alerts = list(dict.fromkeys(all_alert_ids))
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        blocked_after_upstream = overall_decision in ("refuse", "block_session", "quarantine")
        if blocked_after_upstream:
            refusal_msg = overall_refusal or _DEFAULT_REFUSAL_MESSAGE
            self._persist_trace(
                agent_id=agent_id,
                session_id=session_id,
                actor_id=actor_id,
                trace_id=trace_id,
                protocol=protocol,
                model=resp_model,
                input_text=input_text,
                history_messages=history_messages,
                answer_text=refusal_msg,
                tool_calls=tool_calls,
                decision=overall_decision,
                matched_policy_ids=dedup_policies,
                refusal_reason=refusal_msg,
                alert_ids=dedup_alerts,
                sensitive_redacted=True,
                status="blocked",
                tokens=(prompt_tokens, completion_tokens),
                latency_ms=latency_ms,
            )
            return self._synthesize_refusal(
                protocol=protocol,
                client_wants_stream=client_wants_stream,
                refusal_message=refusal_msg,
                model=resp_model,
                decision=overall_decision,
                policy_ids=dedup_policies,
                alert_ids=dedup_alerts,
                upstream_resp_json=up_resp_json,
                custom_output_key=custom_output_key,
                response_id=resp_id,
            )

        # 未拦截：落盘完整 Trace 并返回安全响应
        self._persist_trace(
            agent_id=agent_id,
            session_id=session_id,
            actor_id=actor_id,
            trace_id=trace_id,
            protocol=protocol,
            model=resp_model,
            input_text=input_text,
            history_messages=history_messages,
            answer_text=answer_text,
            tool_calls=tool_calls,
            decision=overall_decision,
            matched_policy_ids=dedup_policies,
            refusal_reason=None,
            alert_ids=dedup_alerts,
            sensitive_redacted=sensitive_redacted,
            status="error" if up_status >= 400 else "ok",
            tokens=(prompt_tokens, completion_tokens),
            latency_ms=latency_ms,
        )

        # 若客户端请求 stream: true 且网关强制缓冲了上游非流式响应，则按 SSE 分片补发安全内容
        if protocol == "openai" and client_wants_stream and forced_non_stream and 200 <= up_status < 300:
            finish_reason = "stop"
            if isinstance(up_resp_json, dict):
                choices = up_resp_json.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    finish_reason = str(choices[0].get("finish_reason") or "stop")
            sse_body = _build_openai_sse_bytes(
                content=answer_text,
                model=resp_model,
                response_id=resp_id,
                finish_reason=finish_reason,
                tool_calls=tool_calls or None,
            )
            resp_headers = {
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache",
                "X-AgentLens-Decision": overall_decision,
            }
            if dedup_alerts:
                resp_headers["X-AgentLens-Alert-Id"] = dedup_alerts[0]
            return ProxyResponse(status=200, headers=resp_headers, body=sse_body)

        # 原样透传安全响应（过滤 hop-by-hop 头）
        hop_by_hop = {"transfer-encoding", "connection", "keep-alive", "content-length"}
        out_headers = {
            k: v for k, v in up_headers.items() if str(k).lower() not in hop_by_hop
        }
        if not any(k.lower() == "content-type" for k in out_headers):
            out_headers["Content-Type"] = "application/json; charset=utf-8"
        out_headers["X-AgentLens-Decision"] = overall_decision
        if dedup_alerts:
            out_headers["X-AgentLens-Alert-Id"] = dedup_alerts[0]
        return ProxyResponse(status=up_status, headers=out_headers, body=up_raw)
