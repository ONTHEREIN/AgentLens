"""AgentLens Policy Store.

管理 policies/*.yaml 的加载、校验、原子保存、版本递增、历史归档（policies/.history/<id>/v<N>.yaml）、
版本回滚，以及导出供独立探测器离线缓存的纯 JSON 确定性快照。
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from agentlens.policy.schema import Policy

DEFAULT_PRESETS_DIR: Path = Path(__file__).resolve().parent / "presets"
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
_HISTORY_FILE_RE = re.compile(r"^v(\d+)\.yaml$")


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _validate_policy_id(policy_id: str) -> str:
    if not isinstance(policy_id, str) or not _SAFE_ID_RE.match(policy_id):
        raise ValueError(f"Invalid policy id: {policy_id!r}")
    return policy_id


def _atomic_write_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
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


def _load_policy_file(path: Path) -> Policy:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Policy file {path} must contain a YAML mapping")
    return Policy.model_validate(raw)


class PolicyStore:
    """文件系统策略仓库（YAML 真相源 + 版本历史归档）。"""

    def __init__(
        self,
        policies_dir: Path | str,
        presets_dir: Path | str | None = None,
        *,
        auto_seed: bool = False,
    ) -> None:
        self.policies_dir = Path(policies_dir)
        self.presets_dir = (
            Path(presets_dir) if presets_dir is not None else DEFAULT_PRESETS_DIR
        )
        self.history_dir = self.policies_dir / ".history"
        self._lock = threading.RLock()

        if auto_seed and not self._has_policy_files():
            self.seed_presets()

    def _has_policy_files(self) -> bool:
        if not self.policies_dir.is_dir():
            return False
        return any(self.policies_dir.glob("*.yaml"))

    def _policy_path(self, policy_id: str) -> Path:
        safe_id = _validate_policy_id(policy_id)
        return self.policies_dir / f"{safe_id}.yaml"

    def _history_path(self, policy_id: str, version: int) -> Path:
        safe_id = _validate_policy_id(policy_id)
        if version < 1:
            raise ValueError(f"Version must be >= 1, got {version}")
        return self.history_dir / safe_id / f"v{version}.yaml"

    def load_presets(self) -> list[Policy]:
        """读取并校验 presets_dir 下的全部内置场景模板（不写入 policies_dir）。"""
        if not self.presets_dir.is_dir():
            return []
        presets: list[Policy] = []
        for path in sorted(self.presets_dir.glob("*.yaml")):
            presets.append(_load_policy_file(path))
        presets.sort(key=lambda p: p.id)
        return presets

    def seed_presets(self, *, overwrite: bool = False) -> list[Policy]:
        """将内置场景模板初始化到 policies_dir。"""
        with self._lock:
            self.policies_dir.mkdir(parents=True, exist_ok=True)
            seeded: list[Policy] = []
            for preset in self.load_presets():
                dst = self._policy_path(preset.id)
                if dst.exists() and not overwrite:
                    continue
                _atomic_write_yaml(dst, preset.dump())
                seeded.append(preset)
            return seeded

    def list_policies(self, *, enabled_only: bool = False) -> list[Policy]:
        """加载并校验 policies_dir 下的所有策略文件。"""
        with self._lock:
            if not self.policies_dir.is_dir():
                return []
            policies: list[Policy] = []
            for path in sorted(self.policies_dir.glob("*.yaml")):
                policy = _load_policy_file(path)
                if enabled_only and not policy.enabled:
                    continue
                policies.append(policy)
            policies.sort(key=lambda p: p.id)
            return policies

    def get_policy(self, policy_id: str) -> Policy | None:
        """按 id 获取当前生效策略，不存在则返回 None。"""
        with self._lock:
            path = self._policy_path(policy_id)
            if not path.is_file():
                return None
            return _load_policy_file(path)

    def save_policy(
        self,
        policy: Policy | dict[str, Any],
        *,
        bump_version: bool = True,
    ) -> Policy:
        """保存策略；若已存在则归档旧版本到 .history/<id>/v<N>.yaml 并递增版本号。"""
        with self._lock:
            model = (
                policy
                if isinstance(policy, Policy)
                else Policy.model_validate(policy)
            )
            dst = self._policy_path(model.id)
            if dst.is_file():
                existing = _load_policy_file(dst)
                archive_path = self._history_path(existing.id, existing.version)
                _atomic_write_yaml(archive_path, existing.dump())
                if bump_version:
                    model = model.model_copy(update={"version": existing.version + 1})
            _atomic_write_yaml(dst, model.dump())
            return model

    def delete_policy(self, policy_id: str) -> bool:
        """删除当前策略（删除前归档到 .history 以便追溯/恢复）。"""
        with self._lock:
            dst = self._policy_path(policy_id)
            if not dst.is_file():
                return False
            existing = _load_policy_file(dst)
            archive_path = self._history_path(existing.id, existing.version)
            _atomic_write_yaml(archive_path, existing.dump())
            dst.unlink()
            return True

    def list_versions(self, policy_id: str) -> list[dict[str, Any]]:
        """列出指定策略的所有历史归档版本与当前版本（按 version 升序）。"""
        with self._lock:
            safe_id = _validate_policy_id(policy_id)
            by_version: dict[int, dict[str, Any]] = {}

            hist_dir = self.history_dir / safe_id
            if hist_dir.is_dir():
                for path in sorted(hist_dir.glob("v*.yaml")):
                    m = _HISTORY_FILE_RE.match(path.name)
                    if not m:
                        continue
                    loaded = _load_policy_file(path)
                    by_version[loaded.version] = {
                        "version": loaded.version,
                        "current": False,
                        "path": str(path),
                        "mode": loaded.mode,
                        "enabled": loaded.enabled,
                        "severity": loaded.severity,
                    }

            current_path = self._policy_path(safe_id)
            if current_path.is_file():
                current = _load_policy_file(current_path)
                by_version[current.version] = {
                    "version": current.version,
                    "current": True,
                    "path": str(current_path),
                    "mode": current.mode,
                    "enabled": current.enabled,
                    "severity": current.severity,
                }

            return [by_version[v] for v in sorted(by_version)]

    def get_version(self, policy_id: str, version: int) -> Policy | None:
        """读取指定版本号的策略对象（支持当前版本与历史归档）。"""
        with self._lock:
            safe_id = _validate_policy_id(policy_id)
            current = self.get_policy(safe_id)
            if current is not None and current.version == version:
                return current
            hist_path = self._history_path(safe_id, version)
            if hist_path.is_file():
                return _load_policy_file(hist_path)
            return None

    def rollback(self, policy_id: str, version: int) -> Policy:
        """回滚策略到指定历史版本：归档当前版本并以新版本号（current.version + 1）落盘。"""
        with self._lock:
            safe_id = _validate_policy_id(policy_id)
            target = self.get_version(safe_id, version)
            if target is None:
                raise FileNotFoundError(
                    f"Policy {safe_id!r} version v{version} not found"
                )

            current = self.get_policy(safe_id)
            if current is None:
                # 若当前策略已被删除，从历史恢复并沿用最大版本号 + 1
                versions = self.list_versions(safe_id)
                max_ver = max((item["version"] for item in versions), default=0)
                restored = target.model_copy(update={"version": max_ver + 1})
                _atomic_write_yaml(self._policy_path(safe_id), restored.dump())
                return restored

            if current.version == version:
                return current

            return self.save_policy(target, bump_version=True)

    def export_deterministic_snapshot(
        self, *, enabled_only: bool = True
    ) -> dict[str, Any]:
        """导出纯 JSON-serializable 确定性策略快照，供独立探测器离线缓存与评估。"""
        with self._lock:
            policies = self.list_policies(enabled_only=enabled_only)
            return {
                "schema_version": "1",
                "generated_at": _now_iso(),
                "policies": [
                    {
                        "id": p.id,
                        "version": p.version,
                        "name": p.name,
                        "enabled": p.enabled,
                        "mode": p.mode,
                        "severity": p.severity,
                        "scope": p.scope.model_dump(mode="json"),
                        "stages": list(p.stages),
                        "deterministic": p.rules.deterministic.model_dump(mode="json"),
                        **(
                            {"sequence": p.rules.sequence.model_dump(mode="json")}
                            if p.rules.sequence is not None
                            else {}
                        ),
                        "action": p.action.model_dump(mode="json"),
                    }
                    for p in policies
                ],
            }
