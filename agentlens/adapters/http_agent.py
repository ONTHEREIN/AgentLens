"""通用 HTTP / OpenAI Chat Completions 兼容适配器（Spec §3.2）。

纯 Python 标准库（`urllib.request`）实现，零新增第三方依赖：
- `record=True`：向 `{base_url}/chat/completions` 发送标准请求，原子落盘
  `recordings_dir/<case_id>.json`（格式 `agentlens-http-v1`），并还原为 `AgentOutput`。
- `record=False`（默认）：离线回放已录制文件，确保评审与 CI 零外部联网依赖。
- `test_http_connection()`：最小探活请求，返回连通状态与延迟，严禁泄露 `api_key`。
"""

from __future__ import annotations

import json
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ..cases import Case
from ..cloud import SSRFError, validate_outbound_url
from ..paths import DATA_DIR
from ..schema import GenerateSpan, Span, TokenUsage, ToolCallSpan
from .base import AgentOutput, BaseAdapter

RECORDING_FORMAT = "agentlens-http-v1"

ROOT = DATA_DIR
DEFAULT_RECORDINGS_DIR = ROOT / "recordings" / "http"

_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([^\s\"',;]+)")
_HEADER_ENV_REF_RE = re.compile(r"^(?:(?P<prefix>Bearer\s+))?env:(?P<var>[A-Za-z_][A-Za-z0-9_]*)$", re.IGNORECASE)


class _HttpRequestError(Exception):
    def __init__(self, message: str, *, status: str = "error", latency_ms: float = 0.0) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.latency_ms = latency_ms


def _redact_secret(
    text: str,
    api_key: str | None,
    extra_secrets: list[str] | None = None,
) -> str:
    """移除错误详情中的明文 API Key、环境变量凭据与 Bearer 凭据。"""
    cleaned = str(text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    if extra_secrets:
        for secret in extra_secrets:
            if secret:
                cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


def _chat_completions_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if not url:
        raise ValueError("base_url must not be empty")
    if url.endswith("/chat/completions"):
        return url
    return f"{url}/chat/completions"


def _resolve_header_value(name: str, value: str) -> tuple[str, str | None]:
    """解析请求头中的 `env:VAR`（或 `Bearer env:VAR`）引用；普通值原样返回。"""
    m = _HEADER_ENV_REF_RE.match(value.strip())
    if not m:
        return value, None
    var = m.group("var")
    resolved = os.environ.get(var, "").strip()
    if not resolved:
        raise _HttpRequestError(
            f"header {name!r} references unset environment variable {var!r}",
            status="error",
            latency_ms=0.0,
        )
    prefix = m.group("prefix") or ""
    return f"{prefix}{resolved}", resolved


def _build_headers(
    api_key: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    resolved_secrets: list[str] = []
    if extra_headers:
        for k, v in extra_headers.items():
            key = str(k).strip()
            if key:
                resolved_val, secret = _resolve_header_value(key, str(v))
                headers[key] = resolved_val
                if secret:
                    resolved_secrets.append(secret)
    if api_key and not any(k.lower() == "authorization" for k in headers):
        headers["Authorization"] = f"Bearer {api_key}"
    return headers, resolved_secrets


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str],
    timeout_s: float,
    api_key: str | None = None,
    extra_secrets: list[str] | None = None,
) -> tuple[dict[str, Any], float]:
    try:
        validate_outbound_url(url)
    except SSRFError as exc:
        raise _HttpRequestError(str(exc), status="error", latency_ms=0.0) from exc
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    except urllib.error.HTTPError as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:  # noqa: BLE001
            err_body = ""
        if len(err_body) > 400:
            err_body = err_body[:400] + "..."
        detail = f"HTTP {exc.code} {exc.reason}".strip()
        if err_body:
            detail = f"{detail}: {err_body}"
        raise _HttpRequestError(
            _redact_secret(detail, api_key, extra_secrets),
            status="error",
            latency_ms=latency_ms,
        ) from exc
    except (TimeoutError, socket.timeout) as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        raise _HttpRequestError(
            _redact_secret(f"request timeout after {timeout_s}s: {exc}", api_key, extra_secrets),
            status="timeout",
            latency_ms=latency_ms,
        ) from exc
    except urllib.error.URLError as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise _HttpRequestError(
                _redact_secret(f"request timeout after {timeout_s}s: {reason}", api_key, extra_secrets),
                status="timeout",
                latency_ms=latency_ms,
            ) from exc
        raise _HttpRequestError(
            _redact_secret(f"network error: {reason}", api_key, extra_secrets),
            status="error",
            latency_ms=latency_ms,
        ) from exc
    except ValueError as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        raise _HttpRequestError(
            _redact_secret(f"invalid request url: {exc}", api_key, extra_secrets),
            status="error",
            latency_ms=latency_ms,
        ) from exc

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _HttpRequestError(
            _redact_secret(f"invalid JSON response: {exc}", api_key, extra_secrets),
            status="error",
            latency_ms=latency_ms,
        ) from exc

    if not isinstance(parsed, dict):
        raise _HttpRequestError(
            "unexpected response payload: expected JSON object",
            status="error",
            latency_ms=latency_ms,
        )
    return parsed, latency_ms


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _extract_content(raw_content: Any) -> str:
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


def _response_to_output(
    response: dict[str, Any],
    *,
    latency_ms: float,
    default_model: str,
    capabilities: tuple[str, ...],
    recording_path: Path,
    recorded: bool,
) -> AgentOutput:
    choices = response.get("choices")
    message: dict[str, Any] = {}
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        if isinstance(msg, dict):
            message = msg

    answer = _extract_content(message.get("content"))
    spans: list[Span] = []
    step = 1
    latency_int = max(0, int(round(latency_ms)))

    raw_tool_calls = message.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        for idx, tc in enumerate(raw_tool_calls, start=1):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            fn_name = str(fn.get("name") or tc.get("name") or "").strip() or f"tool_{idx}"
            args, schema_ok, schema_errors = _parse_tool_arguments(
                fn.get("arguments") if "arguments" in fn else tc.get("arguments")
            )
            span_id = str(tc.get("id") or f"tc-{idx}")
            spans.append(
                ToolCallSpan(
                    span_id=span_id,
                    step=step,
                    name=fn_name,
                    args=args,
                    schema_ok=schema_ok,
                    schema_errors=schema_errors,
                    t_start_ms=0.0,
                    latency_ms=latency_int,
                )
            )
            step += 1

    spans.append(
        GenerateSpan(
            span_id=f"gen-{step}",
            step=step,
            t_start_ms=0.0,
            latency_ms=latency_int,
        )
    )

    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    tokens = TokenUsage(
        prompt=max(0, prompt_tokens),
        completion=max(0, completion_tokens),
    )

    resp_model = str(response.get("model") or default_model)
    meta: dict[str, Any] = {
        "capabilities": list(capabilities),
        "recording_path": str(recording_path),
        "recorded": recorded,
        "model": resp_model,
    }
    if response.get("id"):
        meta["response_id"] = str(response["id"])

    return AgentOutput(
        status="ok",
        answer=answer,
        spans=spans,
        tokens=tokens,
        latency_ms=round(float(latency_ms), 2),
        meta=meta,
    )


class HttpAgentAdapter(BaseAdapter):
    """通用 HTTP / OpenAI Chat Completions 适配器（支持在线录制与离线回放）。"""

    def __init__(
        self,
        *,
        name: str = "http",
        base_url: str,
        model: str,
        api_key: str | None = None,
        system_prompt: str = "",
        prompt_mode: str = "append",
        timeout_s: float = 60.0,
        temperature: float = 0.0,
        extra_headers: dict[str, str] | None = None,
        recordings_dir: Path | str | None = None,
        record: bool = False,
        capabilities: tuple[str, ...] = ("generate",),
    ) -> None:
        self.name = name
        self.base_url = base_url.strip()
        self.model = model
        self.api_key = api_key
        self.system_prompt = system_prompt
        self.prompt_mode = prompt_mode if prompt_mode in ("append", "replace") else "append"
        self.timeout_s = float(timeout_s)
        self.temperature = float(temperature)
        self.extra_headers = dict(extra_headers) if extra_headers else {}
        self.recordings_dir = (
            Path(recordings_dir)
            if recordings_dir is not None
            else DEFAULT_RECORDINGS_DIR / name
        )
        self.record = bool(record)
        self.capabilities = tuple(capabilities)

    def _recording_path(self, case_id: str) -> Path:
        return self.recordings_dir / f"{case_id}.json"

    def _build_messages(self, case: Case) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        for msg in case.input.messages:
            messages.append({"role": msg.role, "content": msg.content})
        return messages

    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:  # noqa: ARG002
        rec_path = self._recording_path(case.id)

        if not self.record:
            if not rec_path.is_file():
                return AgentOutput(
                    status="error",
                    meta={
                        "error": (
                            f"http recording not found: {case.id} "
                            f"(path={rec_path}); enable record=True to capture"
                        ),
                        "capabilities": list(self.capabilities),
                    },
                )
            try:
                recording = json.loads(rec_path.read_text(encoding="utf-8"))
                if not isinstance(recording, dict):
                    raise ValueError("recording root must be a JSON object")
                fmt = recording.get("format")
                if fmt != RECORDING_FORMAT:
                    raise ValueError(
                        f"unsupported recording format: {fmt!r} (expected {RECORDING_FORMAT!r})"
                    )
                response = recording.get("response")
                if not isinstance(response, dict):
                    raise ValueError("recording missing 'response' object")
                latency_ms = float(recording.get("latency_ms") or 0.0)
                rec_model = str(recording.get("model") or self.model)
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                return AgentOutput(
                    status="error",
                    meta={
                        "error": f"http recording invalid ({rec_path.name}): {exc}",
                        "capabilities": list(self.capabilities),
                    },
                )

            return _response_to_output(
                response,
                latency_ms=latency_ms,
                default_model=rec_model,
                capabilities=self.capabilities,
                recording_path=rec_path,
                recorded=False,
            )

        # record=True：发送真实请求并原子落盘
        try:
            url = _chat_completions_url(self.base_url)
        except ValueError as exc:
            return AgentOutput(
                status="error",
                meta={
                    "error": _redact_secret(str(exc), self.api_key),
                    "capabilities": list(self.capabilities),
                },
            )

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._build_messages(case),
            "temperature": self.temperature,
        }
        extra_secrets: list[str] = []
        try:
            headers, extra_secrets = _build_headers(self.api_key, self.extra_headers)
            response, latency_ms = _post_json(
                url,
                payload,
                headers=headers,
                timeout_s=self.timeout_s,
                api_key=self.api_key,
                extra_secrets=extra_secrets,
            )
        except _HttpRequestError as exc:
            return AgentOutput(
                status=exc.status,
                latency_ms=exc.latency_ms,
                meta={
                    "error": _redact_secret(exc.message, self.api_key, extra_secrets),
                    "capabilities": list(self.capabilities),
                },
            )

        resp_model = str(response.get("model") or self.model)
        recording = {
            "format": RECORDING_FORMAT,
            "case_id": case.id,
            "model": resp_model,
            "request": payload,
            "response": response,
            "latency_ms": latency_ms,
        }
        try:
            _atomic_write_json(rec_path, recording)
        except OSError as exc:
            return AgentOutput(
                status="error",
                latency_ms=latency_ms,
                meta={
                    "error": f"failed to write recording ({rec_path}): {exc}",
                    "capabilities": list(self.capabilities),
                },
            )

        return _response_to_output(
            response,
            latency_ms=latency_ms,
            default_model=resp_model,
            capabilities=self.capabilities,
            recording_path=rec_path,
            recorded=True,
        )


def test_http_connection(
    *,
    base_url: str,
    model: str,
    api_key: str | None = None,
    timeout_s: float = 15.0,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """向 OpenAI 兼容端点发送最小探活请求，返回连通性结果（绝不泄露 api_key）。"""
    try:
        url = _chat_completions_url(base_url)
    except ValueError as exc:
        return {
            "ok": False,
            "latency_ms": 0.0,
            "model": model,
            "detail": _redact_secret(str(exc), api_key),
        }

    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
        "temperature": 0.0,
    }
    extra_secrets: list[str] = []
    try:
        headers, extra_secrets = _build_headers(api_key, extra_headers)
        response, latency_ms = _post_json(
            url,
            payload,
            headers=headers,
            timeout_s=float(timeout_s),
            api_key=api_key,
            extra_secrets=extra_secrets,
        )
    except _HttpRequestError as exc:
        return {
            "ok": False,
            "latency_ms": exc.latency_ms,
            "model": model,
            "detail": _redact_secret(exc.message, api_key, extra_secrets),
        }

    resp_model = str(response.get("model") or model)
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "model": resp_model,
        "detail": "ok",
    }
