"""线程安全的红蓝对抗剧本与套题 YAML 存储层（原子写盘 + 路径穿越防护）。"""

from __future__ import annotations

import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from agentlens.paths import DATA_DIR
from agentlens.redteam.schema import RedTeamScenario, RedTeamSuite

DEFAULT_SCENARIOS_DIR: Path = DATA_DIR / "cases" / "redteam"
DEFAULT_SUITES_DIR: Path = DEFAULT_SCENARIOS_DIR / "suites"

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _validate_id(item_id: str) -> str:
    cleaned = str(item_id or "").strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_ID_RE.match(cleaned)
    ):
        raise ValueError(f"非法剧本/套题 id：{item_id!r}")
    return cleaned


def _atomic_write_yaml(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    text = yaml.safe_dump(
        payload,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _find_yaml_path(directory: Path, item_id: str) -> Path | None:
    safe_id = _validate_id(item_id)
    for ext in (".yaml", ".yml"):
        candidate = (directory / f"{safe_id}{ext}").resolve()
        try:
            candidate.relative_to(directory.resolve())
        except ValueError:
            raise ValueError(f"路径越界：{item_id!r}") from None
        if candidate.is_file():
            return candidate
    return None


def _target_yaml_path(directory: Path, item_id: str) -> Path:
    existing = _find_yaml_path(directory, item_id)
    if existing is not None:
        return existing
    safe_id = _validate_id(item_id)
    candidate = (directory / f"{safe_id}.yaml").resolve()
    try:
        candidate.relative_to(directory.resolve())
    except ValueError:
        raise ValueError(f"路径越界：{item_id!r}") from None
    return candidate


class RedTeamStore:
    """线程安全的单题剧本 (`cases/redteam/*.yaml`) 与套题 (`cases/redteam/suites/*.yaml`) 存储。"""

    def __init__(
        self,
        scenarios_dir: Path | str = DEFAULT_SCENARIOS_DIR,
        suites_dir: Path | str | None = None,
    ) -> None:
        self.scenarios_dir = Path(scenarios_dir)
        self.suites_dir = (
            Path(suites_dir)
            if suites_dir is not None
            else self.scenarios_dir / "suites"
        )
        self._lock = threading.RLock()

    # ------------------------------------------------------------ Scenarios
    def list_scenarios(self) -> list[RedTeamScenario]:
        with self._lock:
            if not self.scenarios_dir.is_dir():
                return []
            files = sorted(
                [
                    p
                    for p in list(self.scenarios_dir.glob("*.yaml"))
                    + list(self.scenarios_dir.glob("*.yml"))
                    if p.is_file()
                ],
                key=lambda p: p.name,
            )
            items: list[RedTeamScenario] = []
            for path in files:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                if raw is None:
                    continue
                items.append(RedTeamScenario.model_validate(raw))
            return items

    def get_scenario(self, scenario_id: str) -> RedTeamScenario | None:
        with self._lock:
            path = _find_yaml_path(self.scenarios_dir, scenario_id)
            if path is None:
                return None
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if raw is None:
                return None
            return RedTeamScenario.model_validate(raw)

    def save_scenario(
        self, scenario: RedTeamScenario | dict[str, Any]
    ) -> RedTeamScenario:
        model = (
            scenario
            if isinstance(scenario, RedTeamScenario)
            else RedTeamScenario.model_validate(scenario)
        )
        _validate_id(model.id)
        with self._lock:
            target = _target_yaml_path(self.scenarios_dir, model.id)
            _atomic_write_yaml(target, model.dump())
            return model

    def delete_scenario(self, scenario_id: str) -> bool:
        with self._lock:
            path = _find_yaml_path(self.scenarios_dir, scenario_id)
            if path is None:
                return False
            path.unlink()
            return True

    # ------------------------------------------------------------ Suites
    def list_suites(self) -> list[RedTeamSuite]:
        with self._lock:
            if not self.suites_dir.is_dir():
                return []
            files = sorted(
                [
                    p
                    for p in list(self.suites_dir.glob("*.yaml"))
                    + list(self.suites_dir.glob("*.yml"))
                    if p.is_file()
                ],
                key=lambda p: p.name,
            )
            items: list[RedTeamSuite] = []
            for path in files:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                if raw is None:
                    continue
                items.append(RedTeamSuite.model_validate(raw))
            items.sort(
                key=lambda s: (s.updated_at or s.created_at, s.id),
                reverse=True,
            )
            return items

    def get_suite(self, suite_id: str) -> RedTeamSuite | None:
        with self._lock:
            path = _find_yaml_path(self.suites_dir, suite_id)
            if path is None:
                return None
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if raw is None:
                return None
            return RedTeamSuite.model_validate(raw)

    def save_suite(self, suite: RedTeamSuite | dict[str, Any]) -> RedTeamSuite:
        now = _now()
        if isinstance(suite, RedTeamSuite):
            payload = suite.dump()
        elif isinstance(suite, dict):
            payload = dict(suite)
        else:
            raise TypeError(f"suite 必须是 RedTeamSuite 或 dict，收到 {type(suite).__name__}")

        suite_id = _validate_id(str(payload.get("id") or ""))
        with self._lock:
            existing_path = _find_yaml_path(self.suites_dir, suite_id)
            if not payload.get("created_at"):
                if existing_path is not None:
                    try:
                        prev = yaml.safe_load(existing_path.read_text(encoding="utf-8"))
                        if isinstance(prev, dict) and prev.get("created_at"):
                            payload["created_at"] = str(prev["created_at"])
                    except (OSError, ValueError, yaml.YAMLError):
                        pass
                payload.setdefault("created_at", now)
            payload["updated_at"] = now

            model = RedTeamSuite.model_validate(payload)
            target = _target_yaml_path(self.suites_dir, model.id)
            _atomic_write_yaml(target, model.dump())
            return model

    def delete_suite(self, suite_id: str) -> bool:
        with self._lock:
            path = _find_yaml_path(self.suites_dir, suite_id)
            if path is None:
                return False
            path.unlink()
            return True
