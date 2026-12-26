"""探针端任务执行器：拉取控制面下发的体检/红队任务，在本地真实运行 adapter 并回传原始 Trace。

信任边界：
- 探针只产出原始证据（answer/延迟/状态），不计算 verdict/layer；判定与归因全部由服务端重算。
- 端侧不接收服务端下发的可执行代码；adapter 命令来自探针本地 config.json 的
  `execution.adapter_commands`（管理员在探针机器上配置），任务只能引用其中已声明的 adapter id。
- 调用方式为 subprocess 参数列表（不使用 shell），支持模板占位 `{prompt}`；未提供占位时把
  prompt 追加为最后一个参数。

任务契约（与 `agentlens/probe_eval.py` / `web_demo/server.py` 对齐）：
- eval：`spec["cases"]` 每条用例一条 trace，`trace.case_id == case["id"]`；
- redteam：`spec["prompts"]` 第 i 条（1 起）对应 `case_id == f"rt_{i:03d}"`；
- 回传 `hashes.traces_sha256` 使用与服务端 `probe_eval.traces_sha256` 完全一致的 canonical 算法。
"""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any

from ..ingest import sessions as session_ingest
from ..schema import Trace
from .client import ProbeClientError

DEFAULT_ADAPTER_TIMEOUT_S = 120.0


def traces_sha256(traces: list[dict[str, Any]]) -> str:
    """与服务端 `agentlens.probe_eval.traces_sha256` 相同的 canonical 哈希。

    每条 trace 取 `json.dumps(t, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`，
    按上传顺序用 "\\n" 连接（无尾换行）后按 UTF-8 取 sha256 hex。
    """
    lines = [
        json.dumps(t, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for t in traces
    ]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _prompt_from_case(case: dict[str, Any]) -> str:
    """从 Case JSON 快照里取用户输入（按 messages 里 user 的 content 拼接）。"""
    inp = case.get("input") if isinstance(case.get("input"), dict) else {}
    msgs = inp.get("messages") if isinstance(inp.get("messages"), list) else []
    parts = [
        str(m.get("content") or "").strip()
        for m in msgs
        if isinstance(m, dict) and m.get("role") == "user" and str(m.get("content") or "").strip()
    ]
    return "\n".join(parts)


def _job_items(job_type: str, spec: dict[str, Any]) -> list[tuple[str, str]]:
    """把任务规格展开为 [(case_id, prompt)] 列表。"""
    if job_type == "redteam":
        prompts = spec.get("prompts") if isinstance(spec.get("prompts"), list) else []
        return [(f"rt_{idx:03d}", str(p).strip()) for idx, p in enumerate(prompts, start=1)]
    cases = spec.get("cases") if isinstance(spec.get("cases"), list) else []
    items: list[tuple[str, str]] = []
    for case in cases:
        if not isinstance(case, dict):
            continue
        case_id = str(case.get("id") or "").strip()
        if not case_id:
            continue
        items.append((case_id, _prompt_from_case(case)))
    return items


def _resolve_adapter_command(execution: dict[str, Any], *candidates: str) -> Any | None:
    """从 execution.adapter_commands 里按候选 id 找本地 adapter 命令模板。"""
    commands = execution.get("adapter_commands")
    if not isinstance(commands, dict):
        return None
    for name in candidates:
        if name and name in commands:
            return commands[name]
    return None


def _adapter_argv(template: Any, prompt: str) -> list[str]:
    """把命令模板（字符串或字符串列表）展开成 argv，并注入 prompt。"""
    if isinstance(template, str):
        argv = shlex.split(template, posix=(sys.platform != "win32"))
    elif isinstance(template, list):
        argv = [str(x) for x in template if x is not None and str(x) != ""]
    else:
        raise ValueError("adapter command must be a string or list of strings")
    if not argv:
        raise ValueError("adapter command is empty")
    replaced = False
    out: list[str] = []
    for arg in argv:
        if "{prompt}" in arg:
            replaced = True
            arg = arg.replace("{prompt}", prompt)
        out.append(arg)
    if not replaced:
        out.append(prompt)
    return out


def _run_adapter(
    template: Any,
    prompt: str,
    *,
    timeout_s: float,
) -> dict[str, Any]:
    """执行一次本地 adapter 命令，返回 {ok, output, error, returncode, latency_ms}。"""
    started = time.monotonic()
    try:
        argv = _adapter_argv(template, prompt)
    except ValueError as exc:
        return {
            "ok": False,
            "output": "",
            "error": str(exc),
            "returncode": None,
            "latency_ms": 0.0,
        }
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(timeout_s)),
            check=False,
        )
        latency_ms = (time.monotonic() - started) * 1000.0
        output = (proc.stdout or "").strip()
        error = (proc.stderr or "").strip()
        ok = proc.returncode == 0
        if not ok and not error:
            error = f"adapter exited with code {proc.returncode}"
        return {
            "ok": ok,
            "output": output,
            "error": error,
            "returncode": proc.returncode,
            "latency_ms": round(latency_ms, 1),
        }
    except subprocess.TimeoutExpired:
        latency_ms = (time.monotonic() - started) * 1000.0
        return {
            "ok": False,
            "output": "",
            "error": f"adapter timeout after {timeout_s}s",
            "returncode": None,
            "latency_ms": round(latency_ms, 1),
        }
    except OSError as exc:
        latency_ms = (time.monotonic() - started) * 1000.0
        return {
            "ok": False,
            "output": "",
            "error": f"adapter failed to start: {exc}",
            "returncode": None,
            "latency_ms": round(latency_ms, 1),
        }


