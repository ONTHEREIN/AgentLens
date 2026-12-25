"""独立轻量探测器 CLI（agentlens-probe）。

支持子命令：
- init: 写入配置并尝试拉取一次确定性策略快照
- status: 输出当前配置、本地快照与服务端连通状态
- check: 实时调用 /api/guard/check（支持离线降级）
- sync: 复用 agentlens.ingest.sessions 解析多源本机日志，脱敏后增量推送至 /api/ingest/trace
- watch: 周期性执行 sync
- hook install / uninstall: 安装/卸载 Claude Code PreToolUse / PostToolUse 钩子
- hook-run: 从 stdin 读取 Hook JSON 并执行拦截判定

严禁导入 `web_demo` 或 `rich`。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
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
    config_path,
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
    install_claude_code_hook,
    run_hook_from_stdin,
    uninstall_claude_code_hook,
)


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _redact_trace(trace_dict: dict[str, Any]) -> dict[str, Any]:
    """对 Trace 内容字段执行脱敏，保留 case_id / run_id / schema_version 等结构键不变。"""
    cloned = json.loads(json.dumps(trace_dict, ensure_ascii=False))
    if isinstance(cloned.get("answer"), str):
        cloned["answer"] = redact_text(cloned["answer"])

    meta = cloned.get("meta")
    if isinstance(meta, dict):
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


def sync_and_push(
    config: ProbeConfig,
    *,
    home: Path | str | None = None,
    sources: list[str] | None = None,
    limit_sessions: int = 20,
    sessions_home: Path | str | None = None,
    redact: bool = True,
    client: ProbeClient | None = None,
) -> dict[str, Any]:
    """扫描本机多源会话，脱敏后增量推送到审计端 /api/ingest/trace，记录游标防重复。"""
    target_sources = list(sources) if sources else list(config.sources)
    for sid in target_sources:
        if sid not in session_ingest.SOURCE_SPECS:
            raise ValueError(
                f"Unsupported source {sid!r}: available={sorted(session_ingest.SOURCE_SPECS)}"
            )

    scan_home = (
        Path(sessions_home).expanduser().resolve()
        if sessions_home is not None
        else Path.home().resolve()
    )
    probe_client = client if client is not None else ProbeClient(config, home=home)
    state = load_state(home=home)
    pushed_hashes: dict[str, str] = dict(state.get("pushed_hashes") or {})

    total_scanned = 0
    total_pushed = 0
    total_skipped = 0
    errors: list[str] = []
    per_source: dict[str, dict[str, int]] = {}

    for sid in target_sources:
        finder = session_ingest._SOURCE_FINDERS[sid]
        parser = session_ingest._SOURCE_PARSERS[sid]
        files = finder(scan_home)[: max(1, int(limit_sessions))]
        s_scanned = 0
        s_pushed = 0
        s_skipped = 0

        for file_path in files:
            traces = (
                session_ingest.parse_opencode_db(file_path, limit_sessions=limit_sessions)
                if sid == "opencode"
                else parser(file_path)
            )
            for trace in traces:
                s_scanned += 1
                total_scanned += 1
                case_id = str(trace.get("case_id") or "")
                digest = _trace_digest(trace)
                if case_id and pushed_hashes.get(case_id) == digest:
                    s_skipped += 1
                    total_skipped += 1
                    continue

                outbound = _redact_trace(trace) if redact else trace
                try:
                    probe_client.push_trace(outbound)
                except ProbeClientError as exc:
                    errors.append(f"{sid}/{case_id}: {exc}")
                    continue

                if case_id:
                    pushed_hashes[case_id] = digest
                s_pushed += 1
                total_pushed += 1

        per_source[sid] = {
            "files": len(files),
            "scanned": s_scanned,
            "pushed": s_pushed,
            "skipped": s_skipped,
        }

    state["pushed_hashes"] = pushed_hashes
    state["last_sync_at"] = _now_iso()
    save_state(state, home=home)

    return {
        "ok": len(errors) == 0,
        "scanned": total_scanned,
        "pushed": total_pushed,
        "skipped": total_skipped,
        "errors": errors,
        "sources": per_source,
        "last_sync_at": state["last_sync_at"],
    }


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

    return parser


def _print_json(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    home = args.home

    if args.command == "init":
        cfg = ProbeConfig(
            server_url=args.server,
            token=args.token,
            fail_mode=args.fail_mode,
            sources=args.sources or list(DEFAULT_SOURCES),
            timeout_s=args.timeout,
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
                "fail_mode": cfg.fail_mode,
                "snapshot_fetched": snapshot_ok,
                "policy_count": policy_count,
                "snapshot_error": snapshot_error,
            }
        )
        return 0

    if args.command == "status":
        cfg = load_config(home=home)
        snap = load_snapshot(home=home)
        client = ProbeClient(cfg, home=home)
        ping = client.ping()
        _print_json(
            {
                "home": str(probe_home(home)),
                "config_exists": config_path(home).is_file(),
                "server_url": cfg.server_url,
                "has_token": bool(cfg.token),
                "fail_mode": cfg.fail_mode,
                "sources": cfg.sources,
                "timeout_s": cfg.timeout_s,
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
        cfg = load_config(home=home)
        tool_args: Any = None
        if args.args_json is not None:
            try:
                tool_args = json.loads(args.args_json)
            except json.JSONDecodeError as exc:
                sys.stderr.write(f"Invalid --args-json: {exc}\n")
                return 2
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
        result = client.check_guard(payload)
        _print_json(result)
        decision = str(result.get("decision") or "allow")
        return BLOCK_EXIT_CODE if decision in BLOCKING_DECISIONS else 0

    if args.command == "sync":
        cfg = load_config(home=home)
        result = sync_and_push(
            cfg,
            home=home,
            sources=args.sources,
            limit_sessions=args.limit,
            sessions_home=args.sessions_home,
            redact=not args.no_redact,
        )
        _print_json(result)
        return 0 if result["ok"] else 1

    if args.command == "watch":
        cfg = load_config(home=home)
        interval = max(0.5, float(args.interval))
        try:
            while True:
                result = sync_and_push(
                    cfg,
                    home=home,
                    sources=args.sources,
                    limit_sessions=args.limit,
                    sessions_home=args.sessions_home,
                    redact=not args.no_redact,
                )
                _print_json(result)
                if args.once:
                    return 0 if result["ok"] else 1
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0

    if args.command == "hook":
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

    if args.command == "hook-run":
        cfg = load_config(home=home)
        stdin_text = sys.stdin.read()
        code, _ = run_hook_from_stdin(args.stage, cfg, stdin_text, home=home)
        return code

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
