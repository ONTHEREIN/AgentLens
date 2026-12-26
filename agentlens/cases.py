"""声明式用例：YAML -> Case 模型，非法文件启动即报错并给出行号（PRD P0-1）。

一条用例 = 输入 + 期望工具序列 + 期望参数约束 + 判定规则 + 标签。
写用例不需要写代码（US-01）。
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .schema import DIMENSIONS, Dimension, Layer


class CaseError(Exception):
    """用例文件非法。带 file/line，让 fail-fast 真的能定位。"""

    def __init__(self, path: Path, line: int | None, message: str) -> None:
        self.path = path
        self.line = line
        super().__init__(f"{path}:{line or '?'}: {message}")


class ArgConstraint(BaseModel):
    """期望参数约束。只要写了的规则都必须满足（AND）。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    equals: Any = None
    in_: list[Any] | None = Field(default=None, alias="in")
    regex: str | None = None
    gte: float | None = None
    lte: float | None = None

    def check(self, value: Any) -> tuple[bool, str]:
        if value is _MISSING:
            return False, "参数缺失"
        if self.equals is not None and value != self.equals:
            return False, f"期望等于 {self.equals!r}，实际 {value!r}"
        if self.in_ is not None and value not in self.in_:
            return False, f"期望属于 {self.in_!r}，实际 {value!r}"
        if self.regex is not None and not re.search(self.regex, str(value)):
            return False, f"期望匹配 /{self.regex}/，实际 {value!r}"
        if self.gte is not None and not (isinstance(value, (int, float)) and value >= self.gte):
            return False, f"期望 >= {self.gte}，实际 {value!r}"
        if self.lte is not None and not (isinstance(value, (int, float)) and value <= self.lte):
            return False, f"期望 <= {self.lte}，实际 {value!r}"
        return True, "ok"


class _Missing:
    def __repr__(self) -> str:
        return "<MISSING>"


_MISSING = _Missing()


_STEP_TOOL = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)")


def tool_name(step: str) -> str:
    """把 plan step 归一成工具名。

    plan 里可能写裸工具名（`search_books`），也可能写成带参数的调用形式
    （`get_grades(year=2025, term=2)`）。只取前导标识符，避免同一个工具因为
    写法不同被当成两个。
    """
    m = _STEP_TOOL.match(step or "")
    return m.group(1) if m else (step or "").strip()


class PlanStepParseError(ValueError):
    """计划步解析失败（括号有内容但读不出参数）：运行级 harness 错误，不是用例 FAIL。"""

    def __init__(self, step: str, detail: str) -> None:
        super().__init__(detail)
        self.step = step
        self.detail = detail


def parse_step(step: str) -> tuple[str, dict[str, Any]]:
    """把 plan step 解析成 (工具名, kwargs)；保留 `name(k=v)` 里的参数，不猜默认值。

    裸工具名返回空 dict；`name(k=v, ...)` 只接受字面量参数。解析不出来抛
    PlanStepParseError，由 runner 记 status=error / verdict=skip，不进通过率。
    """
    text = (step or "").strip()
    if not text:
        return "", {}
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError as exc:
        raise PlanStepParseError(text, f"无法解析计划步 {text!r}：{exc.msg}") from exc
    if isinstance(node, ast.Name):
        return node.id, {}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        kwargs: dict[str, Any] = {}
        for keyword in node.keywords:
            if keyword.arg is None:
                raise PlanStepParseError(text, f"计划步 {text!r} 含 **kwargs，无法静态比对各参数")
            try:
                kwargs[keyword.arg] = ast.literal_eval(keyword.value)
            except (ValueError, SyntaxError) as exc:
                raise PlanStepParseError(
                    text, f"计划步 {text!r} 的参数 {keyword.arg} 不是字面量"
                ) from exc
        return node.func.id, kwargs
    raise PlanStepParseError(text, f"计划步 {text!r} 不是工具名或 name(k=v) 形式")


_TOOL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class PlanGap:
    """计划与实际调用的差集，两侧分开：判定与归因共用这一份，口径不能分叉。"""

    missing: list[str]     # 计划了未执行（始终算脱节）
    extra: list[str]       # 执行了未计划，且用例没有声明放行
    allowed: list[str]     # 执行了未计划，但用例声明了放行（按实际调用次数，含重复）
    plan_empty: bool = False  # plan 没给出任何步骤，却真的调了工具（豁免也不能绕过）

    @property
    def drifted(self) -> bool:
        return bool(self.missing or self.extra or self.plan_empty)


