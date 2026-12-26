"""独立轻量终端探测器（agentlens-probe）配置与本地状态管理。

纯标准库实现，不依赖 web_demo 或 rich。
默认目录为 `~/.agentlens-probe/`，可通过环境变量 `AGENTLENS_PROBE_HOME`
或显式传入 `home` 参数覆盖以便测试与多实例隔离。
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentlens.probe.custom import (
    BUILTIN_AGENT_IDS,
    CustomAgentConfig,
    parse_custom_agent,
)

ENV_PROBE_HOME = "AGENTLENS_PROBE_HOME"
DEFAULT_SERVER_URL = "http://127.0.0.1:8765"
DEFAULT_FAIL_MODE = "local-cache"
VALID_FAIL_MODES = ("fail-open", "fail-closed", "local-cache")
DEFAULT_SOURCES = ("claude-code", "codex", "gemini-cli", "cursor")
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_HEARTBEAT_INTERVAL_S = 60.0
DEFAULT_EXECUTION: dict[str, Any] = {
    "enabled": False,
    "adapters": [],
    "max_concurrent": 1,
}


class ProbeConfigError(ValueError):
    """配置文件无法读取、不是合法 JSON 或字段校验失败（受控异常）。

    ``fail_mode`` 保存从损坏配置中仍能读出的合法 fail_mode（读不出则为 None），
    供 Hook 路径在配置损坏时按可用的 fail_mode 决定放行/阻断。
    """

    def __init__(self, message: str, *, fail_mode: str | None = None) -> None:
        super().__init__(message)
        self.fail_mode = fail_mode


def _safe_fail_mode(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    mode = str(data.get("fail_mode") or "").strip().lower()
    return mode if mode in VALID_FAIL_MODES else None


def probe_home(home: Path | str | None = None) -> Path:
    """解析探测器本地数据目录（优先显式参数 -> 环境变量 -> ~/.agentlens-probe）。"""
    if home is not None:
        return Path(home).expanduser().resolve()
    env_val = os.environ.get(ENV_PROBE_HOME, "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    return (Path.home() / ".agentlens-probe").resolve()


def config_path(home: Path | str | None = None) -> Path:
    return probe_home(home) / "config.json"


def snapshot_path(home: Path | str | None = None) -> Path:
    return probe_home(home) / "snapshot.json"


def state_path(home: Path | str | None = None) -> Path:
    return probe_home(home) / "state.json"


def _normalize_execution(raw: Any) -> dict[str, Any]:
    """规范化 ``execution`` 配置为 ``{"enabled","adapters","max_concurrent"}``。"""
    if raw is None:
        return {"enabled": False, "adapters": [], "max_concurrent": 1}
    if not isinstance(raw, dict):
        raise ValueError("execution must be a JSON object")
    enabled = bool(raw.get("enabled", False))
    raw_adapters = raw.get("adapters")
    if raw_adapters is None:
        raw_adapters = []
    if not isinstance(raw_adapters, list):
        raise ValueError("execution.adapters must be a list")
    adapters: list[str] = []
    for item in raw_adapters:
        name = str(item).strip() if item is not None else ""
        if not name:
            raise ValueError("execution.adapters entries must be non-empty strings")
        if name not in adapters:
            adapters.append(name)
    raw_max = raw.get("max_concurrent", 1)
    try:
        max_concurrent = int(raw_max)
    except (TypeError, ValueError):
        raise ValueError("execution.max_concurrent must be an integer") from None
    if max_concurrent < 1:
        raise ValueError("execution.max_concurrent must be >= 1")
    out: dict[str, Any] = {
        "enabled": enabled,
        "adapters": adapters,
        "max_concurrent": max_concurrent,
    }
    # 本地 adapter 真实执行配置（P2）：timeout_s 与 adapter_commands 只在显式提供时保留，
    # 以保持旧 config 的 execution 结构逐字段兼容。
    if raw.get("timeout_s") is not None:
        try:
            timeout_s = float(raw["timeout_s"])
        except (TypeError, ValueError):
            raise ValueError("execution.timeout_s must be a number") from None
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("execution.timeout_s must be > 0")
        out["timeout_s"] = timeout_s
    if raw.get("adapter_commands") is not None:
        raw_commands = raw["adapter_commands"]
        if not isinstance(raw_commands, dict):
            raise ValueError("execution.adapter_commands must be a JSON object")
        commands: dict[str, Any] = {}
        for key, value in raw_commands.items():
            name = str(key).strip()
            if not name:
                raise ValueError("execution.adapter_commands keys must be non-empty strings")
            if adapters and name not in adapters:
                raise ValueError(
                    f"execution.adapter_commands key {name!r} must be declared in execution.adapters"
                )
            if isinstance(value, str):
                if not value.strip():
                    raise ValueError(
                        f"execution.adapter_commands[{name!r}] must be a non-empty string"
                    )
                commands[name] = value
            elif isinstance(value, list) and value and all(
                isinstance(part, str) and part != "" for part in value
            ):
                commands[name] = list(value)
            else:
                raise ValueError(
                    f"execution.adapter_commands[{name!r}] must be a string or non-empty list of strings"
                )
        out["adapter_commands"] = commands
    return out


@dataclass
class ProbeConfig:
    """终端探测器持久化配置。"""

    server_url: str = DEFAULT_SERVER_URL
    token: str = ""
    fail_mode: str = DEFAULT_FAIL_MODE
    sources: list[str] = field(default_factory=lambda: list(DEFAULT_SOURCES))
    timeout_s: float = DEFAULT_TIMEOUT_S
    custom_agents: list[CustomAgentConfig] = field(default_factory=list)
    heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S
    execution: dict[str, Any] = field(
        default_factory=lambda: {"enabled": False, "adapters": [], "max_concurrent": 1}
    )
    managed: bool = False
    config_epoch: int = 0
    device_id: str = ""
    actor_id: str = ""
    label: str = ""

    def __post_init__(self) -> None:
        self.server_url = str(self.server_url or DEFAULT_SERVER_URL).strip().rstrip("/")
        if not self.server_url:
            self.server_url = DEFAULT_SERVER_URL
        self.token = str(self.token or "").strip()
        self.fail_mode = str(self.fail_mode or DEFAULT_FAIL_MODE).strip().lower()
        if self.fail_mode not in VALID_FAIL_MODES:
            raise ValueError(
                f"Invalid fail_mode {self.fail_mode!r}: must be one of {VALID_FAIL_MODES}"
            )
        self.timeout_s = float(self.timeout_s)
        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError(f"timeout_s must be > 0, got {self.timeout_s}")
        self.device_id = str(self.device_id or "").strip()
        self.actor_id = str(self.actor_id or "").strip()
        self.label = str(self.label or "").strip()

        # custom_agents 规范化（Pydantic 校验 → ProbeConfigError）
        raw_agents = self.custom_agents
        if raw_agents is None:
            raw_agents = []
        if not isinstance(raw_agents, (list, tuple)):
            raise ProbeConfigError("custom_agents must be a JSON array")
        parsed_agents: list[CustomAgentConfig] = []
        seen_ids: set[str] = set()
        for raw in raw_agents:
            agent = parse_custom_agent(raw)
            if agent.id in seen_ids:
                raise ProbeConfigError(f"Duplicate custom agent id: {agent.id!r}")
            seen_ids.add(agent.id)
            parsed_agents.append(agent)
        self.custom_agents = parsed_agents

        # sources 必须是 内置源 ∪ custom_agents.id 的子集
        if self.sources is None:
            self.sources = list(DEFAULT_SOURCES)
        elif isinstance(self.sources, str) or not isinstance(self.sources, (list, tuple)):
            raise ProbeConfigError("sources must be a JSON array of source ids")
        cleaned = [str(s).strip() for s in self.sources if str(s).strip()]
        allowed = list(BUILTIN_AGENT_IDS) + [a.id for a in parsed_agents]
        unknown = [sid for sid in cleaned if sid not in allowed]
        if unknown:
            raise ProbeConfigError(
                f"Unknown source(s): {', '.join(unknown)}; available={sorted(allowed)}"
            )
        self.sources = cleaned

        # heartbeat_interval_s
        try:
            self.heartbeat_interval_s = float(self.heartbeat_interval_s)
        except (TypeError, ValueError):
            raise ProbeConfigError("heartbeat_interval_s must be a number") from None
        if (
            not math.isfinite(self.heartbeat_interval_s)
            or self.heartbeat_interval_s <= 0
        ):
            raise ProbeConfigError(
                f"heartbeat_interval_s must be > 0, got {self.heartbeat_interval_s}"
            )

        # execution
        try:
            self.execution = _normalize_execution(self.execution)
        except ValueError as exc:
            raise ProbeConfigError(str(exc)) from exc

        self.managed = bool(self.managed)
        try:
            epoch = int(self.config_epoch)
        except (TypeError, ValueError):
            raise ProbeConfigError("config_epoch must be an integer") from None
        if epoch < 0:
            raise ProbeConfigError("config_epoch must be >= 0")
        self.config_epoch = epoch

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_url": self.server_url,
            "token": self.token,
            "fail_mode": self.fail_mode,
            "sources": list(self.sources),
            "timeout_s": self.timeout_s,
            "custom_agents": [
                a.model_dump() if isinstance(a, CustomAgentConfig) else dict(a)
                for a in self.custom_agents
            ],
            "heartbeat_interval_s": self.heartbeat_interval_s,
            "execution": {
                "enabled": bool(self.execution.get("enabled", False)),
                "adapters": list(self.execution.get("adapters") or []),
                "max_concurrent": int(self.execution.get("max_concurrent", 1)),
                **(
                    {"timeout_s": float(self.execution["timeout_s"])}
                    if "timeout_s" in self.execution
                    else {}
                ),
                **(
                    {
                        "adapter_commands": json.loads(
                            json.dumps(self.execution["adapter_commands"], ensure_ascii=False)
                        )
                    }
                    if "adapter_commands" in self.execution
                    else {}
                ),
            },
            "managed": bool(self.managed),
            "config_epoch": int(self.config_epoch),
            "device_id": self.device_id,
            "actor_id": self.actor_id,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProbeConfig:
        if not isinstance(data, dict):
            raise ProbeConfigError("Probe config must be a JSON object")
        try:
            raw_sources = data.get("sources")
            sources = list(DEFAULT_SOURCES) if raw_sources is None else raw_sources
            return cls(
                server_url=data.get("server_url", DEFAULT_SERVER_URL),
                token=data.get("token", ""),
                fail_mode=data.get("fail_mode", DEFAULT_FAIL_MODE),
                sources=sources,
                timeout_s=data.get("timeout_s", DEFAULT_TIMEOUT_S),
                custom_agents=data.get("custom_agents") or [],
                heartbeat_interval_s=data.get(
                    "heartbeat_interval_s", DEFAULT_HEARTBEAT_INTERVAL_S
                ),
                execution=data.get("execution"),
                managed=data.get("managed", False),
                config_epoch=data.get("config_epoch", 0),
                device_id=data.get("device_id") or "",
                actor_id=data.get("actor_id") or "",
                label=data.get("label") or "",
            )
        except ProbeConfigError as exc:
            if exc.fail_mode is None:
                exc.fail_mode = _safe_fail_mode(data)
            raise
        except (TypeError, ValueError) as exc:
            raise ProbeConfigError(
                f"Invalid probe config: {exc}",
                fail_mode=_safe_fail_mode(data),
            ) from exc


def _atomic_write_json(path: Path, data: dict[str, Any], *, mode: int | None = None) -> Path:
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
        if mode is not None and os.name != "nt":
            try:
                os.chmod(tmp_name, mode)
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def load_config(
    path: Path | str | None = None,
    *,
    home: Path | str | None = None,
) -> ProbeConfig:
    """加载探测器配置；文件不存在或为空时返回默认配置。

    文件不可读、不是合法 JSON 或字段校验失败时抛出受控异常 ``ProbeConfigError``
    （不再裸冒 ``JSONDecodeError``），调用方据此按 fail_mode 收口。
    """
    target = Path(path).expanduser().resolve() if path is not None else config_path(home)
    if not target.is_file():
        return ProbeConfig()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProbeConfigError(f"无法读取配置文件 {target}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ProbeConfigError(f"配置文件 {target} 不是合法 UTF-8：{exc}") from exc
    if not raw.strip():
        return ProbeConfig()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProbeConfigError(f"配置文件 {target} 不是合法 JSON：{exc}") from exc
    return ProbeConfig.from_dict(data)


def save_config(
    config: ProbeConfig,
    path: Path | str | None = None,
    *,
    home: Path | str | None = None,
) -> Path:
    """原子保存探测器配置（在 POSIX 系统上设为 0600 保护 token）。若 device_id 为空则自动生成 UUIDv4。"""
    if not config.device_id:
        config.device_id = str(uuid.uuid4())
    target = Path(path).expanduser().resolve() if path is not None else config_path(home)
    return _atomic_write_json(target, config.to_dict(), mode=0o600)


def ensure_device_id(
    config: ProbeConfig,
    *,
    home: Path | str | None = None,
    path: Path | str | None = None,
) -> str:
    """确保配置拥有稳定的 device_id（UUIDv4）；若原本为空则生成并持久化保存。"""
    if not config.device_id:
        config.device_id = str(uuid.uuid4())
        save_config(config, path=path, home=home)
    return config.device_id


def load_snapshot(home: Path | str | None = None) -> dict[str, Any] | None:
    """读取本地缓存的确定性策略 JSON 快照，不存在或损坏时返回 None。"""
    target = snapshot_path(home)
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def save_snapshot(snapshot: dict[str, Any], home: Path | str | None = None) -> Path:
    """原子落盘确定性策略 JSON 快照到 `snapshot.json`。"""
    if not isinstance(snapshot, dict):
        raise ValueError("Snapshot must be a JSON object")
    return _atomic_write_json(snapshot_path(home), snapshot)


def load_state(home: Path | str | None = None) -> dict[str, Any]:
    """读取增量同步游标与去重状态 `state.json`。"""
    target = state_path(home)
    if not target.is_file():
        return {"pushed_hashes": {}, "last_sync_at": None}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"pushed_hashes": {}, "last_sync_at": None}
    if not isinstance(data, dict):
        return {"pushed_hashes": {}, "last_sync_at": None}
    if not isinstance(data.get("pushed_hashes"), dict):
        data["pushed_hashes"] = {}
    return data


def save_state(state: dict[str, Any], home: Path | str | None = None) -> Path:
    """原子保存增量同步游标状态到 `state.json`。"""
    if not isinstance(state, dict):
        raise ValueError("State must be a JSON object")
    return _atomic_write_json(state_path(home), state)
