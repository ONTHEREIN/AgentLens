"""可插拔裁判插件接口、Domain Profile 加载器与注册表。"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..cases import Case
from ..paths import DATA_DIR
from ..schema import CheckResult, Trace

ROOT = DATA_DIR
CACHE_DIR = ROOT / "judgements"
# 真实账号线上对话的裁判材料含本人真实数据：单独缓存，已被 .gitignore 排除，不随仓库提交
LOCAL_CACHE_DIR = CACHE_DIR / "local"
ENV_FILE = ROOT / ".env.judge"
PROFILES_DIR = Path(__file__).resolve().parent / "profiles"


class JudgeProfileError(Exception):
    """Domain Profile 加载或校验失败。"""


SUPPORTED_PROTOCOLS: tuple[str, ...] = ("completion", "response", "anthropic")
_PROTOCOL_ALIASES: dict[str, str] = {
    "completion": "completion",
    "completions": "completion",
    "chat_completions": "completion",
    "openai": "completion",
    "response": "response",
    "responses": "response",
    "anthropic": "anthropic",
    "messages": "anthropic",
    "claude": "anthropic",
}


def normalize_protocol(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return "completion"
    if val in _PROTOCOL_ALIASES:
        return _PROTOCOL_ALIASES[val]
    raise ValueError(f"不支持的协议：{raw!r}（仅支持 completion / response / anthropic）")


@dataclass
class JudgeConfig:
    api_key: str
    model: str
    base_url: str
    protocol: str = "completion"

    @classmethod
    def load(cls, env_file: str | Path | None = None) -> JudgeConfig | None:
        """从环境变量与裁判配置文件加载；`env_file` 缺省为仓库根目录的 `.env.judge`。

        显式传入 `env_file` 时以该文件为准（Web 服务把自己的配置文件传进来，测试用临时路径即可与真实配置隔离）；
        环境变量里的同名键仍然优先。
        """
        env = dict(os.environ)
        path = Path(env_file) if env_file is not None else ENV_FILE
        try:
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        except OSError:
            lines = []
        for line in lines:
            key, sep, value = line.strip().partition("=")
            if sep and key.startswith("AGENTLENS_JUDGE_") and key not in env:
                env[key] = value.strip().strip('"').strip("'")
        key, model = env.get("AGENTLENS_JUDGE_API_KEY"), env.get("AGENTLENS_JUDGE_MODEL")
        if not key or not model:
            return None
        base = env.get("AGENTLENS_JUDGE_BASE_URL") or "https://api.openai.com/v1"
        raw_proto = env.get("AGENTLENS_JUDGE_PROTOCOL") or "completion"
        try:
            proto = normalize_protocol(raw_proto)
        except ValueError:
            proto = "completion"
        return cls(api_key=key, model=model, base_url=base.rstrip("/"), protocol=proto)


class JudgeProfile(BaseModel):
    """领域裁判配置（`agentlens/judge/profiles/*.yaml`）。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    version: str
    system: str = ""
    extra_rules: list[str] = Field(default_factory=list)
    meta_fields: list[str] = Field(default_factory=lambda: ["today"])
    legacy_cache_compat: bool = False


def load_profile(name_or_path: str | Path | JudgeProfile) -> JudgeProfile:
    """按内置名称（如 'campus' / 'general'）或 YAML 路径加载 Domain Profile。"""
    if isinstance(name_or_path, JudgeProfile):
        return name_or_path

    raw = Path(name_or_path)
    if raw.is_file():
        path = raw
    else:
        name = str(name_or_path).strip()
        candidates = [
            PROFILES_DIR / f"{name}.yaml",
            PROFILES_DIR / f"{name}.yml",
        ]
        found = next((p for p in candidates if p.is_file()), None)
        if found is None:
            raise FileNotFoundError(f"未找到裁判 Profile：{name_or_path!r}（目录：{PROFILES_DIR}）")
        path = found

    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise JudgeProfileError(f"{path}: YAML 语法错误：{exc}") from exc

    if not isinstance(doc, dict):
        raise JudgeProfileError(f"{path}: Profile 顶层必须是映射（key: value）")

    try:
        return JudgeProfile.model_validate(doc)
    except ValidationError as exc:
        raise JudgeProfileError(f"{path}: Profile 校验失败：{exc}") from exc


def list_profiles() -> list[str]:
    """列出内置 profiles/ 目录下的全部 Profile 名称。"""
    if not PROFILES_DIR.is_dir():
        return []
    stems = {p.stem for p in (*PROFILES_DIR.glob("*.yaml"), *PROFILES_DIR.glob("*.yml"))}
    return sorted(stems)


class JudgePlugin(ABC):
    """可插拔语义裁判抽象基类。"""

    name: str
    version: str

    @abstractmethod
    def applicable(self, case: Case, trace: Trace) -> bool: ...

    @abstractmethod
    def evaluate(
        self,
        case: Case,
        trace: Trace,
        config: JudgeConfig | None,
        *,
        cache_dir: Path = CACHE_DIR,
    ) -> tuple[CheckResult, int | None] | None: ...


JudgeFactory = Callable[..., JudgePlugin]


class JudgeRegistry:
    """裁判插件注册表：按插件名注册与实例化 JudgePlugin。"""

    def __init__(self) -> None:
        self._factories: dict[str, JudgeFactory] = {}

    def register(self, name: str, factory: JudgeFactory, *, replace: bool = False) -> None:
        if not name or not name.strip():
            raise ValueError("裁判插件名称不能为空")
        if name in self._factories and not replace:
            raise ValueError(f"裁判插件已注册：{name}")
        self._factories[name] = factory

    def get(self, name: str, **kwargs: Any) -> JudgePlugin:
        factory = self._factories.get(name)
        if factory is None:
            available = ", ".join(sorted(self._factories)) or "(空)"
            raise KeyError(f"未知裁判插件：{name!r}（已注册：{available}）")
        return factory(**kwargs)

    def has(self, name: str) -> bool:
        return name in self._factories

    def names(self) -> list[str]:
        return sorted(self._factories)


REGISTRY = JudgeRegistry()


def register_judge(name: str, factory: JudgeFactory, *, replace: bool = False) -> None:
    """向全局默认注册表注册裁判插件。"""
    REGISTRY.register(name, factory, replace=replace)


def get_judge(name: str, **kwargs: Any) -> JudgePlugin:
    """从全局默认注册表实例化指定裁判插件。"""
    return REGISTRY.get(name, **kwargs)


def list_judges() -> list[str]:
    """列出全局默认注册表中已注册的裁判插件名。"""
    return REGISTRY.names()