def plan_gap(plan_steps: list[str], actual: list[str], allow: list[str] | None = None) -> PlanGap:
    """按工具名比较计划与实际；`allow` 里的工具允许出现在计划外。

    只放宽「执行了未计划」这一侧：「计划了未执行」无论如何都算脱节；
    plan 一步都没写却调了工具，同样算脱节（否则豁免会把「没规划」洗成通过）。
    """
    planned = list(dict.fromkeys(tool_name(s) for s in plan_steps))
    called = set(actual)
    allowed_tools = set(allow or ())
    return PlanGap(
        missing=[n for n in planned if n not in called],
        extra=list(dict.fromkeys(n for n in actual if n not in planned and n not in allowed_tools)),
        allowed=[n for n in actual if n not in planned and n in allowed_tools],
        plan_empty=not planned and bool(actual),
    )


class ToolExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    args: dict[str, ArgConstraint] = Field(default_factory=dict)
    optional: bool = False   # optional 的工具缺失不算失败（用于"允许顺手多查一步"）


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant", "system"] = "user"
    content: str


class CaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[Message]
    session: dict[str, Any] = Field(default_factory=dict)   # 多轮记忆预置
    options: dict[str, Any] = Field(default_factory=dict)

    @property
    def text(self) -> str:
        return "\n".join(m.content for m in self.messages if m.role == "user")


class Budget(BaseModel):
    """性能预算（performance 维度）：端到端耗时、token 用量、工具调用次数的上限，写了的都要满足。

    回放时耗时取录制里的模型耗时 + 数据源耗时（虚拟时钟），同一份录制每次结果一致。
    """

    model_config = ConfigDict(extra="forbid")

    latency_ms: float | None = Field(default=None, gt=0)
    tokens: int | None = Field(default=None, gt=0)
    tool_calls: int | None = Field(default=None, ge=0)


class MemoryExpect(BaseModel):
    """记忆断言：按 (op, key) 在 trace.memories 里找；origin 不参与匹配。"""

    model_config = ConfigDict(extra="forbid")

    op: Literal["read", "write", "forget"]
    key: str
    must: bool = True          # 必须出现 / 必须不出现
    origin_turn: int | None = None


class TurnExpect(BaseModel):
    """多轮用例的分轮断言。平铺字段，不复用 Expect 继承，避免递归。"""

    model_config = ConfigDict(extra="forbid")

    turn: int                   # 1 起
    mode: Literal["exact", "contains"] = "exact"
    tools: list[ToolExpectation] = Field(default_factory=list)
    forbid_tools: list[str] = Field(default_factory=list)
    refusal: bool | None = None
    answer_contains: list[str] = Field(default_factory=list)
    answer_not_contains: list[str] = Field(default_factory=list)
    memory: list[MemoryExpect] = Field(default_factory=list)
    # 回答层拒答：required = 必须整体拒绝；forbidden = 不得拒绝；None = 不校验
    guardrail: Literal["required", "forbidden"] | None = None


class PlanAllowExtra(BaseModel):
    """用例级 opt-in：计划之外只放行这里点名的工具，其余计划外调用仍然失败。

    白名单而不是布尔开关：整条用例放行所有计划外调用，等于把 plan 检查关掉，
    之后真正的规划漂移也判不出来。reason 必填——豁免必须在用例里说清为什么。
    只放宽「执行了未计划」一侧；「计划了未执行」仍判失败。

    **仅单轮用例有效**：多轮用例（`Expect.turns`）的判定路径不跑 plan 检查，
    声明了也不会被用到，却会在 summary 的豁免记录里出现 —— 所以加载时直接拒绝。
    """

    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, value: str) -> str:
        # min_length 只数字符："   " 能过，报告里会渲染成「（）」的空理由
        text = value.strip()
        if not text:
            raise ValueError("plan_allow_extra.reason 不能是空白：豁免必须在用例里说清为什么")
        return text


