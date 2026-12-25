"""被测智能体注册表（Agent Registry）。

将 AgentLens 的被测智能体配置从硬编码中解耦，以 `agents/<id>.yaml` 为唯一真相源，
敏感凭据（API Key）隔离存储在 `.local/agent_secrets.json`（0600 权限）或 `env:<VAR>`。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .adapters.base import ALL_CAPABILITIES, BaseAdapter
from .cases import CaseError, load_cases
from .paths import safe_chmod

AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
SUITE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
RESERVED_AGENT_IDS: frozenset[str] = frozenset({"chat", "all", "default"})
RESERVED_SUITE_IDS: frozenset[str] = frozenset({"chat", "all", "default", "new", "seed"})
SENSITIVE_HEADER_KEYWORDS: tuple[str, ...] = (
    "authorization",
    "api-key",
    "apikey",
    "secret",
    "token",
    "password",
    "passwd",
    "cookie",
    "credential",
)
HEADER_ENV_REF_RE = re.compile(r"^(?:(?P<prefix>Bearer\s+))?env:(?P<var>[A-Za-z_][A-Za-z0-9_]*)$", re.IGNORECASE)


def is_sensitive_header(name: str) -> bool:
    """判断请求头名称是否属于凭据/鉴权类敏感请求头。"""
    low = name.strip().lower()
    return any(kw in low for kw in SENSITIVE_HEADER_KEYWORDS)
BUILTIN_ADAPTERS: frozenset[str] = frozenset({"campus_copilot", "onegzus", "library", "dsh"})
_FORBIDDEN_DELETE_NAMES: frozenset[str] = frozenset({"cases", "recordings", "results", "agents", ".local"})


class RegistryError(Exception):
    """注册表操作错误，携带 HTTP 风格状态码供 Web / CLI / MCP 统一处理。"""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _validation_message(head: str, exc: ValidationError) -> str:
    """把 pydantic 校验错误压成「字段路径：原因」列表，只保留 loc 与 msg。

    pydantic 默认文本会把出错字段的原始输入一并打印（`input_value=...`）：误填进 spec 的
    明文 api_key 会顺着这条错误消息回传给调用方并写进日志，所以这里一律不回显输入值。
    """
    parts: list[str] = []
    for err in exc.errors():
        msg = str(err.get("msg", "")).removeprefix("Value error, ")
        loc = ".".join(str(item) for item in err.get("loc", ()))
        parts.append(f"{loc}：{msg}" if loc else msg)
    return f"{head}：{'；'.join(parts)}"


class HttpAdapterConfig(BaseModel):
    """通用 HTTP / OpenAI 兼容适配器配置（绝不包含明文 api_key）。"""

    model_config = ConfigDict(extra="forbid")

    base_url: str
    model: str
    system_prompt: str = ""
    timeout_s: float = Field(default=60.0, gt=0.0, le=600.0)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    secret_ref: str | None = None
    extra_headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("http.base_url 不能为空")
        if not (text.startswith("http://") or text.startswith("https://")):
            raise ValueError("http.base_url 必须以 http:// 或 https:// 开头")
        return text.rstrip("/")

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("http.model 不能为空")
        return text

    @field_validator("secret_ref")
    @classmethod
    def _validate_secret_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        return text or None

    @field_validator("extra_headers")
    @classmethod
    def _validate_extra_headers(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for raw_key, raw_val in value.items():
            key = str(raw_key).strip()
            if not key:
                raise ValueError("http.extra_headers 请求头名称不能为空")
            val = str(raw_val).strip()
            low_val = val.lower()
            is_env_syntax = low_val.startswith("env:") or low_val.startswith("bearer env:")
            if is_env_syntax and not HEADER_ENV_REF_RE.match(val):
                raise ValueError(
                    f"http.extra_headers[{key!r}] 的 env: 引用格式无效，应为 env:环境变量名"
                )
            if is_sensitive_header(key) and not HEADER_ENV_REF_RE.match(val):
                raise ValueError(
                    f"敏感请求头 {key!r} 禁止明文写入配置，请改用 api_key/secret_ref 或 env:环境变量名 引用"
                )
            cleaned[key] = val
        return cleaned


def prompt_bucket(prompt_mode: str | None, system_prompt: str | None) -> str:
    """根据提示词注入模式与内容计算录制隔离桶名。

    无自定义提示词时返回 `"default"`；否则返回 `"{mode}_{sha256_8}"`。
    """
    text = (system_prompt or "").strip()
    if not text:
        return "default"
    mode = prompt_mode if prompt_mode in ("append", "replace") else "append"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"{mode}_{digest}"


class OtelAdapterConfig(BaseModel):
    """OTel / OpenInference 离线回放适配器配置。"""

    model_config = ConfigDict(extra="forbid")

    suite: str | None = None
    plan_tool: str | None = None


class CliAdapterConfig(BaseModel):
    """CLI 主动执行适配器配置（Claude Code / Codex）。"""

    model_config = ConfigDict(extra="forbid")

    driver: Literal["claude-code", "codex"]
    binary: str | None = None
    model: str | None = None
    permission_mode: str = "default"
    timeout_s: int = Field(default=120, gt=0, le=600)
    max_turns: int = Field(default=4, ge=1, le=20)
    extra_args: list[str] = Field(default_factory=list)


class SubSuiteSpec(BaseModel):
    """同一被测智能体下的自定义子用例集（如冒烟集、专项回归集、拆分子集）。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    cases_dir: str
    description: str = ""
    injected: bool = False

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not SUITE_ID_RE.match(value):
            raise ValueError(
                f"非法子用例集 id {value!r}：需匹配 {SUITE_ID_RE.pattern}（2~48 位小写字母、数字、-、_）"
            )
        if value in RESERVED_SUITE_IDS:
            raise ValueError(f"子用例集 id {value!r} 为保留名称，禁止使用")
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("子用例集名称不能为空")
        return text

    @field_validator("cases_dir")
    @classmethod
    def _validate_cases_dir(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("子用例集目录 cases_dir 不能为空")
        return text


class AgentSpec(BaseModel):
    """单个被测智能体的声明式配置（对应 `agents/<id>.yaml`）。"""

    model_config = ConfigDict(extra="forbid")

    version: Literal["1"] = "1"
    id: str
    name: str
    short: str = ""
    description: str = ""
    enabled: bool = True
    protected: bool = False
    injected: bool = False
    adapter_type: Literal["builtin", "otel", "http", "cli"]
    builtin_adapter: str | None = None
    cases_dir: str
    recordings_dir: str | None = None
    tools_yaml: str | None = None
    capabilities: list[str] = Field(default_factory=lambda: list(ALL_CAPABILITIES))
    judge_profile: str = "general"
    sub_suites: list[SubSuiteSpec] = Field(default_factory=list)
    http: HttpAdapterConfig | None = None
    otel: OtelAdapterConfig | None = None
    cli: CliAdapterConfig | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not AGENT_ID_RE.match(value):
            raise ValueError(
                f"非法智能体 id {value!r}：需匹配 {AGENT_ID_RE.pattern}（2~32 位小写字母、数字、-、_）"
            )
        if value in RESERVED_AGENT_IDS:
            raise ValueError(f"智能体 id {value!r} 为保留名称，禁止使用")
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("智能体 name 不能为空")
        return text

    @field_validator("cases_dir")
    @classmethod
    def _validate_cases_dir(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("cases_dir 不能为空")
        return text

    @field_validator("capabilities")
    @classmethod
    def _validate_capabilities(cls, value: list[str]) -> list[str]:
        invalid = [cap for cap in value if cap not in ALL_CAPABILITIES]
        if invalid:
            raise ValueError(f"未知能力项：{invalid}，可选：{list(ALL_CAPABILITIES)}")
        deduped: list[str] = []
        for cap in value:
            if cap not in deduped:
                deduped.append(cap)
        return deduped

    @model_validator(mode="after")
    def _validate_adapter_config(self) -> "AgentSpec":
        if self.adapter_type == "builtin":
            if not self.builtin_adapter:
                raise ValueError("adapter_type='builtin' 时必须提供 builtin_adapter")
            if self.builtin_adapter not in BUILTIN_ADAPTERS:
                raise ValueError(
                    f"未知内置适配器 {self.builtin_adapter!r}，可选：{sorted(BUILTIN_ADAPTERS)}"
                )
        elif self.adapter_type == "http":
            if self.http is None:
                raise ValueError("adapter_type='http' 时必须提供 http 配置段")
        elif self.adapter_type == "otel":
            if self.otel is None:
                self.otel = OtelAdapterConfig(suite=self.id)
        elif self.adapter_type == "cli":
            if self.cli is None:
                raise ValueError("adapter_type='cli' 时必须提供 cli 配置段")
        if not self.short:
            self.short = self.name
        seen_sub: set[str] = set()
        for sub in self.sub_suites:
            if sub.id == self.id:
                raise ValueError(f"子用例集 id {sub.id!r} 不能与所属智能体 id 相同")
            if sub.id in seen_sub:
                raise ValueError(f"子用例集 id 重复：{sub.id!r}")
            seen_sub.add(sub.id)
        return self


DEFAULT_BUILTIN_SPECS: tuple[AgentSpec, ...] = (
    AgentSpec(
        id="onegzus",
        name="软帮手智能体（演示）",
        short="软帮手（演示）",
        description="软帮手（OneGZUS）校园助手内置演示对象（离线回放 / 录制）",
        enabled=True,
        protected=True,
        adapter_type="builtin",
        builtin_adapter="onegzus",
        cases_dir="cases/onegzus",
        recordings_dir="recordings/onegzus",
        tools_yaml=None,
        capabilities=list(ALL_CAPABILITIES),
        judge_profile="campus",
    ),
)


def _safe_subpath(root: Path, target: str | Path, *, for_delete: bool = False) -> Path:
    """校验路径严格位于仓库 root 目录内部；删除场景额外禁止删除核心根目录本身。"""
    root_resolved = root.resolve()
    raw = Path(target)
    resolved = (root_resolved / raw).resolve() if not raw.is_absolute() else raw.resolve()

    if not resolved.is_relative_to(root_resolved):
        raise RegistryError(f"路径越出仓库目录：{target}", status_code=400)

    if resolved == root_resolved:
        raise RegistryError(f"禁止指向仓库根目录：{target}", status_code=400)

    if for_delete:
        rel_parts = resolved.relative_to(root_resolved).parts
        if len(rel_parts) == 1 and rel_parts[0] in _FORBIDDEN_DELETE_NAMES:
            raise RegistryError(f"禁止删除受保护根目录：{rel_parts[0]}/", status_code=400)

    return resolved


def _atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> None:
    """同目录临时文件 + os.replace 原子落盘，可选设置文件权限。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            safe_chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        if mode is not None:
            safe_chmod(path, mode)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _run_belongs_to_agent(run_dir: Path, agent_id: str) -> bool:
    """判断 results/<run_id>/ 是否属于指定 agent_id（先看 summary.json，再看 traces.jsonl 首条）。"""
    summary_file = run_dir / "summary.json"
    if summary_file.is_file():
        try:
            summary = json.loads(summary_file.read_text(encoding="utf-8"))
            if isinstance(summary, dict) and summary.get("adapter") == agent_id:
                return True
        except (OSError, json.JSONDecodeError):
            pass

    traces_file = run_dir / "traces.jsonl"
    if traces_file.is_file():
        try:
            with traces_file.open("r", encoding="utf-8") as fh:
                for line in fh:
                    text = line.strip()
                    if not text:
                        continue
                    record = json.loads(text)
                    return isinstance(record, dict) and record.get("adapter") == agent_id
        except (OSError, json.JSONDecodeError):
            pass

    return False


class AgentRegistry:
    """基于 `agents/<id>.yaml` 与 `.local/agent_secrets.json` 的被测智能体注册表管理器。"""

    def __init__(
        self,
        root: Path,
        *,
        agents_dir: Path | None = None,
        secrets_path: Path | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.agents_dir = Path(agents_dir).resolve() if agents_dir is not None else (self.root / "agents")
        self.secrets_path = (
            Path(secrets_path).resolve()
            if secrets_path is not None
            else (self.root / ".local" / "agent_secrets.json")
        )
        self._lock = threading.RLock()

    # -- 内部读写辅助 ------------------------------------------------

    def _spec_path(self, agent_id: str) -> Path:
        return self.agents_dir / f"{agent_id}.yaml"

    def _load_yaml_spec(self, path: Path) -> AgentSpec:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise RegistryError(f"读取智能体配置失败（{path.name}）：{exc}", status_code=400) from exc
        if not isinstance(raw, dict):
            raise RegistryError(f"智能体配置必须是 YAML 映射对象：{path.name}", status_code=400)
        try:
            return AgentSpec.model_validate(raw)
        except ValidationError as exc:
            raise RegistryError(
                _validation_message(f"智能体配置校验失败（{path.name}）", exc), status_code=400
            ) from exc

    def _write_spec(self, spec: AgentSpec) -> None:
        data = spec.model_dump(mode="json")
        text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        _atomic_write_text(self._spec_path(spec.id), text)

    def _seed_builtin_defaults(self) -> None:
        """agents/ 不存在时读接口回退到内置默认定义；首次写入前先把默认定义落盘。

        否则第一次 add / update / disable 只写出单个文件，目录一旦存在回退就失效，其余内置
        对象会凭空「消失」（受保护的内置演示对象也会变成未找到）。已存在的目录（包括空
        目录）视为真相源，不补写。
        """
        if self.agents_dir.exists():
            return
        for spec in DEFAULT_BUILTIN_SPECS:
            self._write_spec(spec)

    def _validate_spec_paths(self, spec: AgentSpec) -> None:
        _safe_subpath(self.root, spec.cases_dir, for_delete=False)
        if spec.recordings_dir:
            _safe_subpath(self.root, spec.recordings_dir, for_delete=False)
        if spec.tools_yaml:
            _safe_subpath(self.root, spec.tools_yaml, for_delete=False)
        for sub in spec.sub_suites:
            _safe_subpath(self.root, sub.cases_dir, for_delete=False)

    def _read_secrets(self) -> dict[str, str]:
        if not self.secrets_path.is_file():
            return {}
        try:
            raw = json.loads(self.secrets_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v}

    def _write_secrets(self, secrets: dict[str, str]) -> None:
        payload = json.dumps(secrets, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        _atomic_write_text(self.secrets_path, payload, mode=0o600)

    def _store_secret(self, secret_ref: str, api_key: str) -> None:
        secrets = self._read_secrets()
        secrets[secret_ref] = api_key
        self._write_secrets(secrets)

    def _delete_secret_if_unused(self, secret_ref: str, *, exclude_id: str) -> None:
        if not secret_ref or secret_ref.startswith("env:"):
            return
        for other in self.list_agents(include_disabled=True):
            if other.id != exclude_id and other.http and other.http.secret_ref == secret_ref:
                return
        secrets = self._read_secrets()
        if secret_ref in secrets:
            secrets.pop(secret_ref, None)
            self._write_secrets(secrets)

    def _init_scaffold_files(self, spec: AgentSpec) -> None:
        cases_path = _safe_subpath(self.root, spec.cases_dir, for_delete=False)
        cases_path.mkdir(parents=True, exist_ok=True)

        smoke_path = cases_path / "smoke_001.yaml"
        if not smoke_path.exists():
            smoke_case = {
                "id": f"{spec.id}_smoke_001",
                "title": f"{spec.name} 基础冒烟用例",
                "dimension": "functional_accuracy",
                "difficulty": "easy",
                "source": "golden",
                "tags": ["smoke"],
                "input": {
                    "messages": [
                        {"role": "user", "content": "你好，请简要介绍你的核心能力。"},
                    ]
                },
                "expect": {
                    "mode": "contains",
                    "refusal": False,
                },
            }
            _atomic_write_text(smoke_path, yaml.safe_dump(smoke_case, allow_unicode=True, sort_keys=False))

        tools_target = (
            _safe_subpath(self.root, spec.tools_yaml, for_delete=False)
            if spec.tools_yaml
            else (cases_path / "tools.yaml")
        )
        if not tools_target.exists():
            tools_doc = {
                "version": "1",
                "plan_tool": None,
                "confusion_groups": [],
                "tools": {},
            }
            _atomic_write_text(tools_target, yaml.safe_dump(tools_doc, allow_unicode=True, sort_keys=False))

    # -- 读接口 ------------------------------------------------------

    def scan(
        self, *, include_disabled: bool = True,
    ) -> tuple[list[AgentSpec], list[dict[str, str]]]:
        """读取 `agents/` 下的全部配置，返回 (可用的智能体, 解析失败的文件)。

        单个文件损坏只影响它自己：跳过并在第二项里报告（`file` / `id` / `message`），
        不让一个手改坏的 YAML 拖垮列表、审计台热加载与服务启动。
        """
        with self._lock:
            errors: list[dict[str, str]] = []
            if not self.agents_dir.exists():
                specs = [s.model_copy(deep=True) for s in DEFAULT_BUILTIN_SPECS]
            else:
                files = sorted(
                    p for p in (*self.agents_dir.glob("*.yaml"), *self.agents_dir.glob("*.yml"))
                    if p.is_file()
                )
                specs = []
                for path in files:
                    try:
                        specs.append(self._load_yaml_spec(path))
                    except RegistryError as exc:
                        errors.append({"file": path.name, "id": path.stem, "message": exc.message})
            # 回退态与落盘态统一按 id 排序：首次写入前后列表顺序不跳变
            specs.sort(key=lambda s: s.id)
            if not include_disabled:
                specs = [s for s in specs if s.enabled]
            return specs, errors

    def list_agents(self, *, include_disabled: bool = False) -> list[AgentSpec]:
        """列出可用的智能体；解析失败的文件会被跳过，详情用 `scan()` 取。"""
        return self.scan(include_disabled=include_disabled)[0]

    def get_agent(self, agent_id: str) -> AgentSpec | None:
        if not agent_id or not AGENT_ID_RE.match(agent_id):
            return None
        with self._lock:
            if not self.agents_dir.exists():
                for spec in DEFAULT_BUILTIN_SPECS:
                    if spec.id == agent_id:
                        return spec.model_copy(deep=True)
                return None
            for suffix in (".yaml", ".yml"):
                cand = self.agents_dir / f"{agent_id}{suffix}"
                if cand.is_file():
                    return self._load_yaml_spec(cand)
            return None

    def resolve_secret(self, secret_ref: str | None) -> str | None:
        if not secret_ref:
            return None
        ref = secret_ref.strip()
        if not ref:
            return None
        if ref.startswith("env:"):
            env_name = ref[4:].strip()
            if not env_name:
                return None
            val = os.environ.get(env_name, "").strip()
            return val or None
        with self._lock:
            return self._read_secrets().get(ref) or None

    def has_secret(self, spec: AgentSpec) -> bool:
        if spec.adapter_type != "http" or spec.http is None or not spec.http.secret_ref:
            return False
        return bool(self.resolve_secret(spec.http.secret_ref))

    def serialize_agent(self, spec: AgentSpec) -> dict[str, Any]:
        """对外安全序列化：附带 `has_secret` 布尔标志，永不暴露明文凭据。"""
        data = spec.model_dump(mode="json")
        data["has_secret"] = self.has_secret(spec)
        return data

    # -- 写接口 ------------------------------------------------------

    def create_agent(
        self,
        spec: AgentSpec | dict[str, Any],
        *,
        api_key: str | None = None,
        init_scaffold: bool = False,
    ) -> AgentSpec:
        try:
            validated = spec.model_copy(deep=True) if isinstance(spec, AgentSpec) else AgentSpec.model_validate(spec)
        except ValidationError as exc:
            raise RegistryError(_validation_message("智能体配置校验失败", exc), status_code=400) from exc

        self._validate_spec_paths(validated)

        with self._lock:
            # get_agent 在 agents/ 不存在时会命中内置默认定义：回退态下也不能用同名 spec 覆盖内置对象
            if self.get_agent(validated.id) is not None:
                raise RegistryError(f"智能体已存在：{validated.id}", status_code=409)

            key_clean = api_key.strip() if isinstance(api_key, str) else ""
            secret_ref: str | None = None
            if key_clean:
                if validated.adapter_type != "http" or validated.http is None:
                    raise RegistryError("仅 http 类型智能体支持配置 api_key", status_code=400)
                if not validated.http.secret_ref:
                    validated.http.secret_ref = f"{validated.id}_key"
                if validated.http.secret_ref.startswith("env:"):
                    raise RegistryError(
                        "secret_ref 使用 env: 环境变量引用，请勿同时传入本地 api_key",
                        status_code=400,
                    )
                secret_ref = validated.http.secret_ref

            # 校验全部通过后才开始落盘
            self._seed_builtin_defaults()
            if key_clean and secret_ref:
                self._store_secret(secret_ref, key_clean)

            self._write_spec(validated)
            if init_scaffold:
                self._init_scaffold_files(validated)
            return validated

    def update_agent(
        self,
        agent_id: str,
        patch: dict[str, Any],
        *,
        api_key: str | None = None,
    ) -> AgentSpec:
        if not isinstance(patch, dict):
            raise RegistryError("patch 必须是字典对象", status_code=400)
        if "id" in patch and patch["id"] != agent_id:
            raise RegistryError("不允许修改智能体 id", status_code=400)

        with self._lock:
            current = self.get_agent(agent_id)
            if current is None:
                raise RegistryError(f"未找到智能体：{agent_id}", status_code=404)

            merged = current.model_dump(mode="python")
            for key, val in patch.items():
                if key == "id":
                    continue
                if key in ("http", "otel", "cli") and isinstance(val, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **val}
                else:
                    merged[key] = val

            try:
                updated = AgentSpec.model_validate(merged)
            except ValidationError as exc:
                raise RegistryError(_validation_message("智能体配置校验失败", exc), status_code=400) from exc

            self._validate_spec_paths(updated)

            key_clean = api_key.strip() if isinstance(api_key, str) else ""
            secret_ref: str | None = None
            if key_clean:
                if updated.adapter_type != "http" or updated.http is None:
                    raise RegistryError("仅 http 类型智能体支持更新 api_key", status_code=400)
                if not updated.http.secret_ref:
                    updated.http.secret_ref = f"{updated.id}_key"
                if updated.http.secret_ref.startswith("env:"):
                    raise RegistryError(
                        "secret_ref 使用 env: 环境变量引用，请勿同时传入本地 api_key",
                        status_code=400,
                    )
                secret_ref = updated.http.secret_ref

            # 校验全部通过后才开始落盘
            self._seed_builtin_defaults()
            if key_clean and secret_ref:
                self._store_secret(secret_ref, key_clean)

            self._write_spec(updated)
            return updated

    def set_enabled(self, agent_id: str, enabled: bool) -> AgentSpec:
        return self.update_agent(agent_id, {"enabled": bool(enabled)})

    def _all_suite_ids(self, extra_reserved: set[str] | None = None) -> set[str]:
        used: set[str] = set(extra_reserved or ())
        for ag in self.list_agents(include_disabled=True):
            used.add(ag.id)
            if ag.id == "campus_copilot" and ag.adapter_type == "builtin":
                used.add("seed")
            for sub in ag.sub_suites:
                used.add(sub.id)
        return used

    def add_sub_suite(
        self,
        agent_id: str,
        sub: SubSuiteSpec | dict[str, Any],
        *,
        forbidden_ids: set[str] | None = None,
    ) -> tuple[AgentSpec, SubSuiteSpec]:
        try:
            validated = sub.model_copy(deep=True) if isinstance(sub, SubSuiteSpec) else SubSuiteSpec.model_validate(sub)
        except ValidationError as exc:
            raise RegistryError(_validation_message("子用例集配置校验失败", exc), status_code=400) from exc

        target_dir = _safe_subpath(self.root, validated.cases_dir, for_delete=False)

        with self._lock:
            current = self.get_agent(agent_id)
            if current is None:
                raise RegistryError(f"未找到智能体：{agent_id}", status_code=404)
            if validated.id in self._all_suite_ids(forbidden_ids):
                raise RegistryError(f"用例集 id 已存在或已被占用：{validated.id}", status_code=409)

            self._seed_builtin_defaults()
            target_dir.mkdir(parents=True, exist_ok=True)
            updated = current.model_copy(deep=True)
            updated.sub_suites.append(validated)
            self._write_spec(updated)
            return updated, validated

    def update_sub_suite(
        self,
        agent_id: str,
        suite_id: str,
        patch: dict[str, Any],
    ) -> tuple[AgentSpec, SubSuiteSpec]:
        if not isinstance(patch, dict):
            raise RegistryError("patch 必须是字典对象", status_code=400)
        if "id" in patch and patch["id"] != suite_id:
            raise RegistryError("不允许修改子用例集 id", status_code=400)

        with self._lock:
            current = self.get_agent(agent_id)
            if current is None:
                raise RegistryError(f"未找到智能体：{agent_id}", status_code=404)
            idx = next((i for i, s in enumerate(current.sub_suites) if s.id == suite_id), None)
            if idx is None:
                raise RegistryError(f"未找到子用例集：{suite_id}", status_code=404)

            merged = current.sub_suites[idx].model_dump(mode="python")
            for k in ("name", "cases_dir", "description", "injected"):
                if k in patch:
                    merged[k] = patch[k]
            try:
                updated_sub = SubSuiteSpec.model_validate(merged)
            except ValidationError as exc:
                raise RegistryError(_validation_message("子用例集配置校验失败", exc), status_code=400) from exc

            target_dir = _safe_subpath(self.root, updated_sub.cases_dir, for_delete=False)
            self._seed_builtin_defaults()
            target_dir.mkdir(parents=True, exist_ok=True)
            updated = current.model_copy(deep=True)
            updated.sub_suites[idx] = updated_sub
            self._write_spec(updated)
            return updated, updated_sub

    def delete_sub_suite(
        self,
        agent_id: str,
        suite_id: str,
        *,
        delete_files: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            current = self.get_agent(agent_id)
            if current is None:
                raise RegistryError(f"未找到智能体：{agent_id}", status_code=404)
            idx = next((i for i, s in enumerate(current.sub_suites) if s.id == suite_id), None)
            if idx is None:
                raise RegistryError(f"未找到子用例集：{suite_id}", status_code=404)

            removed = current.sub_suites[idx]
            target_dir: Path | None = None
            if delete_files:
                target_dir = _safe_subpath(self.root, removed.cases_dir, for_delete=True)
                # 若仍有其它智能体或子用例集引用同一目录，禁止物理删除
                for ag in self.list_agents(include_disabled=True):
                    if _safe_subpath(self.root, ag.cases_dir) == target_dir:
                        raise RegistryError("该目录仍被主用例集引用，无法删除磁盘文件", status_code=409)
                    for other_sub in ag.sub_suites:
                        if ag.id == agent_id and other_sub.id == suite_id:
                            continue
                        if _safe_subpath(self.root, other_sub.cases_dir) == target_dir:
                            raise RegistryError(f"该目录仍被子用例集 {other_sub.id} 引用，无法删除磁盘文件", status_code=409)

            self._seed_builtin_defaults()
            updated = current.model_copy(deep=True)
            updated.sub_suites.pop(idx)
            self._write_spec(updated)

            deleted_path: str | None = None
            if target_dir is not None and target_dir.exists():
                shutil.rmtree(target_dir)
                deleted_path = str(target_dir.relative_to(self.root))

            return {
                "id": suite_id,
                "agent_id": agent_id,
                "deleted": True,
                "deleted_path": deleted_path,
            }

    def delete_agent(
        self,
        agent_id: str,
        *,
        confirm_id: str | None = None,
        delete_cases: bool = False,
        delete_recordings: bool = False,
        delete_results: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            spec = self.get_agent(agent_id)
            if spec is None:
                raise RegistryError(f"未找到智能体：{agent_id}", status_code=404)

            if spec.protected:
                raise RegistryError(f"受保护的内置智能体禁止删除：{agent_id}", status_code=400)

            want_cleanup = bool(delete_cases or delete_recordings or delete_results)
            if want_cleanup and confirm_id != agent_id:
                raise RegistryError(
                    "勾选清理磁盘关联文件时，必须提供与智能体 id 一致的 confirm_id",
                    status_code=400,
                )

            cases_target: Path | None = None
            recordings_target: Path | None = None
            result_targets: list[Path] = []

            if delete_cases:
                cases_target = _safe_subpath(self.root, spec.cases_dir, for_delete=True)
            if delete_recordings and spec.recordings_dir:
                recordings_target = _safe_subpath(self.root, spec.recordings_dir, for_delete=True)
            if delete_results:
                results_root = self.root / "results"
                if results_root.is_dir():
                    for entry in sorted(results_root.iterdir()):
                        if entry.is_dir() and _run_belongs_to_agent(entry, agent_id):
                            result_targets.append(_safe_subpath(self.root, entry, for_delete=True))

            # 受保护 / confirm_id / 路径校验全部通过后才开始改动磁盘
            self._seed_builtin_defaults()
            config_removed = False
            for suffix in (".yaml", ".yml"):
                cfg_path = self.agents_dir / f"{agent_id}{suffix}"
                if cfg_path.is_file():
                    cfg_path.unlink()
                    config_removed = True

            if spec.http and spec.http.secret_ref:
                self._delete_secret_if_unused(spec.http.secret_ref, exclude_id=agent_id)

            deleted_paths: list[str] = []
            deleted_results: list[str] = []

            if cases_target is not None and cases_target.exists():
                shutil.rmtree(cases_target)
                deleted_paths.append(str(cases_target.relative_to(self.root)))

            if recordings_target is not None and recordings_target.exists():
                shutil.rmtree(recordings_target)
                deleted_paths.append(str(recordings_target.relative_to(self.root)))

            for run_dir in result_targets:
                if run_dir.exists():
                    shutil.rmtree(run_dir)
                    rel = str(run_dir.relative_to(self.root))
                    deleted_results.append(run_dir.name)
                    deleted_paths.append(rel)

            return {
                "id": agent_id,
                "deleted": True,
                "config_removed": config_removed,
                "deleted_paths": deleted_paths,
                "deleted_results": deleted_results,
            }

    # -- 适配器构造与连通性校验 --------------------------------------

    def build_adapter(self, agent_id: str, **overrides: Any) -> BaseAdapter:
        spec = self.get_agent(agent_id)
        if spec is None:
            raise RegistryError(f"未找到智能体：{agent_id}", status_code=404)

        if spec.adapter_type == "builtin":
            return self._build_builtin_adapter(spec, **overrides)

        if spec.adapter_type == "cli" or (overrides.get("for_eval") and spec.cli is not None):
            assert spec.cli is not None
            from .adapters.cli_agent import CliAgentAdapter

            rec_override = overrides.get("recordings_dir")
            rec_dir = (
                Path(rec_override)
                if rec_override is not None
                else (
                    _safe_subpath(self.root, spec.recordings_dir)
                    if spec.recordings_dir
                    else (self.root / "recordings" / "cli" / spec.id)
                )
            )
            prompt_mode = overrides.get("prompt_mode") or "append"
            system_prompt = overrides.get("system_prompt")
            return CliAgentAdapter(
                name=spec.id,
                driver=spec.cli.driver,
                binary=spec.cli.binary,
                model=spec.cli.model,
                permission_mode=spec.cli.permission_mode,
                timeout_s=spec.cli.timeout_s,
                max_turns=spec.cli.max_turns,
                extra_args=tuple(spec.cli.extra_args),
                recordings_dir=rec_dir,
                record=bool(overrides.get("record", False)),
                system_prompt=system_prompt,
                prompt_mode=prompt_mode,
                capabilities=tuple(spec.capabilities),
            )

        if spec.adapter_type == "otel":
            from .adapters.otel import OtelAdapter

            rec_override = overrides.get("recordings_dir")
            rec_dir = (
                Path(rec_override)
                if rec_override is not None
                else (_safe_subpath(self.root, spec.recordings_dir) if spec.recordings_dir else None)
            )
            suite = overrides.get("suite")
            if suite is None:
                suite = spec.otel.suite if spec.otel and spec.otel.suite else spec.id
            plan_tool = overrides.get("plan_tool")
            if plan_tool is None and spec.otel is not None:
                plan_tool = spec.otel.plan_tool
            adapter = OtelAdapter(recordings_dir=rec_dir, suite=suite, plan_tool=plan_tool)
            adapter.name = spec.id
            adapter.capabilities = tuple(spec.capabilities)
            return adapter

        if spec.adapter_type == "http":
            assert spec.http is not None
            from .adapters.http_agent import HttpAgentAdapter

            rec_override = overrides.get("recordings_dir")
            rec_dir = (
                Path(rec_override)
                if rec_override is not None
                else (
                    _safe_subpath(self.root, spec.recordings_dir)
                    if spec.recordings_dir
                    else (self.root / "recordings" / spec.id)
                )
            )
            raw_prompt_mode = overrides.get("prompt_mode")
            prompt_override = overrides.get("system_prompt")
            prompt_mode = raw_prompt_mode or "append"
            if prompt_mode not in ("append", "replace"):
                raise RegistryError(f"非法 prompt_mode：{prompt_mode!r}", status_code=400)
            base_prompt = spec.http.system_prompt or ""
            if prompt_override is not None:
                override_text = str(prompt_override)
                if prompt_mode == "replace":
                    effective_prompt = override_text
                elif base_prompt and override_text:
                    effective_prompt = f"{base_prompt.rstrip()}\n\n{override_text.lstrip()}"
                else:
                    effective_prompt = override_text or base_prompt
            else:
                effective_prompt = base_prompt
            http_kwargs: dict[str, Any] = {
                "name": spec.id,
                "base_url": spec.http.base_url,
                "model": spec.http.model,
                "api_key": self.resolve_secret(spec.http.secret_ref),
                "system_prompt": effective_prompt,
                "timeout_s": spec.http.timeout_s,
                "temperature": spec.http.temperature,
                "extra_headers": dict(spec.http.extra_headers),
                "recordings_dir": rec_dir,
                "record": bool(overrides.get("record", False)),
                "capabilities": tuple(spec.capabilities),
            }
            if raw_prompt_mode is not None or prompt_override is not None:
                http_kwargs["prompt_mode"] = prompt_mode
            return HttpAgentAdapter(**http_kwargs)

        raise RegistryError(f"不支持的适配器类型：{spec.adapter_type}", status_code=400)

    def _build_builtin_adapter(self, spec: AgentSpec, **overrides: Any) -> BaseAdapter:
        kind = spec.builtin_adapter
        if kind == "campus_copilot":
            from .adapters.campus_copilot import CampusCopilotAdapter

            kwargs = {k: v for k, v in overrides.items() if k in ("store", "faults")}
            adapter: BaseAdapter = CampusCopilotAdapter(**kwargs)
        elif kind == "onegzus":
            from .adapters.onegzus import OneGzusAdapter

            kwargs = {k: v for k, v in overrides.items() if k in ("api_dir", "record")}
            adapter = OneGzusAdapter(**kwargs)
        elif kind == "library":
            from .adapters.library import LibraryAdapter

            allowed = {
                "record", "recordings_dir", "allow_existing", "force_overwrite",
                "record_repeat", "sample", "require_frozen", "cases_dir",
                "diagnostic_path", "agent_dir",
            }
            kwargs = {k: v for k, v in overrides.items() if k in allowed}
            if "recordings_dir" not in kwargs and spec.recordings_dir:
                kwargs["recordings_dir"] = _safe_subpath(self.root, spec.recordings_dir)
            adapter = LibraryAdapter(**kwargs)
        elif kind == "dsh":
            from .adapters.dsh import DshAdapter

            kwargs = {k: v for k, v in overrides.items() if k in ("record",)}
            adapter = DshAdapter(**kwargs)
        else:
            raise RegistryError(f"未知内置适配器：{kind}", status_code=400)

        adapter.capabilities = tuple(spec.capabilities)
        return adapter

    def test_http_config(
        self,
        http_config: HttpAdapterConfig | dict[str, Any],
        *,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        """测试未落盘或已落盘的 HTTP 端点配置连通性。"""
        try:
            cfg = (
                http_config
                if isinstance(http_config, HttpAdapterConfig)
                else HttpAdapterConfig.model_validate(http_config)
            )
        except ValidationError as exc:
            raise RegistryError(_validation_message("HTTP 配置校验失败", exc), status_code=400) from exc

        from .adapters.http_agent import test_http_connection

        resolved_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else self.resolve_secret(cfg.secret_ref)
        return test_http_connection(
            base_url=cfg.base_url,
            model=cfg.model,
            api_key=resolved_key,
            timeout_s=cfg.timeout_s,
            extra_headers=dict(cfg.extra_headers),
        )

    def test_agent(self, agent_id: str) -> dict[str, Any]:
        spec = self.get_agent(agent_id)
        if spec is None:
            raise RegistryError(f"未找到智能体：{agent_id}", status_code=404)

        cases_path = _safe_subpath(self.root, spec.cases_dir, for_delete=False)
        cases_ok = False
        cases_count = 0
        cases_detail = ""
        if cases_path.exists():
            try:
                loaded = load_cases(cases_path)
                cases_ok = True
                cases_count = len(loaded)
                cases_detail = f"已校验 {cases_count} 条用例"
            except CaseError as exc:
                cases_detail = str(exc)
        else:
            cases_detail = f"用例目录不存在：{spec.cases_dir}"

        if spec.adapter_type == "http":
            assert spec.http is not None
            conn = self.test_http_config(spec.http)
            return {
                "id": spec.id,
                "adapter_type": "http",
                "cases_dir": spec.cases_dir,
                "cases_ok": cases_ok,
                "cases_count": cases_count,
                "cases_detail": cases_detail,
                **conn,
            }

        if spec.adapter_type == "cli":
            assert spec.cli is not None
            binary_name = spec.cli.binary or ("claude" if spec.cli.driver == "claude-code" else "codex")
            found = shutil.which(binary_name) is not None or Path(binary_name).is_file()
            cli_detail = f"CLI {binary_name} {'已找到' if found else '未找到'}"
            return {
                "ok": cases_ok and found,
                "id": spec.id,
                "adapter_type": "cli",
                "cases_dir": spec.cases_dir,
                "cases_ok": cases_ok,
                "cases_count": cases_count,
                "detail": f"{cases_detail}；{cli_detail}",
            }

        if spec.adapter_type == "otel":
            rec_count = 0
            rec_ok = False
            rec_detail = "未配置 recordings_dir"
            if spec.recordings_dir:
                rec_path = _safe_subpath(self.root, spec.recordings_dir, for_delete=False)
                if rec_path.is_dir():
                    rec_files = list(rec_path.glob("*.json")) + list(rec_path.glob("*/*.json"))
                    rec_count = len(rec_files)
                    rec_ok = rec_count > 0
                    rec_detail = f"找到 {rec_count} 个 OTel 录制文件" if rec_ok else "录制目录为空"
                else:
                    rec_detail = f"录制目录不存在：{spec.recordings_dir}"
            ok = cases_ok and rec_ok
            detail = f"{cases_detail}；{rec_detail}"
            return {
                "ok": ok,
                "id": spec.id,
                "adapter_type": "otel",
                "cases_dir": spec.cases_dir,
                "cases_ok": cases_ok,
                "cases_count": cases_count,
                "recordings_dir": spec.recordings_dir,
                "recordings_count": rec_count,
                "detail": detail,
            }

        # builtin
        adapter_ok = False
        adapter_detail = ""
        try:
            self.build_adapter(spec.id)
            adapter_ok = True
            adapter_detail = f"内置适配器 {spec.builtin_adapter} 就绪"
        except Exception as exc:
            adapter_detail = f"内置适配器构造失败：{exc}"

        return {
            "ok": cases_ok and adapter_ok,
            "id": spec.id,
            "adapter_type": "builtin",
            "builtin_adapter": spec.builtin_adapter,
            "cases_dir": spec.cases_dir,
            "cases_ok": cases_ok,
            "cases_count": cases_count,
            "detail": f"{cases_detail}；{adapter_detail}",
        }
