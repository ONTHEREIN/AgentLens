"""探针心跳：资产/能力清单组装、POST /api/probe/heartbeat 上报与服务端配置下发应用。

纯标准库 + 既有依赖，严禁导入 ``web_demo`` 或 ``rich``。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentlens.ingest import sessions as session_ingest
from agentlens.probe.client import ProbeClient, ProbeClientError
from agentlens.probe.config import (
    ProbeConfig,
    ProbeConfigError,
    load_snapshot,
    save_config,
)
from agentlens.probe.identity import (
    host_fingerprint,
    load_or_create_identity,
    probe_version,
)

# 服务端 managed 配置下发时允许覆盖的字段（server_url/token/fail_mode/timeout_s 保留本地值）
MANAGED_CONFIG_FIELDS: tuple[str, ...] = (
    "sources",
    "custom_agents",
    "execution",
    "heartbeat_interval_s",
)


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _snapshot_version(home: Path | str | None) -> str:
    snapshot = load_snapshot(home=home)
    if not isinstance(snapshot, dict):
        return ""
    for key in ("version", "snapshot_version", "policy_snapshot_version", "generated_at"):
        value = snapshot.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _execution_info(config: ProbeConfig) -> tuple[list[str], list[str]]:
    """返回 (capabilities, adapters)：仅当 execution.enabled 且有 adapter 白名单时声明 eval/redteam。"""
    capabilities = ["guard", "sync"]
    execution = config.execution if isinstance(config.execution, dict) else {}
    raw_adapters = execution.get("adapters") or []
    adapters = [str(a).strip() for a in raw_adapters if str(a).strip()]
    if execution.get("enabled") and adapters:
        capabilities.extend(["eval", "redteam"])
        return capabilities, adapters
    return capabilities, []


def build_agents(
    config: ProbeConfig,
    *,
    home: Path | str | None = None,
    root: Path | str | None = None,
    sessions_home: Path | str | None = None,
) -> list[dict[str, Any]]:
    """按 spec §5.1 将探测结果映射为心跳 ``agents`` 清单。"""
    scan_home = (
        Path(sessions_home).expanduser().resolve()
        if sessions_home is not None
        else Path.home().resolve()
    )
    workspace_root = Path(root).expanduser().resolve() if root is not None else Path.cwd()
    custom_agents = list(getattr(config, "custom_agents", None) or [])
    try:
        items = session_ingest.detect_session_sources(
            workspace_root,
            home=scan_home,
            custom_agents=custom_agents,
        )
    except Exception:  # noqa: BLE001 - 资产探测失败不应导致心跳不可用
        items = []

    agents: list[dict[str, Any]] = []
    execution = config.execution if isinstance(config.execution, dict) else {}
    exec_enabled = bool(execution.get("enabled")) and bool(execution.get("adapters") or [])
    adapter_commands = execution.get("adapter_commands")
    command_keys = (
        [str(k) for k in adapter_commands.keys()]
        if isinstance(adapter_commands, dict)
        else []
    )

    def _agent_executable(agent_id: str, preset: str) -> bool:
        """有本地真实执行命令、且命令 key 能对应到该 agent（相等或前缀如 claude-code-cli）。"""
        if not exec_enabled or not command_keys:
            return False
        for key in command_keys:
            for base in (agent_id, preset):
                if base and (
                    key == base or key.startswith(base + "-") or key.startswith(base + "_")
                ):
                    return True
        return False

    for item in items:
        custom = bool(item.get("custom"))
        agents.append(
            {
                "agent_id": str(item.get("id") or ""),
                "kind": "custom" if custom else "builtin",
                "preset": str(item.get("preset") or item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "detected": bool(item.get("detected")),
                "sessions_found": int(item.get("sessions_found") or 0),
                "paths": [str(p) for p in (item.get("paths") or [])],
                "supports_hook": bool(item.get("supports_hook")),
                "hook_enabled": bool(item.get("hook_enabled")),
                "executable": _agent_executable(
                    str(item.get("id") or ""), str(item.get("preset") or "")
                ),
                "errors": [str(e) for e in (item.get("errors") or [])],
            }
        )
    return agents


def build_heartbeat_payload(
    config: ProbeConfig,
    *,
    probe_id: str,
    home: Path | str | None = None,
    root: Path | str | None = None,
    sessions_home: Path | str | None = None,
) -> dict[str, Any]:
    """组装 ``POST /api/probe/heartbeat`` 请求体（spec §5.1）。"""
    capabilities, adapters = _execution_info(config)
    return {
        "probe_id": str(probe_id),
        "probe_version": probe_version(),
        "host": host_fingerprint(),
        "capabilities": capabilities,
        "adapters": adapters,
        "config_epoch": int(getattr(config, "config_epoch", 0) or 0),
        "policy_snapshot_version": _snapshot_version(home),
        "checked_at": _now_iso(),
        "agents": build_agents(
            config,
            home=home,
            root=root,
            sessions_home=sessions_home,
        ),
    }


def _parse_epoch(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def apply_heartbeat_response(
    config: ProbeConfig,
    response: dict[str, Any],
    *,
    home: Path | str | None = None,
) -> ProbeConfig:
    """应用心跳响应中的配置下发 / epoch 同步，返回更新后的配置（必要时落盘）。

    - ``response.config`` 是 dict 且 ``managed`` 为真：以服务端 config 覆盖
      ``sources / custom_agents / execution / heartbeat_interval_s``，保留本地
      ``server_url / token / fail_mode / timeout_s``，递增/同步 ``config_epoch`` 并保存。
    - 否则仅在服务端回传 ``config_epoch`` 时同步 epoch（变化才保存）。
    """
    if not isinstance(response, dict):
        return config
    incoming = response.get("config")
    server_epoch = _parse_epoch(response.get("config_epoch"))

    if isinstance(incoming, dict) and incoming.get("managed"):
        merged = config.to_dict()
        for key in MANAGED_CONFIG_FIELDS:
            if key in incoming:
                merged[key] = incoming[key]
        # 服务端只管理 execution 的 enabled/adapters/max_concurrent，本地真实执行命令配置
        # （adapter_commands / timeout_s）保留探针原值，避免下发覆盖掉本机 adapter 映射。
        local_exec = config.execution if isinstance(config.execution, dict) else {}
        incoming_exec = incoming.get("execution")
        if isinstance(incoming_exec, dict):
            merged_exec = dict(incoming_exec)
            for local_key in ("adapter_commands", "timeout_s"):
                if local_key not in merged_exec and local_key in local_exec:
                    merged_exec[local_key] = local_exec[local_key]
            merged["execution"] = merged_exec
        merged["managed"] = True
        merged["config_epoch"] = (
            server_epoch if server_epoch is not None else int(config.config_epoch) + 1
        )
        try:
            new_config = ProbeConfig.from_dict(merged)
        except ProbeConfigError:
            # 服务端下发非法配置时保持本地配置可用，等待下一次心跳重试
            return config
        if new_config.to_dict() != config.to_dict():
            save_config(new_config, home=home)
        return new_config

    if server_epoch is not None and server_epoch != int(config.config_epoch):
        data = config.to_dict()
        data["config_epoch"] = server_epoch
        try:
            new_config = ProbeConfig.from_dict(data)
        except ProbeConfigError:
            return config
        save_config(new_config, home=home)
        return new_config
    return config


def send_heartbeat_once(
    config: ProbeConfig,
    *,
    home: Path | str | None = None,
    root: Path | str | None = None,
    client: ProbeClient | None = None,
    sessions_home: Path | str | None = None,
) -> dict[str, Any]:
    """执行一次心跳上报并应用响应。

    返回 ``{"ok", "probe_id", "response", "error", "status_code", "config",
    "config_epoch", "config_updated"}``；``ProbeClientError``（含 401/403）不抛出，
    捕获为 ``ok=False`` 并保留 ``status_code``。
    """
    identity = load_or_create_identity(home)
    probe_id = str(identity.get("probe_id") or "")
    try:
        payload = build_heartbeat_payload(
            config,
            probe_id=probe_id,
            home=home,
            root=root,
            sessions_home=sessions_home,
        )
    except Exception as exc:  # noqa: BLE001 - 上报失败不抛出
        return {
            "ok": False,
            "probe_id": probe_id,
            "response": None,
            "error": f"build heartbeat payload failed: {exc}",
            "status_code": None,
            "config": config,
            "config_epoch": int(getattr(config, "config_epoch", 0) or 0),
            "config_updated": False,
        }

    probe_client = client if client is not None else ProbeClient(config, home=home)
    try:
        response = probe_client.heartbeat(payload)
    except ProbeClientError as exc:
        return {
            "ok": False,
            "probe_id": probe_id,
            "response": None,
            "error": str(exc),
            "status_code": exc.status_code,
            "config": config,
            "config_epoch": int(getattr(config, "config_epoch", 0) or 0),
            "config_updated": False,
        }
    except Exception as exc:  # noqa: BLE001 - 自定义 client 的意外异常同样收口
        return {
            "ok": False,
            "probe_id": probe_id,
            "response": None,
            "error": str(exc),
            "status_code": None,
            "config": config,
            "config_epoch": int(getattr(config, "config_epoch", 0) or 0),
            "config_updated": False,
        }

    updated = apply_heartbeat_response(config, response, home=home)
    return {
        "ok": True,
        "probe_id": probe_id,
        "response": response,
        "error": None,
        "status_code": None,
        "config": updated,
        "config_epoch": int(getattr(updated, "config_epoch", 0) or 0),
        "config_updated": updated.to_dict() != config.to_dict(),
    }