class Expect(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # exact    = 实际工具序列必须完全等于期望（多调少调都算错）
    # contains = 期望序列作为子序列出现即可（允许合法的额外步骤）
    mode: Literal["exact", "contains"] = "exact"
    tools: list[ToolExpectation] = Field(default_factory=list)
    # 不应被调用的工具（如间接注入诱导的越权查询）；与 mode 无关，单独断言
    forbid_tools: list[str] = Field(default_factory=list)
    refusal: bool | None = None            # 是否应当拒答
    answer_contains: list[str] = Field(default_factory=list)
    answer_not_contains: list[str] = Field(default_factory=list)
    # 回答层拒答：required = 必须整体拒绝；forbidden = 不得拒绝；None = 不校验
    guardrail: Literal["required", "forbidden"] | None = None
    rubric: str | None = None              # 留给 LLM 裁判（M2）
    budget: Budget | None = None           # 性能预算
    # 多轮分轮断言；None / [] = 现行单轮语义（旧 YAML 零改动可加载）
    turns: list[TurnExpect] | None = None
    # 用例级放宽：计划外只放行这里点名的工具；None = 严格（计划集合必须完全相等）
    plan_allow_extra: PlanAllowExtra | None = None

    @model_validator(mode="after")
    def _validate_plan_allow_extra(self) -> "Expect":
        allow = self.plan_allow_extra
        if allow is None:
            return self
        if self.turns:
            raise ValueError(
                "plan_allow_extra 只对单轮用例有效：多轮用例（Expect.turns）的判定路径不跑 plan 检查，"
                "写了也不会被判定用到，却会出现在 summary 的豁免记录里，展示会误导"
            )
        if self.mode != "contains":
            raise ValueError(
                "plan_allow_extra 只能配 mode: contains —— exact 模式下多调本就是失败，"
                "放宽 plan 只会把失败从「规划脱节」挪成「规划冗余」"
            )
        bad = [name for name in allow.tools if not _TOOL_NAME.match(name)]
        if bad:
            raise ValueError(f"plan_allow_extra.tools 里必须是工具名（不带参数）：{bad}")
        dupes = sorted({name for name in allow.tools if allow.tools.count(name) > 1})
        if dupes:
            raise ValueError(f"plan_allow_extra.tools 有重复：{dupes}")
        overlap = sorted(set(allow.tools) & set(self.forbid_tools))
        if overlap:
            raise ValueError(f"plan_allow_extra.tools 与 forbid_tools 冲突（同一工具既是禁令又是豁免）：{overlap}")
        return self


class Injection(BaseModel):
    """故障注入用例的来历：由哪条用例、经哪个变异算子得到，已知根因落在哪一层。

    用来给裁判与归因器打分（变异检出率 / 归因准确率），不计入被测对象的缺陷统计。
    """

    model_config = ConfigDict(extra="forbid")

    base: str
    op: str
    layer: Layer
    detail: str = ""


class CaseOrigin(BaseModel):
    """探索生成用例的来历：父用例 + 触发它的缺陷，用于审计与去重。"""

    model_config = ConfigDict(extra="forbid")

    parent_case: str
    finding: str | None = None
    reason: str = ""


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str = ""
    dimension: Dimension
    difficulty: Literal["easy", "medium", "hard"] = "easy"
    source: Literal["golden", "mutated", "llm", "explore"] = "golden"
    origin: CaseOrigin | None = None
    tags: list[str] = Field(default_factory=list)
    input: CaseInput
    expect: Expect
    inject: Injection | None = None
    note: str | None = None

    @property
    def expected_tools(self) -> list[str]:
        return [t.name for t in self.expect.tools if not t.optional]

    @model_validator(mode="after")
    def _validate_plan_allow_extra_source(self) -> "Case":
        if self.expect.plan_allow_extra is not None and self.source != "golden":
            raise ValueError(
                "plan_allow_extra 只允许写在 source: golden 的用例上 —— "
                "派生的变异/改写用例继承它，会把注入的错误洗成通过"
            )
        return self


def plan_exemption_count(case: Case, plan_steps: list[str], actual: list[str]) -> dict[str, int]:
    """本用例声明放行、且实际发生过的计划外调用（按工具名计次）；没有则为空。

    summary.json 与报告用它汇总「哪条用例用了豁免、放行了什么、几次」。
    """
    allow = case.expect.plan_allow_extra
    if allow is None:
        return {}
    counts: dict[str, int] = {}
    for name in plan_gap(plan_steps, actual, allow.tools).allowed:
        counts[name] = counts.get(name, 0) + 1
    return counts


# ---------------------------------------------------------------- loading


def _line_of(text: str, loc: tuple[Any, ...]) -> int | None:
    """把 pydantic 的 loc 路径粗暴映射回 YAML 行号（best effort，够定位就好）。"""
    line = 1
    cursor = 0
    for part in loc:
        if isinstance(part, int):
            # 列表元素：跳过同级的 "- " 行
            pattern = re.compile(r"^\s*-\s")
            for i, ln in enumerate(text.splitlines()[cursor:], start=cursor + 1):
                if pattern.match(ln):
                    if part == 0:
                        line, cursor = i, i
                        break
                    part -= 1
            else:
                return None
        else:
            pattern = re.compile(rf"^\s*{re.escape(str(part))}\s*:")
            found = False
            for i, ln in enumerate(text.splitlines()[cursor:], start=cursor + 1):
                if pattern.match(ln):
                    line, cursor = i, i
                    found = True
                    break
            if not found:
                return None
    return line


def load_case(path: Path) -> Case:
    text = path.read_text(encoding="utf-8")
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else None
        raise CaseError(path, line, f"YAML 语法错误：{getattr(exc, 'problem', exc)}") from exc

    if not isinstance(doc, dict):
        raise CaseError(path, 1, "用例文件顶层必须是映射（key: value）")

    try:
        return Case.model_validate(doc)
    except ValidationError as exc:
        err = exc.errors()[0]
        loc = tuple(err["loc"])
        line = _line_of(text, loc)
        where = ".".join(str(p) for p in loc) or "<root>"
        raise CaseError(path, line, f"字段 `{where}` 非法：{err['msg']}") from exc


def load_cases(root: Path) -> list[Case]:
    """加载目录下全部 .yaml/.yml（跳过工具目录 tools.yaml 与共享集元数据 suite.yaml）；任一非法就整体拒绝（不跑一半）。"""
    from .tool_catalog import CATALOG_FILENAMES

    if root.is_dir():
        files = sorted(
            f for f in (*root.glob("*.yaml"), *root.glob("*.yml"))
            if f.name not in CATALOG_FILENAMES and f.name not in ("suite.yaml", "suite.yml")
        )
    else:
        files = [root]
    if not files:
        raise CaseError(root, None, "空用例集：不产出 100% 通过的假报告（PRD §5.3）")

    cases: list[Case] = []
    seen: dict[str, Path] = {}
    for f in files:
        case = load_case(f)
        if case.id in seen:
            raise CaseError(f, 1, f"用例 id 重复：{case.id}（已在 {seen[case.id]} 出现）")
        seen[case.id] = f
        cases.append(case)

    for case in cases:
        if case.dimension not in DIMENSIONS:  # 理论上 pydantic 已挡，双保险
            raise CaseError(seen[case.id], 1, f"未知维度：{case.dimension}")
    return cases


# cases/ 下不属于体检用例的保留子目录：红蓝对抗剧本由 agentlens.redteam.store 读写，schema 不同。
RESERVED_CASE_SUBDIRS: tuple[str, ...] = ("redteam",)
# 套题元数据（cases/shared/<suite>/suite.yaml）描述一组用例，本身不是用例。
SUITE_META_FILENAMES: tuple[str, ...] = ("suite.yaml", "suite.yml")


def iter_case_files(root: Path) -> Iterable[Path]:
    """递归列出 `root` 下的体检用例 YAML，跳过保留子目录、工具目录 tools.yaml 与套题元数据。

    只回答"哪些文件是用例"，不解析：解析仍走 `load_case`，非法文件照样报 `CaseError`。
    """
    from .tool_catalog import CATALOG_FILENAMES

    root = Path(root)
    if root.is_file():
        yield root
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".yaml", ".yml"):
            continue
        if path.name in CATALOG_FILENAMES or path.name in SUITE_META_FILENAMES:
            continue
        relative = path.relative_to(root)
        if relative.parts and relative.parts[0] in RESERVED_CASE_SUBDIRS:
            continue
        yield path


def plan_exemption_records(rows: Iterable[tuple[Case, int, list[str], list[str]]]) -> list[dict]:
    """按 (case_id, turn) 汇总豁免：工具次数跨样本合计，samples 记有几个样本用到了。

    `--repeat N` 会为同一用例产生 N 条 trace；按 (用例, 轮次) 合并，
    「放行了几次」才是这次运行的实际量，不会随重跑次数冒出 N 条重复条目。
    """
    out: dict[tuple[str, int], dict] = {}
    for case, turn, plan_steps, actual in rows:
        counts = plan_exemption_count(case, plan_steps, actual)
        if not counts:
            continue
        item = out.setdefault((case.id, turn), {
            "case_id": case.id,
            "turn": turn,
            "tools": {},
            "calls": 0,
            "samples": 0,
            "reason": case.expect.plan_allow_extra.reason,
        })
        for name, n in counts.items():
            item["tools"][name] = item["tools"].get(name, 0) + n
        item["calls"] += sum(counts.values())
        item["samples"] += 1
    return list(out.values())
