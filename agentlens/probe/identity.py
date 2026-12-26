"""探针身份（probe_id）与环境指纹。

- ``identity.json`` 持久化在 ``probe_home()`` 下（默认 ``~/.agentlens-probe/``），
  首次运行生成 ``uuid4``，升级/重装不变；POSIX 下写盘权限 0600。
- 纯标准库实现，不依赖 ``web_demo`` 或 ``rich``。
"""

from __future__ import annotations

import json
import platform
import socket
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentlens.probe.config import _atomic_write_json, probe_home

IDENTITY_FILENAME = "identity.json"
FALLBACK_PROBE_VERSION = "0.3.3"


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def identity_path(home: Path | str | None = None) -> Path:
    return probe_home(home) / IDENTITY_FILENAME


def read_identity(home: Path | str | None = None) -> dict[str, Any] | None:
    """只读读取已有 identity；不存在或损坏时返回 None（不创建文件）。"""
    path = identity_path(home)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    probe_id = str(data.get("probe_id") or "").strip()
    if not probe_id:
        return None
    created_at = str(data.get("created_at") or "")
    return {"probe_id": probe_id, "created_at": created_at}


def load_or_create_identity(home: Path | str | None = None) -> dict[str, Any]:
    """读取或首次生成 ``probe_id`` 并原子写盘（POSIX 0600）。"""
    existing = read_identity(home)
    if existing is not None:
        return existing
    identity = {"probe_id": str(uuid.uuid4()), "created_at": _now_iso()}
    _atomic_write_json(identity_path(home), identity, mode=0o600)
    return identity


def probe_version() -> str:
    """探针版本：优先包元数据，其次 ``agentlens.__version__``，最后回退常量。"""
    try:
        from importlib import metadata

        version = str(metadata.version("agentlens") or "").strip()
        if version:
            return version
    except Exception:  # noqa: BLE001 - 包元数据缺失时回退
        pass
    try:
        import agentlens

        version = str(getattr(agentlens, "__version__", "") or "").strip()
        if version:
            return version
    except Exception:  # noqa: BLE001
        pass
    return FALLBACK_PROBE_VERSION


def _os_name(platform_name: str | None = None) -> str:
    raw = (platform_name or sys.platform or "").lower()
    if raw.startswith("darwin"):
        return "macos"
    if raw.startswith("win"):
        return "windows"
    if raw.startswith("linux"):
        return "linux"
    return raw or "unknown"


def host_fingerprint() -> dict[str, str]:
    """主机环境指纹（不包含用户名/敏感信息）。"""
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ""
    return {
        "hostname": hostname,
        "os": _os_name(),
        "arch": platform.machine() or "",
        "os_version": platform.release() or "",
    }
