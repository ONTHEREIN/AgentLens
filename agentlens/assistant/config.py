"""AI 助手模型配置解析（`.env.assistant` 优先，自动回退 `.env.judge`）。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..judge.base import ENV_FILE as JUDGE_ENV_FILE
from ..judge.base import normalize_protocol
from ..paths import DATA_DIR

ASSISTANT_ENV_FILE: Path = DATA_DIR / ".env.assistant"
ASSISTANT_PREFIX = "AGENTLENS_ASSISTANT_"
JUDGE_PREFIX = "AGENTLENS_JUDGE_"

ConfigSource = Literal["assistant", "judge_fallback", "unconfigured"]


def _default_base_url(protocol: str) -> str:
    if protocol == "anthropic":
        return "https://api.anthropic.com/v1"
    return "https://api.openai.com/v1"


def _read_prefixed_env(
    path: Path | None,
    prefix: str,
    environ: Mapping[str, str],
) -> dict[str, str]:
    values: dict[str, str] = {}
    if path is not None and path.is_file():
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            key = key.strip()
            if sep and key.startswith(prefix):
                values[key] = value.strip().strip('"').strip("'")
    for suffix in ("API_KEY", "MODEL", "BASE_URL", "PROTOCOL"):
        full = f"{prefix}{suffix}"
        env_val = environ.get(full)
        if isinstance(env_val, str) and env_val.strip():
            values[full] = env_val.strip()
    return values


def _build_from_values(values: dict[str, str], prefix: str, source: ConfigSource) -> AssistantConfig | None:
    api_key = values.get(f"{prefix}API_KEY", "").strip()
    model = values.get(f"{prefix}MODEL", "").strip()
    if not api_key or not model:
        return None
    raw_proto = values.get(f"{prefix}PROTOCOL", "").strip() or "completion"
    try:
        protocol = normalize_protocol(raw_proto)
    except ValueError:
        protocol = "completion"
    base_url = values.get(f"{prefix}BASE_URL", "").strip() or _default_base_url(protocol)
    return AssistantConfig(
        api_key=api_key,
        model=model,
        base_url=base_url.rstrip("/"),
        protocol=protocol,
        source=source,
    )


@dataclass(frozen=True)
class AssistantConfig:
    """规范化的助手模型配置（`__repr__` 与 `public_info()` 绝不泄露明文密钥）。"""

    api_key: str = ""
    model: str = ""
    base_url: str = ""
    protocol: str = "completion"
    source: ConfigSource = "unconfigured"

    @property
    def configured(self) -> bool:
        return bool(self.source != "unconfigured" and self.api_key and self.model)

    def public_info(self) -> dict[str, Any]:
        """返回可安全暴露给前端或工具层的脱敏元数据（绝不含 `api_key`）。"""
        return {
            "configured": self.configured,
            "model_source": self.source,
            "model_name": self.model if self.configured else "",
            "protocol": self.protocol if self.configured else "completion",
        }

    def __repr__(self) -> str:
        masked = "***" if self.api_key else ""
        return (
            f"AssistantConfig(model={self.model!r}, base_url={self.base_url!r}, "
            f"protocol={self.protocol!r}, source={self.source!r}, api_key={masked!r})"
        )


def load_assistant_config(
    assistant_env: Path | None = None,
    judge_env: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> AssistantConfig:
    """解析助手模型配置：优先 `.env.assistant`，未配置完整时回退 `.env.judge`。"""
    env_map = os.environ if environ is None else environ
    a_path = ASSISTANT_ENV_FILE if assistant_env is None else Path(assistant_env)
    j_path = JUDGE_ENV_FILE if judge_env is None else Path(judge_env)

    a_values = _read_prefixed_env(a_path, ASSISTANT_PREFIX, env_map)
    cfg = _build_from_values(a_values, ASSISTANT_PREFIX, "assistant")
    if cfg is not None:
        return cfg

    j_values = _read_prefixed_env(j_path, JUDGE_PREFIX, env_map)
    fallback = _build_from_values(j_values, JUDGE_PREFIX, "judge_fallback")
    if fallback is not None:
        return fallback

    return AssistantConfig(source="unconfigured")
