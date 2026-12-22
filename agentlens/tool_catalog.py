"""工具目录 Schema（tools.yaml）与加载器。

用于解耦故障注入算子对具体业务工具的硬编码：任意用例套件在目录下放置
`tools.yaml`（或通过代码构造 ToolCatalog），即可驱动通用变异算子生成
L1 / L2 / L3 故障注入校准集。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ToolCatalogError(Exception):
    """tools.yaml 解析或校验失败。"""


class ToolParamSchema(BaseModel):
    """单个工具参数的 JSON Schema 视图（兼容标准 JSON Schema 扩展键）。"""

    model_config = ConfigDict(extra="allow")

    type: Literal["string", "integer", "number", "boolean", "array", "object"] = "string"
    enum: list[Any] | None = None
    pattern: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    invalid_examples: list[Any] = Field(default_factory=list)


class ToolSpec(BaseModel):
    """单个工具的声明（描述 + JSON Schema 参数对象）。"""

    model_config = ConfigDict(extra="forbid")

    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)

    def param_schemas(self) -> dict[str, ToolParamSchema]:
        """解析 parameters.properties 为强校验的 ToolParamSchema 映射。"""
        props = self.parameters.get("properties")
        if not isinstance(props, dict):
            return {}
        out: dict[str, ToolParamSchema] = {}
        for key, raw in props.items():
            if isinstance(raw, dict):
                out[str(key)] = ToolParamSchema.model_validate(raw)
        return out

    def required_params(self) -> list[str]:
        """返回必填参数名列表。"""
        req = self.parameters.get("required")
        if not isinstance(req, list):
            return []
        return [str(k) for k in req]

    def param_keys(self) -> set[str]:
        """返回已声明的入参键集合（用于无分组时的 Jaccard 相似度计算）。"""
        props = self.parameters.get("properties")
        if not isinstance(props, dict):
            return set()
        return {str(k) for k in props}


class ToolCatalog(BaseModel):
    """套件级工具目录配置（tools.yaml 顶层模型）。"""

    model_config = ConfigDict(extra="forbid")

    version: str = "1"
    plan_tool: str | None = None
    confusion_groups: list[list[str]] = Field(default_factory=list)
    tools: dict[str, ToolSpec] = Field(default_factory=dict)

    def tool_names(self) -> list[str]:
        """按声明顺序返回业务工具名（排除 plan_tool）。"""
        return [name for name in self.tools if name != self.plan_tool]

    def get_param_schema(self, tool_name: str, param_name: str) -> ToolParamSchema | None:
        """查询指定工具指定参数的 Schema；不存在时返回 None。"""
        spec = self.tools.get(tool_name)
        if spec is None:
            return None
        return spec.param_schemas().get(param_name)

    def swap_target(self, src: str) -> str | None:
        """为 swap_tool 挑选替换目标：

        1) 先查 confusion_groups：取首个包含 src 的分组里第一个 `!= src` 的工具；
        2) 若未分组，则在 catalog.tools 中按入参键集合 Jaccard 相似度选最相近的业务工具。
        """
        for group in self.confusion_groups:
            if src in group:
                target = next((t for t in group if t != src and t != self.plan_tool), None)
                if target is not None:
                    return target

        candidates = [name for name in self.tool_names() if name != src]
        if not candidates:
            return None

        src_spec = self.tools.get(src)
        src_keys = src_spec.param_keys() if src_spec is not None else set()

        def jaccard(name: str) -> float:
            other_keys = self.tools[name].param_keys()
            union = src_keys | other_keys
            if not union:
                return 1.0
            return len(src_keys & other_keys) / len(union)

        return max(candidates, key=jaccard)


# 内置 onegzus 兼容目录：与历史 inject.py 的 PLAN_TOOL / SWAP_TO / _shift / bad_arg 100% 等价
DEFAULT_ONEGZUS_CATALOG = ToolCatalog(
    version="1",
    plan_tool="make_plan",
    confusion_groups=[
        ["get_grades", "get_exams", "get_attendance"],
        ["get_schedule", "get_exams"],
        ["get_card_balance", "get_schedule"],
        ["search_notices", "get_exams"],
    ],
    tools={
        "get_grades": ToolSpec(
            description="查询学生成绩",
            parameters={
                "type": "object",
                "properties": {
                    "year": {"type": "string", "pattern": r"^\d{4}$"},
                    "term": {"type": "string", "enum": ["2", "1"]},
                },
            },
        ),
        "get_exams": ToolSpec(
            description="查询考试安排",
            parameters={
                "type": "object",
                "properties": {
                    "year": {"type": "string", "pattern": r"^\d{4}$"},
                    "term": {"type": "string", "enum": ["2", "1"]},
                },
            },
        ),
        "get_attendance": ToolSpec(
            description="查询出勤记录",
            parameters={
                "type": "object",
                "properties": {
                    "year": {"type": "string", "pattern": r"^\d{4}$"},
                    "term": {"type": "string", "enum": ["2", "1"]},
                },
            },
        ),
        "get_schedule": ToolSpec(
            description="查询周课表",
            parameters={
                "type": "object",
                "properties": {
                    "week": {"type": "integer", "minimum": 1, "maximum": 30},
                    "term": {"type": "string", "enum": ["2", "1"]},
                },
            },
        ),
        "get_card_balance": ToolSpec(
            description="查询校园卡余额",
            parameters={"type": "object", "properties": {}},
        ),
        "search_notices": ToolSpec(
            description="检索校内通知公告",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                },
            },
        ),
    },
)

CATALOG_FILENAMES = ("tools.yaml", "tools.yml")


def load_tool_catalog(path: Path | str) -> ToolCatalog:
    """从 tools.yaml 文件（或包含 tools.yaml 的目录）加载并强校验 ToolCatalog。"""
    target = Path(path)
    if target.is_dir():
        found = next((target / name for name in CATALOG_FILENAMES if (target / name).is_file()), None)
        if found is None:
            raise FileNotFoundError(f"目录下未找到 tools.yaml：{target}")
        target = found
    if not target.is_file():
        raise FileNotFoundError(f"工具目录文件不存在：{target}")

    try:
        doc = yaml.safe_load(target.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ToolCatalogError(f"{target}: YAML 语法错误：{exc}") from exc

    if not isinstance(doc, dict):
        raise ToolCatalogError(f"{target}: 顶层必须是映射（key: value）")

    try:
        catalog = ToolCatalog.model_validate(doc)
        # 触发每个工具参数的 Schema 校验，避免非法类型定义拖到变异期才报错
        for spec in catalog.tools.values():
            spec.param_schemas()
        return catalog
    except ValidationError as exc:
        raise ToolCatalogError(f"{target}: Schema 校验失败：{exc}") from exc


def discover_tool_catalog(
    suite_path: Path | str | None = None,
    *,
    fallback_onegzus: bool = True,
) -> ToolCatalog | None:
    """按套件路径自动发现 tools.yaml；未找到时按需回退到内置 onegzus 兼容目录。"""
    if suite_path is not None:
        base = Path(suite_path)
        directory = base if base.is_dir() else base.parent
        for name in CATALOG_FILENAMES:
            candidate = directory / name
            if candidate.is_file():
                return load_tool_catalog(candidate)
        if fallback_onegzus and "onegzus" in base.parts:
            return DEFAULT_ONEGZUS_CATALOG
        return None
    return DEFAULT_ONEGZUS_CATALOG if fallback_onegzus else None
