"""终端 Agent 实时 Hook 安装器与执行器（Claude Code PreToolUse / PostToolUse）。

严禁导入 `web_demo` 或 `rich`。
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, TextIO

from agentlens.probe.client import ProbeClient, ProbeClientError
from agentlens.probe.config import ENV_PROBE_HOME, VALID_FAIL_MODES, ProbeConfig

PROBE_HOOK_MARKER = "agentlens-probe-hook"
ENV_EVAL_TOKEN = "AGENTLENS_EVAL_TOKEN"
ENV_EVAL_RUN_ID = "AGENTLENS_EVAL_RUN_ID"
EVAL_TOKEN_HEADER = "X-AgentLens-Eval-Token"
HOOK_EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse")
BLOCKING_DECISIONS = frozenset({"refuse", "block_session", "quarantine"})
BLOCK_EXIT_CODE = 2


def default_claude_settings_path(home: Path | str | None = None) -> Path:
    base = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    return base / ".claude" / "settings.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _has_marker(item: Any) -> bool:
    return PROBE_HOOK_MARKER in json.dumps(item, ensure_ascii=False)


def _is_windows() -> bool:
    return os.name == "nt"


def _join_args(args: list[str]) -> str:
    """按当前平台规则拼接参数：POSIX 用 shlex.quote，Windows 用 list2cmdline。"""
    if _is_windows():
        return subprocess.list2cmdline(args)
    return " ".join(shlex.quote(arg) for arg in args)


def _build_hook_command(
    stage: str,
    *,
    probe_command: str | None = None,
    probe_home: Path | str | None = None,
) -> str:
    """生成跨平台参数式 Hook 命令（不再使用 POSIX 的 `VAR=val` 内联环境变量前缀）。

    形如::

        <probe_cmd> [--home <probe_home>] hook-run --stage <stage> --hook-marker agentlens-probe-hook

    `--hook-marker` 让 `PROBE_HOOK_MARKER` 始终出现在命令中，使 `_has_marker`
    的幂等去重/卸载逻辑继续有效。
    """
    tail: list[str] = []
    if probe_home is not None:
        # 用 os.path（而非 pathlib.Path）解析，避免平台分支在测试 mock os.name 时选错 Path 类
        resolved_home = os.path.realpath(os.path.expanduser(str(probe_home)))
        tail.extend(["--home", resolved_home])
    tail.extend(["hook-run", "--stage", stage, "--hook-marker", PROBE_HOOK_MARKER])

    if probe_command and probe_command.strip():
        # 自定义命令可能是带参数或带空格的原始命令串，整体作为前缀保留，仅引用附加参数
        return f"{probe_command.strip()} {_join_args(tail)}"

    found = shutil.which("agentlens-probe")
    if found:
        base = [found]
    else:
        base = [sys.executable, "-m", "agentlens.probe"]
    return _join_args([*base, *tail])


def install_claude_code_hook(
    *,
    settings_path: Path | str | None = None,
    home: Path | str | None = None,
    probe_command: str | None = None,
    probe_home: Path | str | None = None,
) -> dict[str, Any]:
    """在 Claude Code settings.json 中幂等安装 UserPromptSubmit / PreToolUse / PostToolUse 钩子，保留既有配置。"""
    target = (
        Path(settings_path).expanduser().resolve()
        if settings_path is not None
        else default_claude_settings_path(home)
    )
    data: dict[str, Any] = {}
    if target.is_file():
        raw = target.read_text(encoding="utf-8")
        if raw.strip():
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"{target} is not a JSON object")
            data = parsed

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{target} hooks field is not a JSON object")

    stage_by_event = {
        "UserPromptSubmit": "pre_input",
        "PreToolUse": "pre_tool",
        "PostToolUse": "post_output",
    }

    for event_name, stage in stage_by_event.items():
        entries = hooks.setdefault(event_name, [])
        if not isinstance(entries, list):
            raise ValueError(f"{target} hooks.{event_name} field is not a list")
        # 幂等去重：先移除旧的 probe hook，保留用户自定义 hook
        entries[:] = [item for item in entries if not _has_marker(item)]
        entries.append(
            {
                "matcher": "",
                "hooks": [
                    {
                        "type": "command",
                        "command": _build_hook_command(
                            stage,
                            probe_command=probe_command,
                            probe_home=probe_home,
                        ),
                    }
                ],
            }
        )

    _atomic_write_json(target, data)
    return {
        "ok": True,
        "installed": True,
        "settings_path": str(target),
        "events": list(HOOK_EVENTS),
        "marker": PROBE_HOOK_MARKER,
    }


def uninstall_claude_code_hook(
    *,
    settings_path: Path | str | None = None,
    home: Path | str | None = None,
) -> dict[str, Any]:
    """从 Claude Code settings.json 中卸载 agentlens-probe 钩子，保留用户既有配置。"""
    target = (
        Path(settings_path).expanduser().resolve()
        if settings_path is not None
        else default_claude_settings_path(home)
    )
    if not target.is_file():
        return {
            "ok": True,
            "installed": False,
            "removed": 0,
            "settings_path": str(target),
        }
    raw = target.read_text(encoding="utf-8")
    if not raw.strip():
        return {
            "ok": True,
            "installed": False,
            "removed": 0,
            "settings_path": str(target),
        }
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{target} is not a JSON object")
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return {
            "ok": True,
            "installed": False,
            "removed": 0,
            "settings_path": str(target),
        }

    removed = 0
    for event_name in HOOK_EVENTS:
        entries = hooks.get(event_name)
        if not isinstance(entries, list):
            continue
        before = len(entries)
        entries[:] = [item for item in entries if not _has_marker(item)]
        removed += before - len(entries)

    if removed > 0:
        _atomic_write_json(target, data)

    return {
        "ok": True,
        "installed": False,
        "removed": removed,
        "settings_path": str(target),
    }


def is_claude_code_hook_installed(
    *,
    settings_path: Path | str | None = None,
    home: Path | str | None = None,
) -> bool:
    target = (
        Path(settings_path).expanduser().resolve()
        if settings_path is not None
        else default_claude_settings_path(home)
    )
    if not target.is_file():
        return False
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return False
    for event_name in HOOK_EVENTS:
        entries = hooks.get(event_name)
        if isinstance(entries, list) and any(_has_marker(item) for item in entries):
            return True
    return False


def _serialize_output(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def parse_claude_hook_stdin(stage: str, stdin_text: str) -> dict[str, Any]:
    """解析 Claude Code Hook 标准输入 JSON 为 GuardCheckRequest 负载。"""
    if stage not in ("pre_input", "pre_tool", "post_output"):
        raise ValueError(
            f"Unsupported hook stage {stage!r}: expected 'pre_input', 'pre_tool', or 'post_output'"
        )
    raw = json.loads(stdin_text)
    if not isinstance(raw, dict):
        raise ValueError("Hook stdin payload must be a JSON object")

    session_id = str(raw.get("session_id") or raw.get("sessionId") or "")
    agent_id = str(raw.get("agent_id") or "claude-code")

    meta: dict[str, Any] = {
        "hook_event": str(raw.get("hook_event_name") or stage),
    }
    if raw.get("cwd"):
        meta["cwd"] = str(raw["cwd"])

    if stage == "pre_input":
        prompt_val: Any = None
        for key in ("prompt", "user_prompt", "input", "message"):
            if key in raw and raw[key] is not None:
                prompt_val = raw[key]
                break
        return {
            "agent_id": agent_id,
            "session_id": session_id,
            "source": "hook",
            "stage": "pre_input",
            "input_text": _serialize_output(prompt_val),
            "meta": meta,
        }

    tool_name = str(raw.get("tool_name") or raw.get("toolName") or "")
    tool_input = raw.get("tool_input") if "tool_input" in raw else raw.get("toolInput")
    tool_response = (
        raw.get("tool_response") if "tool_response" in raw else raw.get("toolResponse")
    )

    payload: dict[str, Any] = {
        "agent_id": agent_id,
        "session_id": session_id,
        "source": "hook",
        "stage": stage,
        "tool_name": tool_name or None,
        "tool_args": tool_input,
        "meta": meta,
    }
    if stage == "post_output":
        payload["output_text"] = _serialize_output(tool_response)
    return payload


def _emit_stderr(err_stream: TextIO, message: str) -> None:
    """向 stderr 写入一行带前缀的提示；写入失败不得反过来影响拦截决策。"""
    try:
        err_stream.write(f"[agentlens-probe] {message}\n")
    except Exception:  # noqa: BLE001 - stderr 写入失败时仍要返回正确的退出码
        pass


def _normalize_fail_mode(fail_mode: Any) -> str:
    mode = str(fail_mode or "").strip().lower()
    return mode if mode in VALID_FAIL_MODES else "fail-closed"


def handle_hook_config_error(
    exc: BaseException,
    *,
    fail_mode: str | None = None,
    stderr: TextIO | None = None,
) -> tuple[int, dict[str, Any]]:
    """配置加载失败时的受控收口：读不出 fail_mode 或为 fail-closed 时阻断（exit 2）。

    返回 (退出码, 结果字典)，绝不向上抛异常/打印 traceback。
    """
    err_stream = stderr if stderr is not None else sys.stderr
    mode = _normalize_fail_mode(fail_mode)
    if mode == "fail-closed":
        reason = f"探测器配置损坏，按 fail-closed 阻断：{exc}"
        _emit_stderr(err_stream, reason)
        return BLOCK_EXIT_CODE, {
            "decision": "refuse",
            "refusal_message": f"[agentlens-probe] {reason}",
            "error": str(exc),
            "fail_mode": mode,
        }
    _emit_stderr(err_stream, f"探测器配置损坏，按 {mode} 放行：{exc}")
    return 0, {
        "decision": "allow",
        "offline": True,
        "skipped": True,
        "reason": "config_error",
        "error": str(exc),
        "fail_mode": mode,
    }


def _extract_policy_ids(result: dict[str, Any]) -> list[str]:
    raw_matched = result.get("matched_policies")
    if not isinstance(raw_matched, list):
        return []
    ids: list[str] = []
    seen: set[str] = set()
    for item in raw_matched:
        pid = ""
        if isinstance(item, dict):
            pid = str(item.get("id") or "").strip()
        elif isinstance(item, str):
            pid = item.strip()
        if pid and pid not in seen:
            seen.add(pid)
            ids.append(pid)
    return ids


def _format_policy_block_marker(
    decision: str,
    reason: str,
    matched_policies: dict[str, Any] | list[Any] | None = None,
) -> str:
    policy_ids = _extract_policy_ids({"matched_policies": matched_policies})
    if policy_ids:
        return f"[agentlens-probe policy={','.join(policy_ids)} decision={decision}] {reason}"
    return f"[agentlens-probe decision={decision}] {reason}"


def run_hook_from_stdin(
    stage: str,
    config: ProbeConfig,
    stdin_text: str,
    *,
    home: Path | str | None = None,
    client: ProbeClient | None = None,
    stderr: TextIO | None = None,
) -> tuple[int, dict[str, Any]]:
    """执行一次 Hook 检测：拦截决策返回退出码 2 并将拒答理由写入 stderr，否则返回 0。

    顶层收口约定（Claude Code 只把退出码 2 当阻断，1 是非阻断错误，因此绝不能裸抛异常）：
    - 401/403：恒定写 stderr 并返回 2（探针凭证失效/被隔离，禁止 fail-open 绕过）；
    - 其他 ProbeClientError：按 fail_mode 决策（fail-closed → 2 阻断，否则 0 跳过）；
    - 其他未预期异常：按 fail_mode 决策（fail-closed → 2，否则 0），写 stderr 但无 traceback。
    """
    err_stream = stderr if stderr is not None else sys.stderr
    if not stdin_text or not stdin_text.strip():
        return 0, {"decision": "allow", "skipped": True, "reason": "empty_stdin"}

    try:
        payload = parse_claude_hook_stdin(stage, stdin_text)
    except (json.JSONDecodeError, ValueError) as exc:
        if config.fail_mode == "fail-closed":
            msg = f"[agentlens-probe] 无法解析 Hook 输入，按 fail-closed 阻断：{exc}"
            err_stream.write(msg + "\n")
            return BLOCK_EXIT_CODE, {"decision": "refuse", "refusal_message": msg}
        return 0, {"decision": "allow", "skipped": True, "reason": f"invalid_stdin: {exc}"}

    eval_token = (os.environ.get(ENV_EVAL_TOKEN) or "").strip()
    eval_run_id = (os.environ.get(ENV_EVAL_RUN_ID) or "").strip()
    if eval_run_id:
        meta = payload.get("meta")
        if not isinstance(meta, dict):
            meta = {}
            payload["meta"] = meta
        meta["eval_run_id"] = eval_run_id

    try:
        probe_client = client if client is not None else ProbeClient(config, home=home)
        if eval_token:
            result = probe_client.check_guard(
                payload,
                extra_headers={EVAL_TOKEN_HEADER: eval_token},
            )
        else:
            result = probe_client.check_guard(payload)
        if not isinstance(result, dict):
            raise TypeError(f"guard check returned {type(result).__name__}, expected dict")
    except ProbeClientError as exc:
        status = getattr(exc, "status_code", None)
        if status in (401, 403):
            # 401/403 表示凭证无效或已被隔离：恒定阻断（exit 2），不受 fail_mode 影响
            auth_decision = "quarantine" if status == 403 else "refuse"
            label = "主体已被隔离或权限被拒" if status == 403 else "探测器凭证无效或已失效"
            reason = f"{label}（HTTP {status}），操作已被强制阻断。"
            msg = f"[agentlens-probe error=http_{status} decision={auth_decision}] {reason}"
            try:
                err_stream.write(msg + "\n")
            except Exception:  # noqa: BLE001 - stderr 写入失败仍须返回阻断退出码
                pass
            return BLOCK_EXIT_CODE, {
                "decision": auth_decision,
                "refusal_message": msg,
                "blocked_reason": str(exc),
                "status_code": status,
            }
        if config.fail_mode == "fail-closed":
            msg = f"[agentlens-probe] 审计检测失败，按 fail-closed 阻断：{exc}"
            err_stream.write(msg + "\n")
            return BLOCK_EXIT_CODE, {"decision": "refuse", "refusal_message": msg}
        return 0, {"decision": "allow", "skipped": True, "reason": f"probe_error: {exc}"}
    except Exception as exc:  # noqa: BLE001 - Hook 顶层收口，禁止 traceback 退出 1
        mode = _normalize_fail_mode(getattr(config, "fail_mode", None))
        detail = f"{type(exc).__name__}: {exc}"
        if mode == "fail-closed":
            reason = f"执行 Hook 判定时发生未预期异常，按 fail-closed 阻断：{detail}"
            _emit_stderr(err_stream, reason)
            return BLOCK_EXIT_CODE, {
                "decision": "refuse",
                "refusal_message": f"[agentlens-probe] {reason}",
                "error": str(exc),
                "fail_mode": mode,
            }
        _emit_stderr(err_stream, f"执行 Hook 判定时发生未预期异常，按 {mode} 放行：{detail}")
        return 0, {
            "decision": "allow",
            "offline": True,
            "error": str(exc),
            "fail_mode": mode,
        }

    decision = str(result.get("decision") or "allow")

    if decision in BLOCKING_DECISIONS:
        reason = (
            result.get("refusal_message")
            or result.get("blocked_reason")
            or f"操作已被 AgentLens 安全策略拦截（decision={decision}）。"
        )
        try:
            err_stream.write(
                _format_policy_block_marker(decision, str(reason), result.get("matched_policies"))
                + "\n"
            )
        except Exception:  # noqa: BLE001 - stderr 写入失败仍须返回正确退出码
            pass
        return BLOCK_EXIT_CODE, result

    return 0, result
