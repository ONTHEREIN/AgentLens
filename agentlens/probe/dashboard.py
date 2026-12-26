"""AgentLens 探针多设备与 Agent 使用情况看板聚合器。

仅依赖 Python 标准库（零 `web_demo` / `rich` 依赖），保证 `agentlens/probe/` 架构隔离。
严格按探针口径聚合：
- 仅统计携带 `meta.probe` 字典的 Trace（来自 `live_chats/*.jsonl` 或显式传入列表）；
- 仅统计携带非空 `token_id` 或 `device_id` 的告警记录；
- 所有指标都先归属到具体设备行，顶部 `summary` 汇总严格等于 `devices` 明细之和。

两处与直觉不同、但直接决定数字对不对的约定：

1. **一台设备只占一行**。同一台设备每次重新登录都会轮换出一个新 Token（旧 Token 转为
   revoked），看板按 `(device_id, actor_id)` 把历代 Token 归并成一行，只展示当前这一代
   （active > quarantined > revoked，同状态取最近活跃者），历史 Token 上报的用量滚动计入该设备。
   仅签发给内网守护代理的 `scope="proxy"` 凭证不是终端设备，不纳入看板。
2. **时间窗按审计端本地时区的自然日计算**。Trace 落盘时不带时间戳，日期只体现在
   `run_id` / 文件名的 `YYYYMMDD` 里，而这个日期本来就是审计端的本地日期；若按 UTC 取"今天"，
   东八区每天 00:00–08:00 的数据会被当成"未来"而整体消失。由于 Trace 只有日粒度，
   `24h` 口径同样按自然日近似（含昨日与今日）。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

VALID_RANGES: tuple[str, ...] = ("24h", "7d", "30d")
ONLINE_THRESHOLD_SECONDS: float = 90.0
BLOCKED_ACTIONS: frozenset[str] = frozenset(
    {"block", "block_tool", "block_session", "quarantine", "refuse", "deny"}
)

# 设备状态的展示顺序：数值越小越靠前
_STATUS_ORDER: dict[str, int] = {"active": 0, "quarantined": 1, "revoked": 2}
# run_id / 文件名形如 `chat-claude-code-20261226`；取最后一个独立的 8 位数字串
_RUN_DATE_RE = re.compile(r"(?<!\d)(\d{8})(?!\d)")
_TRACE_TIMESTAMP_KEYS: tuple[str, ...] = ("created_at", "timestamp", "ts")


def _iso_utc(dt: datetime) -> str:
    return (
        dt.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_run_date(text: Any) -> date | None:
    """从 run_id / 文件名里取出日期；该日期是 Trace 落盘时审计端的本地日期。"""
    matches = _RUN_DATE_RE.findall(str(text or ""))
    if not matches:
        return None
    raw = matches[-1]
    try:
        parsed = date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        return None
    return parsed if 2000 <= parsed.year <= 2100 else None


def _range_dates(range_key: str, now_dt: datetime) -> list[date]:
    """返回时间窗覆盖的自然日（本地时区，升序）。"""
    rk = (range_key or "7d").strip().lower()
    if rk not in VALID_RANGES:
        raise ValueError(f"不支持的时间范围：{range_key!r}（仅支持 24h / 7d / 30d）")
    today = now_dt.date()
    if rk == "24h":
        start = (now_dt - timedelta(hours=24)).date()
    elif rk == "7d":
        start = today - timedelta(days=6)
    else:  # 30d
        start = today - timedelta(days=29)
    return [start + timedelta(days=offset) for offset in range((today - start).days + 1)]


def _iter_live_chat_traces(live_chats_dir: Path | None) -> Iterable[tuple[dict[str, Any], str]]:
    if live_chats_dir is None or not live_chats_dir.is_dir():
        return
    for path in sorted(live_chats_dir.glob("*.jsonl")):
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj, path.stem


def _is_terminal_token(tok: dict[str, Any]) -> bool:
    return str(tok.get("scope") or "probe").strip().lower() != "proxy"


def _device_row_from_token(tok: dict[str, Any], *, now_dt: datetime) -> dict[str, Any]:
    status = str(tok.get("status") or "active")
    last_seen_at = tok.get("last_seen_at") or None
    seen_dt = _parse_iso_utc(last_seen_at)
    online = (
        status == "active"
        and seen_dt is not None
        and (now_dt - seen_dt).total_seconds() <= ONLINE_THRESHOLD_SECONDS
    )

    active_sources = tok.get("active_sources")
    detected_agents = tok.get("detected_agents")
    return {
        "token_id": str(tok.get("token_id") or ""),
        "actor_id": str(tok.get("actor_id") or ""),
        "label": str(tok.get("label") or ""),
        "device_id": str(tok.get("device_id") or ""),
        "hostname": str(tok.get("hostname") or ""),
        "os_platform": str(tok.get("os_platform") or ""),
        "app_version": str(tok.get("app_version") or ""),
        "scope": str(tok.get("scope") or "probe"),
        "status": status,
        "online": online,
        "hook_installed": bool(tok.get("hook_installed", False)),
        "watch_running": bool(tok.get("watch_running", False)),
        "active_sources": [str(x) for x in active_sources] if isinstance(active_sources, list) else [],
        "detected_agents": [str(x) for x in detected_agents] if isinstance(detected_agents, list) else [],
        "snapshot_synced_at": tok.get("snapshot_synced_at") or None,
        "fail_mode": str(tok.get("fail_mode") or "local-cache"),
        "last_seen_at": last_seen_at,
        "created_at": tok.get("created_at") or None,
        "quarantine_reason": str(tok.get("quarantine_reason") or ""),
        "sessions": 0,
        "turns": 0,
        "tool_calls": 0,
        "alerts": 0,
        "blocked": 0,
    }


def _device_group_key(row: dict[str, Any]) -> tuple[str, str]:
    """同一台设备历代 Token 的归并键；手工签发、没有 device_id 的凭证各自成组。"""
    if row["device_id"]:
        return (row["device_id"], row["actor_id"])
    return ("", row["token_id"])


def _device_rank(row: dict[str, Any]) -> tuple[int, str, str, str]:
    """同一设备多代 Token 的排序：状态越靠前越优先，其次最近活跃 / 最近签发。"""
    return (
        -_STATUS_ORDER.get(row["status"], 9),
        str(row.get("last_seen_at") or ""),
        str(row.get("created_at") or ""),
        str(row.get("token_id") or ""),
    )


def _match_device(
    *,
    token_id: str,
    device_id: str,
    actor_id: str,
    by_token_id: dict[str, dict[str, Any]],
    by_device_actor: dict[tuple[str, str], dict[str, Any]],
    by_device_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if token_id and token_id in by_token_id:
        return by_token_id[token_id]
    if device_id and actor_id and (device_id, actor_id) in by_device_actor:
        return by_device_actor[(device_id, actor_id)]
    if device_id and device_id in by_device_id:
        return by_device_id[device_id]
    return None


def _count_tool_calls(trace: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for sp in trace.get("spans") or []:
        if isinstance(sp, dict) and sp.get("span") == "tool_call":
            names.append(str(sp.get("name") or "").strip() or "unknown")
    return names


def build_fleet_dashboard(
    probe_tokens: Sequence[dict[str, Any]],
    *,
    live_chats_dir: Path | None = None,
    traces: Iterable[dict[str, Any]] | None = None,
    alerts: Sequence[dict[str, Any]] | None = None,
    range_key: str = "7d",
    now: datetime | None = None,
    tzinfo: timezone | None = None,
) -> dict[str, Any]:
    """聚合多设备状态与 Agent 使用看板数据（严格探针口径）。

    `now` / `tzinfo` 供测试固定时间与展示时区；默认取审计端当前时间与本地时区。
    """
    tz = tzinfo or (now.astimezone().tzinfo if now is not None else datetime.now().astimezone().tzinfo)
    now_dt = (now or datetime.now(timezone.utc)).astimezone(tz)
    dates = _range_dates(range_key, now_dt)
    in_window = set(dates)

    # 一台设备一行：按 (device_id, actor_id) 归并历代 Token，取当前这一代作为展示行
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for tok in probe_tokens:
        if not isinstance(tok, dict) or not _is_terminal_token(tok):
            continue
        row = _device_row_from_token(tok, now_dt=now_dt)
        groups.setdefault(_device_group_key(row), []).append(row)

    devices: list[dict[str, Any]] = []
    by_token_id: dict[str, dict[str, Any]] = {}
    by_device_actor: dict[tuple[str, str], dict[str, Any]] = {}
    by_device_id: dict[str, dict[str, Any]] = {}
    for members in groups.values():
        current = max(members, key=_device_rank)
        devices.append(current)
        for member in members:
            if member["token_id"]:
                by_token_id[member["token_id"]] = current
        if current["device_id"]:
            pair_key = (current["device_id"], current["actor_id"])
            prev_pair = by_device_actor.get(pair_key)
            if prev_pair is None or _device_rank(current) > _device_rank(prev_pair):
                by_device_actor[pair_key] = current
            prev_did = by_device_id.get(current["device_id"])
            if prev_did is None or _device_rank(current) > _device_rank(prev_did):
                by_device_id[current["device_id"]] = current

    device_sessions: dict[str, set[str]] = {d["token_id"]: set() for d in devices}
    agent_stats: dict[str, dict[str, Any]] = {}
    agent_sessions: dict[str, set[str]] = {}
    daily_map: dict[str, dict[str, Any]] = {
        ds.isoformat(): {"date": ds.isoformat(), "sessions": 0, "tool_calls": 0, "alerts": 0, "blocked": 0}
        for ds in dates
    }
    daily_sessions: dict[str, set[str]] = {ds.isoformat(): set() for ds in dates}
    tool_counts: Counter[str] = Counter()

    def _ensure_agent(agent_id: str) -> dict[str, Any]:
        entry = agent_stats.get(agent_id)
        if entry is None:
            entry = {
                "agent_id": agent_id,
                "sessions": 0,
                "turns": 0,
                "tool_calls": 0,
                "alerts": 0,
                "share_pct": 0.0,
            }
            agent_stats[agent_id] = entry
            agent_sessions[agent_id] = set()
        return entry

    def _trace_date(trace: dict[str, Any], stem: str) -> date | None:
        meta = trace.get("meta") if isinstance(trace.get("meta"), dict) else {}
        for key in _TRACE_TIMESTAMP_KEYS:
            parsed = _parse_iso_utc(trace.get(key))
            if parsed is None:
                parsed = _parse_iso_utc(meta.get(key))
            if parsed is not None:
                return parsed.astimezone(tz).date()
        return _parse_run_date(trace.get("run_id")) or _parse_run_date(stem)

    trace_iter: list[tuple[dict[str, Any], str]] = []
    if traces is not None:
        trace_iter.extend((tr, "") for tr in traces if isinstance(tr, dict))
    trace_iter.extend(_iter_live_chat_traces(live_chats_dir))

    seen_trace_keys: set[tuple[str, str]] = set()
    for trace, stem in trace_iter:
        meta = trace.get("meta") if isinstance(trace.get("meta"), dict) else {}
        probe_meta = meta.get("probe")
        if not isinstance(probe_meta, dict):
            continue

        run_id = str(trace.get("run_id") or "")
        case_id = str(trace.get("case_id") or "")
        if case_id:
            trace_key = (run_id, case_id)
            if trace_key in seen_trace_keys:
                continue
            seen_trace_keys.add(trace_key)

        trace_date = _trace_date(trace, stem)
        if trace_date is None or trace_date not in in_window:
            continue

        target_dev = _match_device(
            token_id=str(probe_meta.get("token_id") or "").strip(),
            device_id=str(probe_meta.get("device_id") or "").strip(),
            actor_id=str(probe_meta.get("actor_id") or meta.get("actor_id") or "").strip(),
            by_token_id=by_token_id,
            by_device_actor=by_device_actor,
            by_device_id=by_device_id,
        )
        if target_dev is None:
            continue

        date_str = trace_date.isoformat()
        agent_id = str(trace.get("adapter") or meta.get("agent_source") or "unknown").strip() or "unknown"
        session_id = str(trace.get("conversation_id") or case_id or "").strip()
        tool_names = _count_tool_calls(trace)

        target_dev["turns"] += 1
        target_dev["tool_calls"] += len(tool_names)
        if session_id:
            device_sessions[target_dev["token_id"]].add(session_id)

        agent = _ensure_agent(agent_id)
        agent["turns"] += 1
        agent["tool_calls"] += len(tool_names)
        if session_id:
            agent_sessions[agent_id].add(session_id)
            daily_sessions[date_str].add(session_id)
        daily_map[date_str]["tool_calls"] += len(tool_names)
        for tool_name in tool_names:
            tool_counts[tool_name] += 1

    # 告警与拦截：只认带设备归属的记录，按同样的自然日口径归到设备与 Agent
    for alert in alerts or ():
        if not isinstance(alert, dict):
            continue
        alert_token_id = str(alert.get("token_id") or "").strip()
        alert_device_id = str(alert.get("device_id") or "").strip()
        if not alert_token_id and not alert_device_id:
            continue

        alert_dt = _parse_iso_utc(alert.get("created_at"))
        if alert_dt is None:
            continue
        alert_date = alert_dt.astimezone(tz).date()
        if alert_date not in in_window:
            continue

        target_dev = _match_device(
            token_id=alert_token_id,
            device_id=alert_device_id,
            actor_id=str(alert.get("actor_id") or "").strip(),
            by_token_id=by_token_id,
            by_device_actor=by_device_actor,
            by_device_id=by_device_id,
        )
        if target_dev is None:
            continue

        date_str = alert_date.isoformat()
        is_blocked = str(alert.get("action_taken") or "").strip().lower() in BLOCKED_ACTIONS
        agent_id = str(alert.get("agent_id") or "unknown").strip() or "unknown"

        target_dev["alerts"] += 1
        if is_blocked:
            target_dev["blocked"] += 1

        agent = _ensure_agent(agent_id)
        agent["alerts"] += 1
        daily_map[date_str]["alerts"] += 1
        if is_blocked:
            daily_map[date_str]["blocked"] += 1

    for dev in devices:
        dev["sessions"] = len(device_sessions.get(dev["token_id"], set()))
    for agent_id, agent in agent_stats.items():
        agent["sessions"] = len(agent_sessions.get(agent_id, set()))
    for date_str, bucket in daily_map.items():
        bucket["sessions"] = len(daily_sessions.get(date_str, set()))

    # summary 严格由 devices 汇总，保证前后端总数一致
    total_turns = sum(agent["turns"] for agent in agent_stats.values())
    by_agent: list[dict[str, Any]] = []
    for agent in agent_stats.values():
        agent["share_pct"] = round(agent["turns"] / total_turns * 100.0, 1) if total_turns > 0 else 0.0
        by_agent.append(agent)
    by_agent.sort(key=lambda a: (-a["tool_calls"], -a["turns"], -a["sessions"], -a["alerts"], a["agent_id"]))

    def _sort_key(dev: dict[str, Any]) -> tuple[int, int, float, float, str]:
        last_seen = _parse_iso_utc(dev["last_seen_at"])
        created = _parse_iso_utc(dev["created_at"])
        return (
            0 if dev["online"] else 1,
            _STATUS_ORDER.get(dev["status"], 9),
            -(last_seen.timestamp() if last_seen is not None else 0.0),
            -(created.timestamp() if created is not None else 0.0),
            dev["token_id"],
        )

    devices.sort(key=_sort_key)

    return {
        "range": range_key.strip().lower() if range_key else "7d",
        "generated_at": _iso_utc(now_dt),
        "timezone": tz.tzname(now_dt) or str(tz),
        "summary": {
            "total_devices": len(devices),
            "online_devices": sum(1 for d in devices if d["online"]),
            "offline_devices": sum(1 for d in devices if d["status"] == "active" and not d["online"]),
            "quarantined_devices": sum(1 for d in devices if d["status"] == "quarantined"),
            "revoked_devices": sum(1 for d in devices if d["status"] == "revoked"),
            "hook_enabled_devices": sum(1 for d in devices if d["hook_installed"] and d["status"] != "revoked"),
            "active_sessions": sum(d["sessions"] for d in devices),
            "total_turns": sum(d["turns"] for d in devices),
            "total_tool_calls": sum(d["tool_calls"] for d in devices),
            "alert_count": sum(d["alerts"] for d in devices),
            "blocked_count": sum(d["blocked"] for d in devices),
        },
        "by_agent": by_agent,
        "daily_trend": [daily_map[ds.isoformat()] for ds in dates],
        "top_tools": [
            {"tool_name": name, "count": count}
            for name, count in sorted(tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        ],
        "devices": devices,
    }
