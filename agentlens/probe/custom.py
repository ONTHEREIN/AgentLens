"""自定义被控智能体配置模型、读取路径展开与路径状态校验。

纯标准库 + pydantic。严禁导入 ``web_demo`` 或 ``rich``。

本模块不反向依赖 ``agentlens.ingest.sessions``（内置源 id 在 ``BUILTIN_AGENT_IDS``
中独立声明，由测试保证与 ``SOURCE_ORDER`` 一致），也不在模块导入期依赖
``agentlens.probe.config``（``ProbeConfigError`` 按需惰性导入，避免循环导入）。
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

# 与 agentlens.ingest.sessions.SOURCE_ORDER 保持一致（测试断言一致性）
BUILTIN_AGENT_IDS: tuple[str, ...] = (
    "claude-code",
    "codex",
    "workbuddy",
    "opencode",
    "dsh",
    "gemini-cli",
    "cursor",
)

VALID_PRESETS: tuple[str, ...] = (
    "claude-code",
    "codex",
    "workbuddy",
    "opencode",
    "dsh",
    "gemini-cli",
    "cursor",
    "generic-jsonl",
)

AGENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")

# 只读扫描仅接受的后缀白名单（.jsonl.zstd 以 .zstd 结尾）
ALLOWED_SUFFIXES: tuple[str, ...] = (".jsonl", ".json", ".db", ".zstd")

# 各 preset 缺省的目录内匹配规则（用户可通过 agent.glob 覆盖）
DEFAULT_GLOBS: dict[str, str] = {
    "claude-code": "*/*.jsonl",
    "codex": "**/*.jsonl",
    "workbuddy": "*/*.jsonl",
    "opencode": "**/*.db",
    "dsh": "**/session.v*.jsonl*",
    "gemini-cli": "*/chats/session-*.json",
    "cursor": "*/agent-transcripts/*.jsonl",
    "generic-jsonl": "**/*.jsonl",
}

# 单源扫描的硬上限（文件数与软超时标记）
MAX_SCAN_FILES = 1000
PATH_DETECT_TIMEOUT_S = 2.0

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|%([A-Za-z_][A-Za-z0-9_]*)%")
_WIN_ABS = re.compile(r"^[A-Za-z]:[\\/]")


def _config_error(message: str) -> Exception:
    """构造受控的 ``ProbeConfigError``（惰性导入避免与 config.py 循环依赖）。"""
    from agentlens.probe.config import ProbeConfigError

    return ProbeConfigError(message)


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", ()))
        msg = str(err.get("msg") or "")
        # pydantic 的 "Value error, xxx" 前缀去掉，保留可读原因
        msg = re.sub(r"^Value error,\s*", "", msg)
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or str(exc)


def expand_path(raw: str) -> str:
    """展开路径中的 ``~``、``${VAR}`` 与 ``%VAR%``（不要求路径存在）。"""
    text = str(raw).strip()
    missing: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        value = os.environ.get(name)
        if value is None:
            missing.append(name)
            return ""
        return value

    text = _ENV_REF.sub(_replace, text)
    if missing:
        names = ", ".join(sorted(set(missing)))
        raise _config_error(f"paths: 环境变量未设置: {names}")
    if text.startswith("~"):
        text = os.path.expanduser(text)
    return text


def is_absolute_path(raw: str) -> bool:
    """跨平台绝对路径判定（POSIX / Windows 盘符 / UNC 形态均视为绝对）。"""
    text = str(raw)
    if not text:
        return False
    if _WIN_ABS.match(text) or text.startswith("\\\\") or text.startswith("//"):
        return True
    try:
        return Path(text).is_absolute()
    except (OSError, ValueError):
        return False


def glob_allowed(pattern: str) -> bool:
    """用户自定义 glob 是否合法：相对模式、无 ``..``、后缀在只读白名单内。"""
    g = str(pattern).strip().replace("\\", "/")
    if not g or g.startswith("/") or _WIN_ABS.match(g):
        return False
    parts = [p for p in g.split("/") if p]
    if not parts or any(p == ".." for p in parts):
        return False
    stem = g.rstrip("*")
    if not stem:
        return False
    return any(stem.lower().endswith(sfx) for sfx in ALLOWED_SUFFIXES)


def glob_for_preset(preset: str, glob: str | None = None) -> str:
    """返回生效的匹配规则：显式 glob 优先，否则取 preset 缺省规则。"""
    if glob:
        return str(glob)
    return DEFAULT_GLOBS.get(str(preset), "**/*.jsonl")


class CustomAgentConfig(BaseModel):
    """自定义被控智能体配置（``config.json`` 的 ``custom_agents`` 条目）。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    preset: str
    paths: list[str]
    glob: str | None = None
    enabled: bool = True

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise _config_error(_format_validation_error(exc)) from exc

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        v = str(value)
        if not AGENT_ID_PATTERN.match(v):
            raise ValueError(
                f"id {v!r} 非法：需匹配 {AGENT_ID_PATTERN.pattern}（2-32 位小写字母/数字/_-，首字符为小写字母或数字）"
            )
        if v in BUILTIN_AGENT_IDS:
            raise ValueError(f"id {v!r} 与内置源冲突，自定义智能体不可复用内置源 id")
        return v

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        v = str(value).strip()
        if not v:
            raise ValueError("name 不能为空")
        return v

    @field_validator("preset")
    @classmethod
    def _check_preset(cls, value: str) -> str:
        v = str(value).strip()
        if v not in VALID_PRESETS:
            raise ValueError(f"preset {v!r} 不支持：可选 {', '.join(VALID_PRESETS)}")
        return v

    @field_validator("paths")
    @classmethod
    def _check_paths(cls, value: list[str]) -> list[str]:
        if not isinstance(value, list) or not value:
            raise ValueError("paths 必须为非空列表")
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("paths 元素必须为非空字符串")
            expanded = expand_path(item)
            if not is_absolute_path(expanded):
                raise ValueError(f"路径 {item!r} 展开后不是绝对路径：{expanded!r}")
            cleaned.append(item.strip())
        return cleaned

    @field_validator("glob")
    @classmethod
    def _check_glob(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("glob 必须为字符串")
        v = value.strip()
        if not v:
            return None
        if not glob_allowed(v):
            raise ValueError(
                f"glob {v!r} 不被允许：仅支持相对模式且后缀属于 {', '.join(ALLOWED_SUFFIXES)}"
            )
        return v

    def expanded_paths(self) -> list[str]:
        """按当前环境展开后的绝对路径列表（不修改配置原文）。"""
        return [expand_path(p) for p in self.paths]

    def to_public_dict(self) -> dict[str, Any]:
        return self.model_dump()


def parse_custom_agent(raw: Any) -> CustomAgentConfig:
    """从配置字典 / 既有实例构造 ``CustomAgentConfig``，失败统一抛 ``ProbeConfigError``。"""
    if isinstance(raw, CustomAgentConfig):
        return raw
    if isinstance(raw, BaseModel):
        raw = raw.model_dump()
    if not isinstance(raw, dict):
        raise _config_error(
            f"custom_agents 条目必须是 JSON 对象，得到 {type(raw).__name__}"
        )
    try:
        return CustomAgentConfig(**raw)
    except ValidationError as exc:  # pragma: no cover - __init__ 已转换，防御性兜底
        raise _config_error(_format_validation_error(exc)) from exc


def _add_error(errors: list[str], code: str) -> None:
    if code not in errors:
        errors.append(code)


def _suffix_allowed(path: Path) -> bool:
    name = path.name.lower()
    return any(name.endswith(sfx) for sfx in ALLOWED_SUFFIXES)


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def find_agent_files(
    agent: CustomAgentConfig,
    *,
    max_files: int = MAX_SCAN_FILES,
    timeout_s: float = PATH_DETECT_TIMEOUT_S,
) -> tuple[list[Path], list[str], list[str]]:
    """只读扫描自定义智能体的配置路径。

    返回 ``(files, errors, expanded_paths)``：

    - ``files``：按 mtime 倒序、去重、仅含白名单后缀且大小 > 0 的文件，最多 ``max_files`` 个
    - ``errors``：``path_not_found`` / ``permission_denied`` / ``no_files`` / ``disabled``
      （以及扫描耗时超过 ``timeout_s`` 时追加的 ``timeout`` 软标记）
    - ``expanded_paths``：按当前环境展开后的绝对路径字符串
    """
    started = time.monotonic()
    errors: list[str] = []
    files: list[Path] = []
    seen: set[str] = set()
    expanded = agent.expanded_paths()

    if not getattr(agent, "enabled", True):
        return [], ["disabled"], expanded

    pattern = glob_for_preset(agent.preset, agent.glob)
    for raw in expanded:
        path = Path(raw)
        try:
            exists = path.exists()
        except OSError:
            exists = False
        if not exists:
            _add_error(errors, "path_not_found")
            continue

        if path.is_dir():
            if not os.access(path, os.R_OK | os.X_OK):
                _add_error(errors, "permission_denied")
                continue
            try:
                matched = list(path.glob(pattern))
            except PermissionError:
                _add_error(errors, "permission_denied")
                continue
            except (OSError, ValueError):
                _add_error(errors, "permission_denied")
                continue
            candidates: list[Path] = []
            for cand in matched:
                try:
                    if not cand.is_file():
                        continue
                    if not _suffix_allowed(cand):
                        continue
                    if cand.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                candidates.append(cand)
            if not candidates:
                _add_error(errors, "no_files")
                continue
            candidates.sort(key=_safe_mtime, reverse=True)
            for cand in candidates:
                key = str(cand)
                if key in seen:
                    continue
                seen.add(key)
                files.append(cand)
                if len(files) >= max_files:
                    break
        elif path.is_file():
            if not os.access(path, os.R_OK):
                _add_error(errors, "permission_denied")
                continue
            try:
                has_size = path.stat().st_size > 0
            except OSError:
                has_size = False
            if not _suffix_allowed(path) or not has_size:
                _add_error(errors, "no_files")
                continue
            key = str(path)
            if key not in seen:
                seen.add(key)
                files.append(path)
        else:
            _add_error(errors, "path_not_found")
        if len(files) >= max_files:
            break

    if time.monotonic() - started > timeout_s:
        _add_error(errors, "timeout")
    return files[:max_files], errors, expanded


def probe_agent_paths(agent: CustomAgentConfig) -> dict[str, Any]:
    """轻量路径状态探测结果（供 CLI add/list 输出）。"""
    files, errors, expanded = find_agent_files(agent)
    return {
        "detected": len(files) > 0,
        "files": len(files),
        "errors": errors,
        "paths": expanded,
    }
