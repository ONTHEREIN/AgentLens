"""独立轻量探测器 CLI（agentlens-probe）。

支持子命令：
- init: 写入配置并尝试拉取一次确定性策略快照
- enroll: 通过账号密码登录绑定本机并保存设备 Token 与策略快照
- heartbeat: 上报设备运行态，策略更新时自动拉取最新快照
- logout: 主动解绑吊销本机 Token 并清空本地凭证
- status: 输出当前配置、本地快照与服务端连通状态
- check: 实时调用 /api/guard/check（支持离线降级）
- sync: 复用 agentlens.ingest.sessions 解析多源本机日志，脱敏后增量推送至 /api/ingest/trace
- watch: 周期性执行 sync；凭证失效或设备被隔离（401/403）时以退出码 3 退出
- daemon: 心跳（资产/能力上报 + 配置下发应用）+ 可选会话增量同步循环
- agent add/list/remove: 管理自定义被控智能体（preset + 自定义读取路径）
- hook install / uninstall: 安装/卸载 Claude Code PreToolUse / PostToolUse 钩子
- hook-run: 从 stdin 读取 Hook JSON 并执行拦截判定

严禁导入 `web_demo` 或 `rich`。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import socket
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentlens.ingest import sessions as session_ingest
from agentlens.policy.redaction import redact_payload, redact_text
from agentlens.probe.client import ProbeClient, ProbeClientError
from agentlens.probe.config import (
    DEFAULT_FAIL_MODE,
    DEFAULT_SERVER_URL,
    DEFAULT_SOURCES,
    DEFAULT_TIMEOUT_S,
    VALID_FAIL_MODES,
    ProbeConfig,
    ProbeConfigError,
    config_path,
    ensure_device_id,
    load_config,
    load_snapshot,
    load_state,
    probe_home,
    save_config,
    save_state,
)
from agentlens.probe.hooks import (
    BLOCKING_DECISIONS,
    BLOCK_EXIT_CODE,
    PROBE_HOOK_MARKER,
    handle_hook_config_error,
    install_claude_code_hook,
    is_claude_code_hook_installed,
    run_hook_from_stdin,
    uninstall_claude_code_hook,
)
from agentlens.probe.custom import VALID_PRESETS, CustomAgentConfig
from agentlens.probe.heartbeat import send_heartbeat_once
from agentlens.probe.identity import read_identity

# state.json 中 pushed_hashes 的最大保留条数（超出后按插入顺序淘汰最旧条目）
PUSHED_HASHES_LIMIT = 5000

PROBE_CLI_VERSION = "0.2.0"
# `watch` 子命令在凭证失效 / 设备被隔离时的退出码（区别于普通同步失败的 1）
WATCH_EXIT_AUTH_ERROR = 3

_AGENT_DETECTION_SPECS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("claude-code", (".claude",), ("claude",)),
    ("codex", (".codex",), ("codex",)),
    ("workbuddy", (".workbuddy",), ()),
    ("opencode", (".local/share/opencode",), ("opencode",)),
    ("dsh", (".dsh",), ()),
    ("gemini-cli", (".gemini",), ("gemini",)),
    ("cursor", (".cursor",), ("cursor",)),
)


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _os_platform() -> str:
    system = platform.system()
    if system == "Darwin":
        system = "macOS"
    machine = platform.machine()
    return f"{system} {machine}".strip()


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_newer_iso(remote_ts: Any, local_ts: Any) -> bool:
    if not remote_ts or not isinstance(remote_ts, str):
        return False
    if not local_ts or not isinstance(local_ts, str):
        return True
    remote_dt = _parse_iso_dt(remote_ts)
    local_dt = _parse_iso_dt(local_ts)
    if remote_dt is not None and local_dt is not None:
        return remote_dt > local_dt
    return remote_ts.strip() != local_ts.strip()


def _parse_bool_flag(raw: str) -> bool:
    val = str(raw).strip().lower()
    if val in ("true", "1", "yes", "on"):
        return True
    if val in ("false", "0", "no", "off"):
        return False
    raise argparse.ArgumentTypeError(f"Expected boolean value (true/false), got {raw!r}")


def detect_local_agents(home: Path | str | None = None) -> list[str]:
    """检测本机已安装或存在历史会话目录的 Agent 列表（对齐 session_ingest.SOURCE_SPECS）。"""
    explicit_home = home is not None
    base_home = Path(home).expanduser().resolve() if explicit_home else Path.home().resolve()
    detected: list[str] = []
    for agent_id, rel_paths, binaries in _AGENT_DETECTION_SPECS:
        if agent_id not in session_ingest.SOURCE_SPECS:
            continue
        found = any((base_home / rel).exists() for rel in rel_paths)
        if not found and not explicit_home:
            found = any(shutil.which(binary) is not None for binary in binaries)
        if found:
            detected.append(agent_id)
    return detected


def _redact_trace(trace_dict: dict[str, Any]) -> dict[str, Any]:
    """对 Trace 内容字段执行脱敏，保留 case_id / run_id / schema_version 等结构键不变。"""
    cloned = json.loads(json.dumps(trace_dict, ensure_ascii=False))
    if isinstance(cloned.get("answer"), str):
        cloned["answer"] = redact_text(cloned["answer"])

    meta = cloned.get("meta")
    if isinstance(meta, dict):
        if isinstance(meta.get("cwd"), str):
            meta["cwd"] = redact_text(meta["cwd"])
        inputs = meta.get("input")
        if isinstance(inputs, list):
            for msg in inputs:
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    msg["content"] = redact_text(msg["content"])

    spans = cloned.get("spans")
    if isinstance(spans, list):
        for span in spans:
            if not isinstance(span, dict):
                continue
            for key in ("intent", "notes", "error"):
                if isinstance(span.get(key), str):
                    span[key] = redact_text(span[key])
            if "args" in span and span["args"] is not None:
                span["args"] = redact_payload(span["args"])
            if "raw" in span and span["raw"] is not None:
                span["raw"] = redact_payload(span["raw"])

    return cloned


def _trace_digest(trace_dict: dict[str, Any]) -> str:
    raw = json.dumps(trace_dict, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _trim_pushed_hashes(
    pushed_hashes: dict[str, str],
    pushed_at: dict[str, float] | None = None,
    *,
    limit: int | None = None,
) -> dict[str, str]:
    """按插入顺序淘汰最旧的 pushed_hashes 条目，使长度不超过 ``PUSHED_HASHES_LIMIT``。

    ``pushed_hashes`` 的值仍保持 digest 字符串，兼容既有去重逻辑；``pushed_at``
    （case_id -> 写入时间戳）同步清理孤立键。
    """
    cap = PUSHED_HASHES_LIMIT if limit is None else max(0, int(limit))
    overflow = len(pushed_hashes) - cap
    if overflow > 0:
        for stale_key in list(pushed_hashes.keys())[:overflow]:
            pushed_hashes.pop(stale_key, None)
    if isinstance(pushed_at, dict):
        for key in [k for k in pushed_at if k not in pushed_hashes]:
            pushed_at.pop(key, None)
    return pushed_hashes


def _record_pushed_hash(
    pushed_hashes: dict[str, str],
    pushed_at: dict[str, float],
    case_id: str,
    digest: str,
    *,
    now: float | None = None,
    limit: int | None = None,
) -> None:
    """记录一条已推送 trace 的摘要（标记为最新）并在超限时淘汰最旧条目。"""
    if not case_id:
        return
    # 先删除再插入，使该 case_id 在插入顺序中位于末尾（视为最近写入），供淘汰时保留
    pushed_hashes.pop(case_id, None)
    pushed_hashes[case_id] = str(digest)
    pushed_at.pop(case_id, None)
    pushed_at[case_id] = time.time() if now is None else float(now)
    _trim_pushed_hashes(pushed_hashes, pushed_at, limit=limit)


def sync_and_push(
    config: ProbeConfig,
    *,
    home: Path | str | None = None,
    sources: list[str] | None = None,
    limit_sessions: int = 20,
    sessions_home: Path | str | None = None,
    redact: bool = True,
    client: ProbeClient | None = None,
    custom_agents: list[Any] | None = None,
) -> dict[str, Any]:
    """扫描本机多源会话，脱敏后增量推送到审计端 /api/ingest/trace，记录游标防重复。

    运行时源表 = 内置 7 源 + ``custom_agents``（缺省取 ``config.custom_agents``）；
    自定义源解析出的 trace 会把 ``adapter`` / ``run_id`` / ``case_id`` /
    ``conversation_id`` 重写到自定义源命名空间后再计算摘要与去重。
    """
    target_sources = list(sources) if sources else list(config.sources)
    agents = (
        list(custom_agents)
        if custom_agents is not None
        else list(getattr(config, "custom_agents", None) or [])
    )
    scan_home = (
        Path(sessions_home).expanduser().resolve()
        if sessions_home is not None
        else Path.home().resolve()
    )
    source_table = session_ingest.build_source_table(scan_home, agents)
    for sid in target_sources:
        if sid not in source_table:
            raise ValueError(
                f"Unsupported source {sid!r}: available={sorted(source_table)}"
            )

    probe_client = client if client is not None else ProbeClient(config, home=home)
    if not config.device_id:
        ensure_device_id(config, home=home)
    hostname = socket.gethostname()
    state = load_state(home=home)
    pushed_hashes: dict[str, str] = dict(state.get("pushed_hashes") or {})
    raw_pushed_at = state.get("pushed_at")
    pushed_at: dict[str, float] = dict(raw_pushed_at) if isinstance(raw_pushed_at, dict) else {}

    total_scanned = 0
    total_pushed = 0
    total_skipped = 0
    errors: list[str] = []
    auth_error: dict[str, Any] | None = None
    per_source: dict[str, dict[str, int]] = {}

    for sid in target_sources:
        entry = source_table[sid]
        files = entry.finder(scan_home)[: max(1, int(limit_sessions))]
        is_custom = entry.kind == "custom"
        s_scanned = 0
        s_pushed = 0
        s_skipped = 0

        for file_path in files:
            if entry.preset == "opencode":
                traces = session_ingest.parse_opencode_db(
                    file_path, limit_sessions=limit_sessions
                )
            else:
                traces = entry.parser(file_path)
            for raw_trace in traces:
                trace = (
                    session_ingest.rewrite_trace_source(
                        raw_trace, source_id=sid, preset=entry.preset
                    )
                    if is_custom
                    else raw_trace
                )
                s_scanned += 1
                total_scanned += 1
                case_id = str(trace.get("case_id") or "")
                digest = _trace_digest(trace)
                if case_id and pushed_hashes.get(case_id) == digest:
                    s_skipped += 1
                    total_skipped += 1
                    continue

                if redact:
                    outbound = _redact_trace(trace)
                else:
                    outbound = dict(trace)
                    outbound["meta"] = (
                        dict(trace.get("meta"))
                        if isinstance(trace.get("meta"), dict)
                        else {}
                    )
                meta = outbound.get("meta")
                if not isinstance(meta, dict):
                    meta = {}
                    outbound["meta"] = meta
                existing_probe = meta.get("probe") if isinstance(meta.get("probe"), dict) else {}
                merged_probe = dict(existing_probe)
                merged_probe["device_id"] = config.device_id
                merged_probe["hostname"] = hostname
                merged_probe["actor_id"] = config.actor_id
                meta["probe"] = merged_probe
                try:
                    probe_client.push_trace(outbound)
                except ProbeClientError as exc:
                    if exc.status_code in (401, 403):
                        # 凭证失效或设备被隔离：后续每条都会同样失败，立即终止本轮交给调用方处理
                        auth_error = {"status_code": exc.status_code, "error": str(exc)}
                        break
                    errors.append(f"{sid}/{case_id}: {exc}")
                    continue

                if case_id:
                    _record_pushed_hash(pushed_hashes, pushed_at, case_id, digest)
                s_pushed += 1
                total_pushed += 1
            if auth_error:
                break

        per_source[sid] = {
            "files": len(files),
            "scanned": s_scanned,
            "pushed": s_pushed,
            "skipped": s_skipped,
        }
        if auth_error:
            break

    _trim_pushed_hashes(pushed_hashes, pushed_at)
    state["pushed_hashes"] = pushed_hashes
    if pushed_at:
        state["pushed_at"] = pushed_at
    else:
        state.pop("pushed_at", None)
    state["last_sync_at"] = _now_iso()
    save_state(state, home=home)

    return {
        "ok": len(errors) == 0 and auth_error is None,
        "scanned": total_scanned,
        "pushed": total_pushed,
        "skipped": total_skipped,
        "errors": errors,
        "auth_error": auth_error,
        "sources": per_source,
        "last_sync_at": state["last_sync_at"],
    }


def _detect_custom_agent(agent: CustomAgentConfig, *, scan_home: Path) -> dict[str, Any]:
    """用运行时源表对单个自定义智能体做一次检测（供 ``agent add/list`` 与 ``status`` 复用）。"""
    from agentlens.probe.custom import find_agent_files

    files, errors, expanded = find_agent_files(agent)
    table = session_ingest.build_source_table(scan_home, [agent])
    entry = table.get(agent.id)
    preset = entry.preset if entry is not None else agent.preset
    sessions_found = session_ingest._count_sessions(agent.id, files, preset)
    return {
        "agent_id": agent.id,
        "detected": len(files) > 0,
        "sessions_found": sessions_found,
        "paths": expanded,
        "errors": errors,
    }


def _heartbeat_summary(hb: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "ok": bool(hb.get("ok")),
        "probe_id": hb.get("probe_id"),
        "error": hb.get("error"),
        "config_epoch": hb.get("config_epoch"),
        "config_updated": bool(hb.get("config_updated")),
    }
    if hb.get("status_code") is not None:
        summary["status_code"] = hb.get("status_code")
    response = hb.get("response")
    if isinstance(response, dict) and response.get("server_time"):
        summary["server_time"] = response.get("server_time")
    return summary


def _drain_jobs(
    client: Any,
    config: ProbeConfig,
    probe_id: str,
    *,
    max_jobs: int = 10,
) -> list[dict[str, Any]]:
    """领取并执行当前可用任务（未启用 execution 时为空操作）。"""
    from agentlens.probe.jobs import run_next_job

    outcomes: list[dict[str, Any]] = []
    for _ in range(max(1, int(max_jobs))):
        try:
            outcome = run_next_job(client, config, probe_id=probe_id)
        except Exception as exc:  # noqa: BLE001 - 单条任务异常不中断守护循环
            outcomes.append({"ok": False, "error": str(exc)})
            break
        if outcome is None:
            break
        outcomes.append(outcome)
        if not outcome.get("leased"):
            break
    return outcomes


def run_daemon_round(
    config: ProbeConfig,
    *,
    home: Path | str | None = None,
    sessions_home: Path | str | None = None,
    sources: list[str] | None = None,
    limit_sessions: int = 20,
    redact: bool = True,
    no_sync: bool = False,
    no_jobs: bool = False,
    client: ProbeClient | None = None,
) -> tuple[dict[str, Any], ProbeConfig, bool]:
    """守护循环单轮：心跳 → 应用下发配置 →（默认且 sources 非空时）增量同步 → 执行下发任务。"""
    hb = send_heartbeat_once(
        config,
        home=home,
        sessions_home=sessions_home,
        client=client,
    )
    current = hb.get("config") if isinstance(hb.get("config"), ProbeConfig) else config
    sync_summary: dict[str, Any] | None = None
    if not no_sync and current.sources:
        try:
            sync_summary = sync_and_push(
                current,
                home=home,
                sources=sources,
                limit_sessions=limit_sessions,
                sessions_home=sessions_home,
                redact=redact,
                custom_agents=current.custom_agents,
            )
        except (ValueError, ProbeClientError) as exc:
            sync_summary = {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 单轮同步异常不中断守护循环
            sync_summary = {"ok": False, "error": str(exc)}
    job_runs: list[dict[str, Any]] = []
    if not no_jobs:
        probe_client = client if client is not None else ProbeClient(current, home=home)
        job_runs = _drain_jobs(
            probe_client, current, str(hb.get("probe_id") or "")
        )
    ok = bool(hb.get("ok")) and (sync_summary is None or bool(sync_summary.get("ok")))
    summary = {
        "ok": ok,
        "heartbeat": _heartbeat_summary(hb),
        "sync": sync_summary,
        "jobs": job_runs,
    }
    return summary, current, ok


def _handle_agent_command(args: Any, home: str | None) -> int:
    action = getattr(args, "agent_action", None)
    try:
        cfg = load_config(home=home)
    except ProbeConfigError as exc:
        _print_json({"ok": False, "error": str(exc)})
        return 1
    cfg_path = config_path(home)
    scan_home = Path.home().resolve()

    if action == "add":
        try:
            agent = CustomAgentConfig(
                id=args.id,
                name=args.name,
                preset=args.preset,
                paths=list(args.paths or []),
                glob=args.glob,
            )
        except ProbeConfigError as exc:
            _print_error(str(exc), agent_id=args.id, config_path=str(cfg_path))
            return 1
        if any(existing.id == agent.id for existing in cfg.custom_agents):
            _print_error(
                f"custom agent id already exists: {agent.id!r}",
                agent_id=agent.id,
                config_path=str(cfg_path),
            )
            return 1
        det = _detect_custom_agent(agent, scan_home=scan_home)
        if "path_not_found" in det["errors"] or "permission_denied" in det["errors"]:
            payload = {
                "ok": False,
                "error": "path validation failed: " + ", ".join(det["errors"]),
                **{k: v for k, v in det.items() if k != "agent_id"},
                "agent_id": agent.id,
                "saved": False,
                "config_path": str(cfg_path),
            }
            _print_json(payload)
            return 1
        cfg.custom_agents = [*cfg.custom_agents, agent]
        if agent.id not in cfg.sources:
            cfg.sources = [*cfg.sources, agent.id]
        warning: str | None = None
        if cfg.managed:
            warning = "managed_by_server"
        else:
            cfg.config_epoch = int(cfg.config_epoch) + 1
        try:
            saved_path = save_config(cfg, home=home)
        except OSError as exc:
            _print_error(f"failed to save config: {exc}", agent_id=agent.id)
            return 1
        payload = {
            "ok": True,
            **{k: v for k, v in det.items() if k != "agent_id"},
            "agent_id": agent.id,
            "saved": True,
            "config_path": str(saved_path),
            "config_epoch": cfg.config_epoch,
        }
        if warning:
            payload["warning"] = warning
        _print_json(payload)
        return 0

    if action == "list":
        entries: list[dict[str, Any]] = []
        for agent in cfg.custom_agents:
            det = _detect_custom_agent(agent, scan_home=scan_home)
            entries.append(
                {
                    "id": agent.id,
                    "name": agent.name,
                    "preset": agent.preset,
                    "paths": det["paths"],
                    "configured_paths": list(agent.paths),
                    "glob": agent.glob,
                    "enabled": agent.enabled,
                    "detected": det["detected"],
                    "sessions_found": det["sessions_found"],
                    "errors": det["errors"],
                }
            )
        _print_json(
            {
                "ok": True,
                "custom_agents": entries,
                "count": len(entries),
                "managed": cfg.managed,
                "config_epoch": cfg.config_epoch,
                "config_path": str(cfg_path),
            }
        )
        return 0

    if action == "remove":
        target = str(args.id)
        remaining = [agent for agent in cfg.custom_agents if agent.id != target]
        if len(remaining) == len(cfg.custom_agents):
            _print_error(
                f"unknown custom agent: {target!r}",
                agent_id=target,
                config_path=str(cfg_path),
            )
            return 1
        cfg.custom_agents = remaining
        cfg.sources = [sid for sid in cfg.sources if sid != target]
        warning = None
        if cfg.managed:
            warning = "managed_by_server"
        else:
            cfg.config_epoch = int(cfg.config_epoch) + 1
        try:
            saved_path = save_config(cfg, home=home)
        except OSError as exc:
            _print_error(f"failed to save config: {exc}", agent_id=target)
            return 1
        payload: dict[str, Any] = {
            "ok": True,
            "removed": target,
            "sources": list(cfg.sources),
            "config_epoch": cfg.config_epoch,
            "config_path": str(saved_path),
        }
        if warning:
            payload["warning"] = warning
        _print_json(payload)
        return 0

    _print_error(f"Unknown agent action: {action}")
    return 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentlens-probe",
        description="AgentLens 独立轻量终端探测器（Hook 拦截与多源会话增量上报）",
    )
    parser.add_argument(
        "--home",
        default=None,
        help="探测器本地数据目录（默认 ~/.agentlens-probe 或 AGENTLENS_PROBE_HOME）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="初始化探测器配置并拉取策略快照")
    p_init.add_argument("--server", default=DEFAULT_SERVER_URL, help="审计端 URL")
    p_init.add_argument("--token", default="", help="终端独立 X-Probe-Token")
    p_init.add_argument(
        "--fail-mode",
        default=DEFAULT_FAIL_MODE,
        choices=VALID_FAIL_MODES,
        help="审计端不可达时的降级模式",
    )
    p_init.add_argument(
        "--sources",
        nargs="+",
        default=None,
        help=f"默认采集源（默认：{' '.join(DEFAULT_SOURCES)}）",
    )
    p_init.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help="HTTP 请求超时时间（秒）",
    )

    # enroll
    p_enroll = sub.add_parser("enroll", help="通过账号密码登录绑定设备并保存凭证")
    p_enroll.add_argument("--server", default=DEFAULT_SERVER_URL, help="审计端 URL")
    p_enroll.add_argument("--username", required=True, help="登录用户名")
    p_enroll.add_argument("--password", default=None, help="登录密码")
    p_enroll.add_argument(
        "--password-stdin",
        action="store_true",
        help="从 stdin 读取登录密码",
    )
    p_enroll.add_argument("--target-actor", default="", help="管理员代绑的目标 actor_id")
    p_enroll.add_argument("--label", default="", help="设备备注名称")
    p_enroll.add_argument("--device-id", default="", help="覆盖本机 device_id")
    p_enroll.add_argument(
        "--fail-mode",
        default=DEFAULT_FAIL_MODE,
        choices=VALID_FAIL_MODES,
        help="审计端不可达时的降级模式",
    )
    p_enroll.add_argument(
        "--app-version",
        default=PROBE_CLI_VERSION,
        help="上报的探针版本号",
    )
    p_enroll.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help="HTTP 请求超时时间（秒）",
    )

    # heartbeat
    p_hb = sub.add_parser("heartbeat", help="上报设备心跳运行态并按需刷新策略快照")
    p_hb.add_argument(
        "--hook-installed",
        type=_parse_bool_flag,
        default=None,
        help="覆盖上报的 Hook 安装状态（true/false）",
    )
    p_hb.add_argument(
        "--watch-running",
        type=_parse_bool_flag,
        default=False,
        help="上报后台日志采集运行状态（true/false）",
    )
    p_hb.add_argument(
        "--app-version",
        default=PROBE_CLI_VERSION,
        help="上报的探针版本号",
    )
    p_hb.add_argument(
        "--sessions-home",
        default=None,
        help="覆盖宿主 home 目录（便于测试 Agent 检测）",
    )

    # logout
    sub.add_parser("logout", help="主动解绑并吊销本机 Token，保留 server_url 与 device_id")

    # status
    sub.add_parser("status", help="查看探测器配置、本地快照与连通状态")

    # check
    p_check = sub.add_parser("check", help="执行一次实时行为策略检测")
    p_check.add_argument("--agent", required=True, help="智能体 ID")
    p_check.add_argument("--session", default="", help="会话 ID")
    p_check.add_argument(
        "--stage",
        required=True,
        choices=("pre_input", "pre_tool", "post_output"),
        help="检测阶段",
    )
    p_check.add_argument(
        "--source",
        default="check",
        choices=("check", "hook", "probe", "proxy"),
        help="来源标识",
    )
    p_check.add_argument("--tool", default=None, help="工具名称")
    p_check.add_argument("--args-json", default=None, help="工具参数 JSON 字符串")
    p_check.add_argument("--input", dest="input_text", default=None, help="用户输入文本")
    p_check.add_argument("--output", dest="output_text", default=None, help="模型/工具输出文本")

    # sync
    p_sync = sub.add_parser("sync", help="扫描本机多源会话并增量推送至审计端")
    p_sync.add_argument("--source", action="append", dest="sources", default=None, help="指定采集源（可重复）")
    p_sync.add_argument("--limit", type=int, default=20, help="每个源最多扫描的最近会话文件数")
    p_sync.add_argument("--sessions-home", default=None, help="覆盖宿主 home 目录（便于测试）")
    p_sync.add_argument("--no-redact", action="store_true", help="禁用推送前脱敏")

    # watch
    p_watch = sub.add_parser("watch", help="定时轮询并增量推送本机多源会话")
    p_watch.add_argument("--interval", type=float, default=10.0, help="轮询间隔（秒）")
    p_watch.add_argument("--once", action="store_true", help="仅执行一轮后退出")
    p_watch.add_argument("--source", action="append", dest="sources", default=None, help="指定采集源（可重复）")
    p_watch.add_argument("--limit", type=int, default=20, help="每个源最多扫描的最近会话文件数")
    p_watch.add_argument("--sessions-home", default=None, help="覆盖宿主 home 目录（便于测试）")
    p_watch.add_argument("--no-redact", action="store_true", help="禁用推送前脱敏")

    # hook install | uninstall
    p_hook = sub.add_parser("hook", help="管理终端 Agent 实时拦截钩子")
    hook_sub = p_hook.add_subparsers(dest="hook_action", required=True)
    for action_name in ("install", "uninstall"):
        ph = hook_sub.add_parser(action_name, help=f"{action_name} 客户端钩子")
        ph.add_argument("--client", default="claude-code", choices=("claude-code",), help="客户端类型")
        ph.add_argument("--settings-path", default=None, help="自定义 settings.json 路径")
        if action_name == "install":
            ph.add_argument("--probe-command", default=None, help="自定义 probe 可执行命令")

    # hook-run
    p_hrun = sub.add_parser("hook-run", help="从 stdin 读取 Hook 载荷并执行实时拦截判定")
    p_hrun.add_argument(
        "--stage",
        required=True,
        choices=("pre_input", "pre_tool", "post_output"),
        help="Hook 阶段",
    )
    p_hrun.add_argument(
        "--hook-marker",
        default=None,
        help=f"Hook 幂等标记（由 hook install 写入，期望值 {PROBE_HOOK_MARKER}，仅用于兼容/校验）",
    )

    # daemon
    p_daemon = sub.add_parser(
        "daemon", help="心跳 + 可选会话增量同步循环（上报资产/能力并应用服务端配置）"
    )
    p_daemon.add_argument(
        "--interval",
        type=float,
        default=None,
        help="心跳/同步间隔（秒，默认取 config.heartbeat_interval_s，最小 0.5）",
    )
    p_daemon.add_argument("--once", action="store_true", help="仅执行一轮后退出")
    p_daemon.add_argument("--sessions-home", default=None, help="覆盖宿主 home 目录（便于测试）")
    p_daemon.add_argument("--source", action="append", dest="sources", default=None, help="限定同步采集源（可重复）")
    p_daemon.add_argument("--limit", type=int, default=20, help="每个源最多扫描的最近会话文件数")
    p_daemon.add_argument("--no-redact", action="store_true", help="禁用推送前脱敏")
    p_daemon.add_argument("--no-sync", action="store_true", help="仅心跳，不同步会话")
    p_daemon.add_argument("--no-jobs", action="store_true", help="不领取远端下发的任务")

    # agent add/list/remove（自定义被控智能体）
    p_agent = sub.add_parser("agent", help="管理自定义被控智能体（preset + 自定义读取路径）")
    agent_sub = p_agent.add_subparsers(dest="agent_action", required=True)
    p_agent_add = agent_sub.add_parser("add", help="新增自定义被控智能体")
    p_agent_add.add_argument("--id", required=True, help="自定义 agent id（2-32 位小写字母/数字/_-，不可与内置源冲突）")
    p_agent_add.add_argument("--name", required=True, help="展示名")
    p_agent_add.add_argument("--preset", required=True, choices=VALID_PRESETS, help="解析器 preset")
    p_agent_add.add_argument(
        "--path",
        action="append",
        dest="paths",
        required=True,
        help="读取路径（可重复；支持 ~、${VAR}、%VAR% 展开，展开后须为绝对路径）",
    )
    p_agent_add.add_argument("--glob", default=None, help="目录匹配规则（可选，缺省按 preset）")
    agent_sub.add_parser("list", help="列出自定义被控智能体及检测摘要")
    p_agent_remove = agent_sub.add_parser("remove", help="删除自定义被控智能体")
    p_agent_remove.add_argument("--id", required=True, help="要删除的自定义 agent id")

    return parser


def _configure_stdio() -> None:
    """将 stdin/stdout/stderr 统一切换为 UTF-8（errors=replace），兼容 Windows 非 UTF-8 代码页。"""
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError, AttributeError):
            # 流不支持重配置（如测试中的 StringIO 或已被包装的流）时忽略
            pass


def _read_stdin_text() -> str:
    """以 UTF-8 读取 stdin 全文（绕过 Windows 管道默认 ANSI 代码页），失败时回退到文本流。"""
    stream = sys.stdin
    buffer = getattr(stream, "buffer", None)
    if buffer is not None:
        try:
            raw = buffer.read()
            if isinstance(raw, bytes):
                return raw.decode("utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    try:
        return stream.read()
    except (OSError, ValueError):
        return ""


def _print_json(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _print_error(message: str, **extra: Any) -> None:
    payload: dict[str, Any] = {"ok": False, "error": message}
    payload.update({k: v for k, v in extra.items() if v is not None})
    _print_json(payload)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)
    home = args.home

    if args.command == "init":
        existing = load_config(home=home) if config_path(home).is_file() else ProbeConfig()
        cfg = ProbeConfig(
            server_url=args.server,
            token=args.token,
            fail_mode=args.fail_mode,
            sources=args.sources or list(DEFAULT_SOURCES),
            timeout_s=args.timeout,
            device_id=existing.device_id or str(uuid.uuid4()),
            actor_id=existing.actor_id,
            label=existing.label,
        )
        saved_path = save_config(cfg, home=home)
        client = ProbeClient(cfg, home=home)
        snapshot_ok = False
        snapshot_error: str | None = None
        policy_count = 0
        try:
            snap = client.fetch_snapshot()
            snapshot_ok = True
            policy_count = len(snap.get("policies") or [])
        except ProbeClientError as exc:
            snapshot_error = str(exc)

        _print_json(
            {
                "ok": True,
                "config_path": str(saved_path),
                "server_url": cfg.server_url,
                "device_id": cfg.device_id,
                "fail_mode": cfg.fail_mode,
                "snapshot_fetched": snapshot_ok,
                "policy_count": policy_count,
                "snapshot_error": snapshot_error,
            }
        )
        return 0

    if args.command == "enroll":
        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\r\n")
        elif args.password is not None:
            password = args.password
        else:
            sys.stderr.write("Must provide --password or --password-stdin\n")
            return 2
        if not password:
            sys.stderr.write("Password cannot be empty\n")
            return 2

        existing = load_config(home=home) if config_path(home).is_file() else ProbeConfig()
        device_id = args.device_id.strip() or existing.device_id or str(uuid.uuid4())
        label = args.label if args.label else existing.label
        hostname = socket.gethostname()
        cfg = ProbeConfig(
            server_url=args.server,
            token="",
            fail_mode=args.fail_mode,
            sources=existing.sources,
            timeout_s=args.timeout,
            device_id=device_id,
            actor_id="",
            label=label,
        )
        client = ProbeClient(cfg, home=home)
        try:
            resp = client.enroll(
                args.username,
                password,
                target_actor_id=args.target_actor,
                device_id=device_id,
                hostname=hostname,
                label=label,
                os_platform=_os_platform(),
                app_version=args.app_version,
            )
        except ProbeClientError as exc:
            sys.stderr.write(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(exc),
                        "status_code": exc.status_code,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            return 1

        cfg.token = str(resp.get("token") or "").strip()
        cfg.actor_id = str(resp.get("actor_id") or "").strip()
        cfg.device_id = str(resp.get("device_id") or device_id).strip()
        if resp.get("label") is not None and str(resp.get("label")).strip():
            cfg.label = str(resp.get("label")).strip()
        saved_path = save_config(cfg, home=home)
        snap = resp.get("snapshot") if isinstance(resp.get("snapshot"), dict) else None
        _print_json(
            {
                "ok": True,
                "config_path": str(saved_path),
                "server_url": cfg.server_url,
                "token_id": resp.get("token_id"),
                "actor_id": cfg.actor_id,
                "device_id": cfg.device_id,
                "hostname": resp.get("hostname") or hostname,
                "label": cfg.label,
                "scope": resp.get("scope"),
                "status": resp.get("status"),
                "snapshot_fetched": snap is not None,
                "policy_count": len(snap.get("policies") or []) if snap else 0,
                "policies_updated_at": resp.get("policies_updated_at"),
            }
        )
        return 0

    if args.command == "heartbeat":
        cfg = load_config(home=home)
        ensure_device_id(cfg, home=home)
        snap = load_snapshot(home=home)
        local_generated_at = snap.get("generated_at") if isinstance(snap, dict) else None
        hook_installed = (
            bool(args.hook_installed)
            if args.hook_installed is not None
            else is_claude_code_hook_installed(home=args.sessions_home)
        )
        detected_agents = detect_local_agents(home=args.sessions_home)
        payload = {
            "device_id": cfg.device_id,
            "hostname": socket.gethostname(),
            "os_platform": _os_platform(),
            "app_version": args.app_version,
            "hook_installed": hook_installed,
            "watch_running": bool(args.watch_running),
            "active_sources": list(cfg.sources),
            "detected_agents": detected_agents,
            "snapshot_synced_at": local_generated_at,
            "fail_mode": cfg.fail_mode,
        }
        client = ProbeClient(cfg, home=home)
        try:
            resp = client.heartbeat(payload)
        except ProbeClientError as exc:
            sys.stderr.write(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(exc),
                        "status_code": exc.status_code,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            return 1

        snapshot_refreshed = False
        snapshot_refresh_error: str | None = None
        policy_count = len(snap.get("policies") or []) if isinstance(snap, dict) else 0
        policies_updated_at = resp.get("policies_updated_at")
        if _is_newer_iso(policies_updated_at, local_generated_at):
            try:
                new_snap = client.fetch_snapshot()
                snapshot_refreshed = True
                policy_count = len(new_snap.get("policies") or [])
            except ProbeClientError as exc:
                snapshot_refresh_error = str(exc)

        out = dict(resp)
        out["device_id"] = cfg.device_id
        out["hook_installed"] = hook_installed
        out["watch_running"] = bool(args.watch_running)
        out["detected_agents"] = detected_agents
        out["snapshot_refreshed"] = snapshot_refreshed
        out["policy_count"] = policy_count
        if snapshot_refresh_error is not None:
            out["snapshot_refresh_error"] = snapshot_refresh_error
        _print_json(out)
        return 0

    if args.command == "logout":
        cfg = load_config(home=home)
        server_revoked = False
        server_error: str | None = None
        token_id: str | None = None
        if cfg.token:
            client = ProbeClient(cfg, home=home)
            try:
                resp = client.logout()
                server_revoked = bool(resp.get("revoked", True))
                token_id = resp.get("token_id")
            except ProbeClientError as exc:
                server_error = str(exc)

        cfg.token = ""
        cfg.actor_id = ""
        saved_path = save_config(cfg, home=home)
        _print_json(
            {
                "ok": True,
                "config_path": str(saved_path),
                "server_url": cfg.server_url,
                "device_id": cfg.device_id,
                "server_revoked": server_revoked,
                "token_id": token_id,
                "server_error": server_error,
            }
        )
        return 0

    if args.command == "status":
        try:
            cfg = load_config(home=home)
        except ProbeConfigError as exc:
            _print_error(str(exc))
            return 1
        snap = load_snapshot(home=home)
        client = ProbeClient(cfg, home=home)
        ping = client.ping()
        ident = read_identity(home=home)
        custom_entries: list[dict[str, Any]] = []
        if cfg.custom_agents:
            scan_home = Path.home().resolve()
            for agent in cfg.custom_agents:
                det = _detect_custom_agent(agent, scan_home=scan_home)
                custom_entries.append(
                    {
                        "id": agent.id,
                        "name": agent.name,
                        "preset": agent.preset,
                        "paths": det["paths"],
                        "enabled": agent.enabled,
                        "detected": det["detected"],
                        "sessions_found": det["sessions_found"],
                        "errors": det["errors"],
                    }
                )
        _print_json(
            {
                "home": str(probe_home(home)),
                "config_exists": config_path(home).is_file(),
                "probe_id": ident.get("probe_id") if ident else None,
                "server_url": cfg.server_url,
                "has_token": bool(cfg.token),
                "device_id": cfg.device_id,
                "actor_id": cfg.actor_id,
                "label": cfg.label,
                "hostname": socket.gethostname(),
                "fail_mode": cfg.fail_mode,
                "sources": cfg.sources,
                "timeout_s": cfg.timeout_s,
                "managed": cfg.managed,
                "config_epoch": cfg.config_epoch,
                "heartbeat_interval_s": cfg.heartbeat_interval_s,
                "custom_agents": custom_entries,
                "custom_agents_count": len(cfg.custom_agents),
                "local_snapshot": {
                    "present": snap is not None,
                    "schema_version": snap.get("schema_version") if snap else None,
                    "generated_at": snap.get("generated_at") if snap else None,
                    "policy_count": len(snap.get("policies") or []) if snap else 0,
                },
                "server": ping,
            }
        )
        return 0

    if args.command == "check":
        try:
            cfg = load_config(home=home)
        except ProbeConfigError as exc:
            _print_error(str(exc))
            return 1
        tool_args: Any = None
        if args.args_json is not None:
            try:
                tool_args = json.loads(args.args_json)
            except json.JSONDecodeError as exc:
                _print_error(f"Invalid --args-json: {exc}")
                return 1
        payload: dict[str, Any] = {
            "agent_id": args.agent,
            "session_id": args.session,
            "source": args.source,
            "stage": args.stage,
            "input_text": args.input_text,
            "tool_name": args.tool,
            "tool_args": tool_args,
            "output_text": args.output_text,
        }
        client = ProbeClient(cfg, home=home)
        try:
            result = client.check_guard(payload)
        except ProbeClientError as exc:
            # 1 = 调用出错（区别于 0=放行 / 2=阻断），输出结构化 JSON 而非 traceback
            _print_error(str(exc), status_code=exc.status_code)
            return 1
        _print_json(result)
        decision = str(result.get("decision") or "allow")
        return BLOCK_EXIT_CODE if decision in BLOCKING_DECISIONS else 0

    if args.command == "sync":
        try:
            cfg = load_config(home=home)
            result = sync_and_push(
                cfg,
                home=home,
                sources=args.sources,
                limit_sessions=args.limit,
                sessions_home=args.sessions_home,
                redact=not args.no_redact,
                custom_agents=cfg.custom_agents,
            )
        except ValueError as exc:
            # 配置损坏（ProbeConfigError 为其子类）或未知 source 等校验失败：结构化 JSON + exit 1
            _print_json({"ok": False, "error": str(exc)})
            return 1
        _print_json(result)
        return 0 if result["ok"] else 1

    if args.command == "watch":
        try:
            cfg = load_config(home=home)
        except ProbeConfigError as exc:
            _print_json({"ok": False, "error": str(exc)})
            return 1
        interval = max(0.5, float(args.interval))
        try:
            while True:
                try:
                    result = sync_and_push(
                        cfg,
                        home=home,
                        sources=args.sources,
                        limit_sessions=args.limit,
                        sessions_home=args.sessions_home,
                        redact=not args.no_redact,
                        custom_agents=cfg.custom_agents,
                    )
                except ValueError as exc:
                    _print_json({"ok": False, "error": str(exc)})
                    return 1
                _print_json(result)
                if result.get("auth_error"):
                    # 凭证失效 / 设备被隔离：进程自行退出（退出码 3），由托管方提示重新登录或联系管理员
                    return WATCH_EXIT_AUTH_ERROR
                if args.once:
                    return 0 if result["ok"] else 1
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0

    if args.command == "agent":
        return _handle_agent_command(args, home)

    if args.command == "daemon":
        try:
            cfg = load_config(home=home)
        except ProbeConfigError as exc:
            _print_json({"ok": False, "error": str(exc)})
            return 1
        raw_interval = args.interval if args.interval is not None else cfg.heartbeat_interval_s
        try:
            interval = max(0.5, float(raw_interval))
        except (TypeError, ValueError):
            interval = max(0.5, float(cfg.heartbeat_interval_s))
        try:
            while True:
                try:
                    summary, cfg, ok = run_daemon_round(
                        cfg,
                        home=home,
                        sessions_home=args.sessions_home,
                        sources=args.sources,
                        limit_sessions=args.limit,
                        redact=not args.no_redact,
                        no_sync=args.no_sync,
                        no_jobs=getattr(args, "no_jobs", False),
                    )
                except Exception as exc:  # noqa: BLE001 - 单轮异常不崩溃，记录后继续
                    summary = {
                        "ok": False,
                        "heartbeat": {"ok": False, "error": str(exc)},
                        "sync": None,
                    }
                    ok = False
                _print_json(summary)
                if getattr(sys.stdout, "flush", None):
                    try:
                        sys.stdout.flush()
                    except (OSError, ValueError):
                        pass
                if args.once:
                    return 0 if ok else 1
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0

    if args.command == "hook":
        try:
            if args.hook_action == "install":
                res = install_claude_code_hook(
                    settings_path=args.settings_path,
                    probe_command=getattr(args, "probe_command", None),
                    probe_home=home,
                )
                _print_json(res)
                return 0
            if args.hook_action == "uninstall":
                res = uninstall_claude_code_hook(settings_path=args.settings_path)
                _print_json(res)
                return 0
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            _print_error(str(exc))
            return 1

    if args.command == "hook-run":
        # 先读 stdin：空输入（无实际 Hook 载荷）保持既有“放行”语义，不因配置损坏阻断一切调用
        stdin_text = _read_stdin_text()
        if not stdin_text or not stdin_text.strip():
            return 0
        try:
            cfg = load_config(home=home)
        except ProbeConfigError as exc:
            # 配置损坏：能读出 fail_mode 就按它，读不出则安全默认 fail-closed → exit 2
            code, _ = handle_hook_config_error(
                exc,
                fail_mode=getattr(exc, "fail_mode", None),
                stderr=sys.stderr,
            )
            return code
        except Exception as exc:  # noqa: BLE001 - Hook 路径禁止 traceback 退出 1
            code, _ = handle_hook_config_error(exc, fail_mode=None, stderr=sys.stderr)
            return code
        code, _ = run_hook_from_stdin(args.stage, cfg, stdin_text, home=home)
        return code

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
