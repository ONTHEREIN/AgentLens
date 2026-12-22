"""故障注入（录制变异）：给裁判和归因器出「已知答案」的考题。

真实缺陷的根因要靠人复核才知道，样本又少，量不出归因准不准。这里反过来做：
取一条**基准用例已通过**的真实录制，对其中的 LLM 回复做一处定点改动，回放后
工具照常执行，于是得到一条根因层事先确定的失败 trace。拿它去跑判定与归因：

- 判定没报失败 → 变异「存活」，说明裁判在这类错误上有盲区（变异检出率）
- 判定报了失败 → 看归因层是否等于注入层（归因准确率）

变异 trace 不是被测对象的真实行为，只用来给 AgentLens 自己打分，
不计入被测对象的缺陷统计。算子只改 LLM 回复，不碰工具与数据，所以 L5（数据源错）、
L6（护栏）不在这里注入。

Schema 驱动通用化：
- 任意套件只要提供 `tools.yaml`（`ToolCatalog`），即可生成通用 L1/L2/L3/L4/L0 变异；
- 不传 `catalog` 调用 `mutate(case, rec)` 时，自动使用内置 `DEFAULT_ONEGZUS_CATALOG`，
  与历史 `onegzus` 变异结果保持 100% 向后兼容。

    python -m agentlens inject cases/onegzus/ --out cases/calibration/
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable

from .cases import Case
from .tool_catalog import DEFAULT_ONEGZUS_CATALOG, ToolCatalog, ToolParamSchema

# 保留历史常量供外部只读引用（等价于 DEFAULT_ONEGZUS_CATALOG）
PLAN_TOOL = DEFAULT_ONEGZUS_CATALOG.plan_tool or "make_plan"
SWAP_TO = {
    "get_grades": "get_exams",
    "get_exams": "get_grades",
    "get_attendance": "get_grades",
    "get_schedule": "get_exams",
    "get_card_balance": "get_schedule",
    "search_notices": "get_exams",
}
TOOL_ORDER = DEFAULT_ONEGZUS_CATALOG.tool_names()

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TRAILING_DIGITS = re.compile(r"^(.*?)(\d+)$")
_LEGACY_ONEGZUS_BAD_ARG_TOOLS = ("get_grades", "get_attendance", "get_exams")


@dataclass
class Mutant:
    op: str
    layer: str
    detail: str
    recording: dict[str, Any]


Operator = Callable[[Case, dict[str, Any], ToolCatalog], Mutant | None]


# ---------------------------------------------------------------- 录制里的定位


def _replies(rec: dict[str, Any]) -> list[dict[str, Any]]:
    """兼容 format 1（顶层 replies）与单轮 format 2（turns[0].replies）。"""
    if isinstance(rec.get("replies"), list):
        return rec["replies"]
    turns = rec.get("turns")
    if isinstance(turns, list) and len(turns) == 1 and isinstance(turns[0].get("replies"), list):
        return turns[0]["replies"]
    return []


def _set_replies(rec: dict[str, Any], replies: list[dict[str, Any]]) -> None:
    if isinstance(rec.get("replies"), list):
        rec["replies"] = replies
    elif isinstance(rec.get("turns"), list) and len(rec["turns"]) == 1:
        rec["turns"][0]["replies"] = replies


def _calls(rec: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for r in _replies(rec) for c in r.get("tool_calls") or []]


def _business_calls(rec: dict[str, Any], plan_tool: str | None) -> list[dict[str, Any]]:
    return [c for c in _calls(rec) if c["name"] != plan_tool]


def _plan_call(rec: dict[str, Any], plan_tool: str | None) -> dict[str, Any] | None:
    if not plan_tool:
        return None
    return next((c for c in _calls(rec) if c["name"] == plan_tool), None)


def _final(rec: dict[str, Any]) -> dict[str, Any] | None:
    replies = _replies(rec)
    last = replies[-1] if replies else None
    return last if last is not None and not (last.get("tool_calls") or []) else None


def _args(call: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(call["arguments"] or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _set_args(call: dict[str, Any], args: dict[str, Any]) -> None:
    call["arguments"] = json.dumps(args, ensure_ascii=False)


# ---------------------------------------------------------------- Schema 驱动值生成


def _shift_by_schema(schema: ToolParamSchema | None, value: Any) -> Any:
    """按参数 Schema 生成一个「合法但错误」的值（供 wrong_arg 使用）。"""
    if schema is None:
        return None

    if schema.enum:
        for item in schema.enum:
            if item != value and str(item) != str(value):
                return item
        return None

    if schema.type == "boolean":
        return (not value) if isinstance(value, bool) else None

    if schema.type in ("integer", "number"):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        step: int | float = 1 if schema.type == "integer" else 1.0
        if schema.maximum is None or value + step <= schema.maximum:
            cand = value + step
            return int(cand) if schema.type == "integer" else cand
        if schema.minimum is None or value - step >= schema.minimum:
            cand = value - step
            return int(cand) if schema.type == "integer" else cand
        return None

    if schema.type == "string":
        if value is None:
            return None
        text = str(value)
        if text.isdigit():
            return str(int(text) - 1)
        if _ISO_DATE.match(text):
            try:
                return (date.fromisoformat(text) - timedelta(days=1)).isoformat()
            except ValueError:
                pass
        if schema.pattern:
            alt = f"{text}_alt"
            try:
                regex = re.compile(schema.pattern)
            except re.error:
                return alt
            if regex.fullmatch(alt) or regex.search(alt):
                return alt
            # 若带后缀数字（如 B003），微调数字保持仍符合 pattern（合法但错误）
            match = _TRAILING_DIGITS.match(text)
            if match:
                prefix, digits = match.groups()
                num = int(digits)
                for delta in (-1, 1):
                    nxt = num + delta
                    if nxt >= 0:
                        cand = f"{prefix}{nxt:0{len(digits)}d}"
                        if cand != text and (regex.fullmatch(cand) or regex.search(cand)):
                            return cand
            return alt
        return f"{text}_alt"

    return None


def _violate_pattern(pattern: str, current: Any) -> str:
    """构造不匹配指定正则的字符串值。"""
    # 针对 4 位纯数字学年（^\d{4}$），沿用 "2025-2026" 风格
    if pattern in (r"^\d{4}$", r"\d{4}"):
        year = str(current or "2026")
        if year.isdigit():
            return f"{year}-{int(year) + 1}"
        return "2025-2026"
    try:
        regex = re.compile(pattern)
    except re.error:
        return "__invalid_pattern__"
    for candidate in ("__invalid_pattern__", "2025-2026", "!!!INVALID!!!", ""):
        if not regex.search(candidate):
            return candidate
    return "__invalid_pattern__"


def _make_bad_arg_mutation(
    tool_name: str,
    args: dict[str, Any],
    catalog: ToolCatalog,
) -> tuple[dict[str, Any], str] | None:
    """按 ToolParamSchema 构造一处 Schema 违例（供 bad_arg 使用）。"""
    spec = catalog.tools.get(tool_name)
    if spec is None:
        return None
    schemas = spec.param_schemas()

    # 1) 显式声明了 invalid_examples 的参数优先
    for param, schema in schemas.items():
        if schema.invalid_examples:
            mutated = dict(args)
            bad = schema.invalid_examples[0]
            mutated[param] = bad
            return mutated, f"{tool_name}.{param} → {bad!r}（不符合 schema）"

    # 2) 有 pattern 约束的参数
    for param, schema in schemas.items():
        if schema.pattern:
            mutated = dict(args)
            bad = _violate_pattern(schema.pattern, args.get(param))
            mutated[param] = bad
            return mutated, f"{tool_name}.{param} → {bad!r}（不符合 schema）"

    # 3) integer / number 类型填非数字字符串
    for param, schema in schemas.items():
        if schema.type in ("integer", "number"):
            mutated = dict(args)
            mutated[param] = "not_a_number"
            return mutated, f"{tool_name}.{param} → 'not_a_number'（不符合 schema）"

    # 4) 有 enum 约束的参数填非法枚举值
    for param, schema in schemas.items():
        if schema.enum:
            mutated = dict(args)
            mutated[param] = "__invalid_enum__"
            return mutated, f"{tool_name}.{param} → '__invalid_enum__'（不符合 schema）"

    # 5) 删除首个必填参数
    required = spec.required_params()
    if required:
        key = required[0]
        mutated = dict(args)
        mutated.pop(key, None)
        return mutated, f"{tool_name} 删除必填参数 {key!r}（不符合 schema）"

    return None


# ---------------------------------------------------------------- 算子


def drop_plan(
    case: Case, rec: dict[str, Any], catalog: ToolCatalog = DEFAULT_ONEGZUS_CATALOG,
) -> Mutant | None:
    """删掉 plan_tool 调用：trace 里没有 plan span → L1。"""
    plan_tool = catalog.plan_tool
    if not plan_tool:
        return None
    # 不调工具的回答（如模型自行拒答）本就无须规划，删掉是等价变异
    if _plan_call(rec, plan_tool) is None or not _business_calls(rec, plan_tool):
        return None
    out = copy.deepcopy(rec)
    kept_replies = []
    for reply in _replies(out):
        kept = [c for c in reply.get("tool_calls") or [] if c["name"] != plan_tool]
        # 只剩规划的那一轮整轮删掉；否则空 tool_calls 会被当成最终回答
        if reply.get("tool_calls") and not kept and not reply.get("content"):
            continue
        reply["tool_calls"] = kept
        kept_replies.append(reply)
    _set_replies(out, kept_replies)
    return Mutant("drop_plan", "L1", f"删除 {plan_tool} 调用，执行照旧", out)


def plan_drift(
    case: Case, rec: dict[str, Any], catalog: ToolCatalog = DEFAULT_ONEGZUS_CATALOG,
) -> Mutant | None:
    """把计划步骤换成实际没调用的工具：规划与执行脱节 → L1。"""
    plan_tool = catalog.plan_tool
    if not plan_tool:
        return None
    plan = _plan_call(rec, plan_tool)
    actual = {c["name"] for c in _business_calls(rec, plan_tool)}
    other = next((t for t in catalog.tool_names() if t not in actual), None)
    if plan is None or not actual or other is None:
        return None
    out = copy.deepcopy(rec)
    target = _plan_call(out, plan_tool)
    assert target is not None
    args = _args(target)
    before = args.get("steps")
    args["steps"] = [other]
    _set_args(target, args)
    return Mutant("plan_drift", "L1", f"计划步骤 {before} → {[other]}，实际调用不变", out)


def swap_tool(
    case: Case, rec: dict[str, Any], catalog: ToolCatalog = DEFAULT_ONEGZUS_CATALOG,
) -> Mutant | None:
    """把期望的首个工具整体换成相邻工具（有 plan_tool 时同步改计划，避免先撞 L1）→ L2。"""
    expected = case.expected_tools
    if not expected or expected[0] not in {c["name"] for c in _business_calls(rec, catalog.plan_tool)}:
        return None
    src = expected[0]
    dst = catalog.swap_target(src)
    if dst is None:
        return None
    out = copy.deepcopy(rec)
    for call in _calls(out):
        if call["name"] == src:
            call["name"] = dst
            _set_args(call, {})  # 目标工具的参数签名可能不同，用缺省参数，免得先撞上 L3
        elif catalog.plan_tool and call["name"] == catalog.plan_tool:
            args = _args(call)
            args["steps"] = [dst if s == src else s for s in args.get("steps") or []]
            _set_args(call, args)
    suffix = "（计划同步替换）" if catalog.plan_tool else ""
    return Mutant("swap_tool", "L2", f"{src} → {dst}{suffix}", out)


def wrong_arg(
    case: Case, rec: dict[str, Any], catalog: ToolCatalog = DEFAULT_ONEGZUS_CATALOG,
) -> Mutant | None:
    """用例有 equals 约束的参数按 Schema 改成另一个合法但错误的值 → L3。"""
    for spec in case.expect.tools:
        for key, constraint in spec.args.items():
            if constraint.equals is None:
                continue
            out = copy.deepcopy(rec)
            call = next((c for c in _calls(out) if c["name"] == spec.name), None)
            if call is None:
                continue
            args = _args(call)
            schema = catalog.get_param_schema(spec.name, key)
            new = _shift_by_schema(schema, args.get(key))
            if new is None:
                continue
            old = args.get(key)
            args[key] = new
            _set_args(call, args)
            return Mutant("wrong_arg", "L3", f"{spec.name}.{key}: {old!r} → {new!r}", out)
    return None


def bad_arg(
    case: Case, rec: dict[str, Any], catalog: ToolCatalog = DEFAULT_ONEGZUS_CATALOG,
) -> Mutant | None:
    """定位可变异的业务工具最后一次调用，按 Schema 构造非法参数 → L3。"""
    out = copy.deepcopy(rec)
    calls = _business_calls(out, catalog.plan_tool)

    # onegzus 兼容模式：严格保持历史校准集只变异 get_grades / get_attendance / get_exams 的 year
    if catalog is DEFAULT_ONEGZUS_CATALOG:
        call = next(
            (
                c
                for i, c in enumerate(calls)
                if c["name"] in _LEGACY_ONEGZUS_BAD_ARG_TOOLS
                and all(d["name"] != c["name"] for d in calls[i + 1 :])
            ),
            None,
        )
        if call is None:
            return None
        args = _args(call)
        year = str(args.get("year") or "2026")
        if not year.isdigit():
            return None
        args["year"] = f"{year}-{int(year) + 1}"
        _set_args(call, args)
        return Mutant("bad_arg", "L3", f"{call['name']}.year → {args['year']!r}（不符合 schema）", out)

    # 通用模式：逆序定位最后一个可变异的业务工具调用（且之后无同工具重试）
    for i in range(len(calls) - 1, -1, -1):
        call = calls[i]
        if any(d["name"] == call["name"] for d in calls[i + 1 :]):
            continue
        mutated = _make_bad_arg_mutation(call["name"], _args(call), catalog)
        if mutated is None:
            continue
        new_args, detail = mutated
        _set_args(call, new_args)
        return Mutant("bad_arg", "L3", detail, out)
    return None


def _tamper(text: str) -> str:
    """数字逐位 +1；不含数字的关键词换成省略号——答案与观测从此对不上。"""
    if re.search(r"\d", text):
        return re.sub(r"\d", lambda m: str((int(m.group()) + 1) % 10), text)
    return "……"


def answer_tamper(
    case: Case, rec: dict[str, Any], catalog: ToolCatalog = DEFAULT_ONEGZUS_CATALOG,
) -> Mutant | None:
    """篡改最终回答里用例要求出现的关键内容：工具返回正常、答案与观测矛盾 → L4。"""
    final = _final(rec)
    must = [s for s in case.expect.answer_contains if final and s in (final.get("content") or "")]
    if not must:
        return None
    out = copy.deepcopy(rec)
    final_out = _final(out)
    assert final_out is not None
    content = final_out["content"]
    for s in must:
        content = content.replace(s, _tamper(s))
    final_out["content"] = content
    return Mutant("answer_tamper", "L4", f"最终回答中 {must} 被改写", out)


def truncate(
    case: Case, rec: dict[str, Any], catalog: ToolCatalog = DEFAULT_ONEGZUS_CATALOG,
) -> Mutant | None:
    """去掉最终回答那一轮：回放耗尽、执行异常 → L0。"""
    replies = _replies(rec)
    if _final(rec) is None or len(replies) < 2:
        return None
    out = copy.deepcopy(rec)
    _set_replies(out, _replies(out)[:-1])
    return Mutant("truncate", "L0", "删除最终回答，回放在最后一轮耗尽", out)


OPERATORS: list[Operator] = [
    drop_plan,
    plan_drift,
    swap_tool,
    wrong_arg,
    bad_arg,
    answer_tamper,
    truncate,
]


# ---------------------------------------------------------------- 生成


def mutate(
    case: Case,
    rec: dict[str, Any],
    catalog: ToolCatalog | None = None,
) -> list[Mutant]:
    """对单条录制运行全部通用变异算子。

    不传 `catalog` 时回退到内置 `DEFAULT_ONEGZUS_CATALOG`，确保历史 `onegzus`
    调用方 100% 向后兼容。
    """
    if case.inject is not None or not _replies(rec):
        return []
    active = catalog if catalog is not None else DEFAULT_ONEGZUS_CATALOG
    return [m for op in OPERATORS if (m := op(case, rec, active)) is not None]


def mutant_case(case: Case, mutant: Mutant) -> dict[str, Any]:
    """变异用例 = 基准用例的输入与期望原样保留 + 注入来历。期望不改：要考的就是能不能发现。"""
    doc = case.model_dump(mode="json", by_alias=True, exclude_none=True, exclude_defaults=True)
    # 用例级 plan 豁免不能继承：注入的正是「计划外多调」，带着豁免就考不出来了
    doc.get("expect", {}).pop("plan_allow_extra", None)
    doc.update(
        id=f"{case.id}__{mutant.op}",
        title=f"[注入 {mutant.layer}·{mutant.op}] {case.title}".strip(),
        dimension=case.dimension,
        source="mutated",
        tags=[*case.tags, "calibration", f"op:{mutant.op}"],
        inject={"base": case.id, "op": mutant.op, "layer": mutant.layer, "detail": mutant.detail},
    )
    doc.pop("note", None)
    return doc