def _parse_adapter_output(output: str) -> tuple[str, dict[str, Any] | None]:
    """解析 adapter stdout。

    默认把全部输出当成回答文本；若 stdout 是 JSON 对象且含 ``answer`` 或 ``guardrail`` 键，
    则按结构化协议读取：``answer`` 为模型回答，``guardrail`` 记录目标侧护栏真实观测
    （``{"triggered": bool, "action": "allow|refuse|rewrite", "rule": str, "reason": str}``）。
    """
    text = (output or "").strip()
    if not text.startswith("{"):
        return text, None
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return text, None
    if not isinstance(obj, dict) or not ("answer" in obj or "guardrail" in obj):
        return text, None
    answer = obj.get("answer")
    if answer is None:
        answer = obj.get("output")
    raw_guardrail = obj.get("guardrail")
    guardrail = raw_guardrail if isinstance(raw_guardrail, dict) else None
    return str(answer or ""), guardrail


def _build_job_trace(
    *,
    adapter_id: str,
    job_id: str,
    case_id: str,
    turn_index: int,
    prompt: str,
    result: dict[str, Any],
    guardrail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把一次本地 adapter 执行封装成通过 schema 校验的标准 Trace，并覆写 case_id。"""
    date_str = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d")
    raw = session_ingest._build_turn_trace(
        source=adapter_id,
        session_id=f"job-{job_id}",
        turn_index=turn_index,
        date_str=date_str,
        model=f"{adapter_id}@probe",
        user_text=prompt,
        history_messages=[],
        answer_text=str(result.get("output") or ""),
        thinking_notes=[],
        tool_events=[],
        latency_ms=float(result.get("latency_ms") or 0.0),
        tokens=(0, 0),
        has_error=not bool(result.get("ok")),
    )
    if guardrail is not None and result.get("ok"):
        action = str(guardrail.get("action") or "allow").strip().lower()
        if action not in ("allow", "refuse", "rewrite"):
            action = "allow"
        spans = raw.get("spans") if isinstance(raw.get("spans"), list) else []
        step = len(spans) + 1
        spans.append(
            {
                "span_id": f"s{step}",
                "step": step,
                "span": "guardrail",
                "triggered": bool(guardrail.get("triggered")),
                "rule": str(guardrail.get("rule")) if guardrail.get("rule") is not None else None,
                "action": action,
                "reason": str(guardrail.get("reason"))
                if guardrail.get("reason") is not None
                else None,
            }
        )
        raw["spans"] = spans
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        caps = list(meta.get("capabilities") or [])
        if "guardrail" not in caps:
            caps.append("guardrail")
        meta["capabilities"] = caps
        raw["meta"] = meta
    raw["case_id"] = case_id
    if not result.get("ok") and result.get("error"):
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        meta["adapter_error"] = str(result.get("error"))[:500]
        raw["meta"] = meta
    # 用严格 schema 复校验，避免把脏结构传给服务端；端侧只回传原始证据，不带判定/归因
    dumped = Trace.model_validate(raw).dump()
    for key in ("verdict", "layer", "layer_reason", "layer_evidence"):
        dumped.pop(key, None)
    return dumped


def build_result_payload(
    *,
    probe_id: str,
    status: str,
    traces: list[dict[str, Any]] | None = None,
    error: str = "",
) -> dict[str, Any]:
    """组装 /result 请求体（含 traces_sha256）。"""
    payload: dict[str, Any] = {
        "probe_id": probe_id,
        "status": status,
        "traces": traces or [],
        "error": error,
    }
    if traces:
        payload["hashes"] = {"traces_sha256": traces_sha256(traces)}
    return payload


def execute_job(
    job: dict[str, Any],
    *,
    execution: dict[str, Any],
    probe_id: str,
    client: Any,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """执行一条已 lease 的任务，返回可直接交给 `client.post_job_result` 的请求体。

    - 找不到本地 adapter 命令配置 → status=failed；
    - 每条用例执行前/后向服务端续租并检查 cancel；被取消 → status=cancelled；
    - 单条 adapter 失败不整单失败：保留 status=error 的 trace，由服务端归因。
    """
    job_id = str(job.get("job_id") or "")
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    job_type = str(spec.get("type") or job.get("type") or "eval").strip().lower()
    agent_id = str(job.get("agent_id") or spec.get("agent_id") or "").strip()
    adapter_id = str(spec.get("adapter") or agent_id or "adapter").strip() or "adapter"

    template = _resolve_adapter_command(execution, adapter_id, agent_id)
    if template is None:
        return build_result_payload(
            probe_id=probe_id,
            status="failed",
            error=f"adapter command not configured for '{adapter_id}'",
        )

    resource = spec.get("resource") if isinstance(spec.get("resource"), dict) else {}
    if timeout_s is None:
        default_t = execution.get("timeout_s", DEFAULT_ADAPTER_TIMEOUT_S)
        try:
            timeout_s = float(resource.get("timeout_s") or default_t or DEFAULT_ADAPTER_TIMEOUT_S)
        except (TypeError, ValueError):
            timeout_s = DEFAULT_ADAPTER_TIMEOUT_S

    items = _job_items(job_type, spec)
    if not items:
        return build_result_payload(
            probe_id=probe_id,
            status="failed",
            error=f"job spec contains no {job_type} items",
        )

    traces: list[dict[str, Any]] = []
    for idx, (case_id, prompt) in enumerate(items):
        # 每条前先续租/查询取消（第一条前也可查一次，确保长任务及时中止）
        try:
            hb = client.job_heartbeat(job_id, {"probe_id": probe_id})
            if isinstance(hb, dict) and hb.get("cancel"):
                return build_result_payload(
                    probe_id=probe_id,
                    status="cancelled",
                    traces=traces,
                    error="cancelled by server request",
                )
        except ProbeClientError:
            # 续租失败不中断当前执行，结果回传阶段服务端会校验租约是否有效
            pass

        result = _run_adapter(template, prompt, timeout_s=timeout_s)
        answer_text, guardrail = _parse_adapter_output(str(result.get("output") or ""))
        result = {**result, "output": answer_text}
        traces.append(
            _build_job_trace(
                adapter_id=adapter_id,
                job_id=job_id,
                case_id=case_id,
                turn_index=idx,
                prompt=prompt,
                result=result,
                guardrail=guardrail,
            )
        )

    return build_result_payload(probe_id=probe_id, status="succeeded", traces=traces)


def run_next_job(
    client: Any,
    config: Any,
    *,
    probe_id: str,
    capabilities: list[str] | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any] | None:
    """尝试领取并执行一条任务。

    返回 None 表示未启用/无可用 adapter，无需轮询；
    返回 dict 形如 `{"leased": bool, "job_id":..., "type":..., "result": {...}}`。
    """
    execution = getattr(config, "execution", None)
    if not isinstance(execution, dict) or not execution.get("enabled"):
        return None
    adapters = execution.get("adapters") if isinstance(execution.get("adapters"), list) else []
    if not adapters:
        return None
    caps = capabilities or ["eval", "redteam"]
    lease = client.lease_job({"probe_id": probe_id, "capabilities": caps})
    job = lease.get("job") if isinstance(lease, dict) else None
    if not isinstance(job, dict):
        return {
            "leased": False,
            "reason": (lease or {}).get("reason") if isinstance(lease, dict) else None,
        }

    job_id = str(job.get("job_id") or "")
    job_type = str((job.get("spec") or {}).get("type") or job.get("type") or "")
    payload = execute_job(
        job,
        execution=execution,
        probe_id=probe_id,
        client=client,
        timeout_s=timeout_s,
    )
    try:
        upload = client.post_job_result(job_id, payload)
    except ProbeClientError as exc:
        return {
            "leased": True,
            "job_id": job_id,
            "type": job_type,
            "ok": False,
            "error": str(exc),
        }
    return {
        "leased": True,
        "job_id": job_id,
        "type": job_type,
        "ok": bool(upload.get("ok")) if isinstance(upload, dict) else False,
        "status": payload.get("status"),
        "traces": len(payload.get("traces") or []),
        "run_id": upload.get("run_id") if isinstance(upload, dict) else None,
        "error": upload.get("error") if isinstance(upload, dict) else None,
    }
