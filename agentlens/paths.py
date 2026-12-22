"""AgentLens 统一路径与工作区初始化模块。

将「只读内置资源目录（BUNDLE_DIR）」与「用户可写数据目录（DATA_DIR）」解耦：
- 源码开发模式下（未设置环境变量），两者均默认回退到仓库根目录，与历史行为 100% 一致；
- 桌面端打包模式下，Tauri 分别传入只读资源目录 `AGENTLENS_BUNDLE_DIR` 与可写工作区
  `AGENTLENS_DATA_DIR`，避免向 macOS `.app` 或 Windows `Program Files` 写入任何文件。
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_MARKER = ".agentlens-workspace.json"
SEED_DIRS: tuple[str, ...] = (
    "cases",
    "recordings",
    "judgements",
    "reviews",
    "agents",
    "results",
)
SKELETON_DIRS: tuple[str, ...] = ("cases", "results", "reviews", "agents", ".local")


def bundle_dir() -> Path:
    """只读内置资源根目录（static/、fixtures/、examples/、docs/、seed/）。"""
    raw = os.environ.get("AGENTLENS_BUNDLE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return SOURCE_ROOT


def data_dir() -> Path:
    """用户可写工作区根目录（cases/、results/、reviews/、agents/、.local/、.env.*）。"""
    raw = os.environ.get("AGENTLENS_DATA_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return SOURCE_ROOT


BUNDLE_DIR: Path = bundle_dir()
DATA_DIR: Path = data_dir()


def resolve_data_or_bundle(*parts: str) -> Path:
    """优先返回工作区内的路径；若不存在则回退到只读资源目录。"""
    candidate = data_dir().joinpath(*parts)
    if candidate.exists():
        return candidate
    fallback = bundle_dir().joinpath(*parts)
    if fallback.exists():
        return fallback
    return candidate


def safe_chmod(path: Path, mode: int) -> None:
    """在 POSIX 平台上收紧文件权限；Windows 上安全跳过不支持的权限位。"""
    if os.name == "nt":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _read_seed_version(seed_dir: Path | None) -> str:
    if seed_dir is None:
        return "0"
    manifest = seed_dir / "manifest.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("seed_version"):
                return str(data["seed_version"])
        except (OSError, ValueError):
            pass
    return "1"


def ensure_workspace_initialized(
    target_dir: Path,
    seed_dir: Path | None = None,
    *,
    force_reset: bool = False,
) -> dict[str, object]:
    """初始化或重置桌面工作区。

    规则：
    - 非重置模式下，若目标目录已有标记文件，绝不覆盖现有数据（升级安全）；
    - 若目标目录是已有的 AgentLens 目录（包含 `cases/` 或 `results/`），无损挂载并补齐空目录；
    - 首次初始化默认工作区且存在 `seed_dir` 时，复制预置演示数据；
    - `force_reset=True` 时仅重置演示数据目录（`SEED_DIRS`），明确保留 `.local/auth.db`、
      `.local/agent_secrets.json` 与 `.env.judge` / `.env.agent`，并清理旧 `index.db` 以便重建。
    """
    target = target_dir.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    marker = target / WORKSPACE_MARKER
    seed = seed_dir.expanduser().resolve() if seed_dir is not None else None
    has_seed = seed is not None and seed.is_dir()

    if force_reset:
        if not has_seed or seed is None:
            raise FileNotFoundError(f"演示种子目录不存在：{seed}")
        copied: list[str] = []
        for name in SEED_DIRS:
            dst = target / name
            if dst.exists():
                shutil.rmtree(dst)
            src = seed / name
            if src.is_dir():
                shutil.copytree(src, dst)
                copied.append(name)
            else:
                dst.mkdir(parents=True, exist_ok=True)
        (target / ".local").mkdir(parents=True, exist_ok=True)
        stale_index = target / ".local" / "index.db"
        if stale_index.is_file():
            try:
                stale_index.unlink()
            except OSError:
                pass
        meta = {
            "version": 1,
            "seed_version": _read_seed_version(seed),
            "initialized_at": _now_iso(),
            "reset_at": _now_iso(),
        }
        marker.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"action": "reset", "target": str(target), "copied": copied}

    if marker.is_file():
        for name in SKELETON_DIRS:
            (target / name).mkdir(parents=True, exist_ok=True)
        return {"action": "existing", "target": str(target)}

    if (target / "cases").is_dir() or (target / "results").is_dir():
        for name in SKELETON_DIRS:
            (target / name).mkdir(parents=True, exist_ok=True)
        return {"action": "attached", "target": str(target)}

    if has_seed and seed is not None:
        copied = []
        for name in SEED_DIRS:
            src = seed / name
            dst = target / name
            if src.is_dir():
                shutil.copytree(src, dst)
                copied.append(name)
            else:
                dst.mkdir(parents=True, exist_ok=True)
        (target / ".local").mkdir(parents=True, exist_ok=True)
        meta = {
            "version": 1,
            "seed_version": _read_seed_version(seed),
            "initialized_at": _now_iso(),
        }
        marker.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"action": "seeded", "target": str(target), "copied": copied}

    for name in SKELETON_DIRS:
        (target / name).mkdir(parents=True, exist_ok=True)
    meta = {
        "version": 1,
        "seed_version": "empty",
        "initialized_at": _now_iso(),
    }
    marker.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"action": "created_empty", "target": str(target)}
