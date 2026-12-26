"""独立轻量终端探测器（agentlens-probe）配置与本地状态管理。

纯标准库实现，不依赖 web_demo 或 rich。
默认目录为 `~/.agentlens-probe/`，可通过环境变量 `AGENTLENS_PROBE_HOME`
或显式传入 `home` 参数覆盖以便测试与多实例隔离。
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ENV_PROBE_HOME = "AGENTLENS_PROBE_HOME"
DEFAULT_SERVER_URL = "http://127.0.0.1:8765"
DEFAULT_FAIL_MODE = "local-cache"
VALID_FAIL_MODES = ("fail-open", "fail-closed", "local-cache")
DEFAULT_SOURCES = ("claude-code", "codex", "gemini-cli", "cursor")
DEFAULT_TIMEOUT_S = 5.0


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


@dataclass
class ProbeConfig:
    """终端探测器持久化配置。"""

    server_url: str = DEFAULT_SERVER_URL
    token: str = ""
    fail_mode: str = DEFAULT_FAIL_MODE
    sources: list[str] = field(default_factory=lambda: list(DEFAULT_SOURCES))
    timeout_s: float = DEFAULT_TIMEOUT_S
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
        if not self.sources:
            self.sources = list(DEFAULT_SOURCES)
        else:
            cleaned = [str(s).strip() for s in self.sources if str(s).strip()]
            self.sources = cleaned or list(DEFAULT_SOURCES)
        self.timeout_s = float(self.timeout_s)
        if self.timeout_s <= 0:
            raise ValueError(f"timeout_s must be > 0, got {self.timeout_s}")
        self.device_id = str(self.device_id or "").strip()
        self.actor_id = str(self.actor_id or "").strip()
        self.label = str(self.label or "").strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_url": self.server_url,
            "token": self.token,
            "fail_mode": self.fail_mode,
            "sources": list(self.sources),
            "timeout_s": self.timeout_s,
            "device_id": self.device_id,
            "actor_id": self.actor_id,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProbeConfig:
        if not isinstance(data, dict):
            raise ValueError("Probe config must be a JSON object")
        return cls(
            server_url=data.get("server_url", DEFAULT_SERVER_URL),
            token=data.get("token", ""),
            fail_mode=data.get("fail_mode", DEFAULT_FAIL_MODE),
            sources=data.get("sources") or list(DEFAULT_SOURCES),
            timeout_s=data.get("timeout_s", DEFAULT_TIMEOUT_S),
            device_id=data.get("device_id") or "",
            actor_id=data.get("actor_id") or "",
            label=data.get("label") or "",
        )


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
    """加载探测器配置；文件不存在时返回默认配置。"""
    target = Path(path).expanduser().resolve() if path is not None else config_path(home)
    if not target.is_file():
        return ProbeConfig()
    raw = target.read_text(encoding="utf-8")
    if not raw.strip():
        return ProbeConfig()
    return ProbeConfig.from_dict(json.loads(raw))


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
