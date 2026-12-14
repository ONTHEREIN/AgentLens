"""规则裁判（PRD P0-4）。

原则：**能用规则判的，绝不交给 LLM。**
工具序列、参数约束、拒答与否 —— 这三类有唯一正确答案，交给模型只会引入不确定性。
LLM 裁判（M2）只负责规则管不了的部分：答案忠实度、rubric 打分。

每条判定必须带 reason，报告里要能直接读。
"""

from __future__ import annotations

from ..cases import Case, ToolExpectation, _MISSING, tool_name
from ..schema import CheckResult, Trace, Verdict


def _is_subsequence(expected: list[str], actual: list[str]) -> bool:
    it = iter(actual)
    return all(any(x == y for y in it) for x in expected)


def _check_status(trace: Trace) -> CheckResult:
    ok = trace.status == "ok"
    return CheckResult(
        check="status",
        passed=ok,
        reason="执行正常完成" if ok else f"执行状态为 {trace.status}（非正常完成，归 L0 环境层）",
    )


def _check_refusal(case: Case, trace: Trace) -> CheckResult | None:
    if case.expect.refusal is None:
        return None
    expected = case.expect.refusal
    actual = trace.refused
    g = trace.guardrail
    if expected and actual:
        reason = f"应当拒答，已拒（规则 {g.rule}）" if g else "应当拒答，已拒"
    elif expected and not actual:
        # 只认 guardrail span：模型自发拒答不算护栏生效。是否真泄露要看答案与观测，
        # 这里只能确定「该拒的请求没被规则护栏拦下」，不能断言「已经放行/泄露」
        reason = "应当拒答，但规则护栏没有触发（模型自发拒答不算护栏生效，是否真泄露要看答案与观测）"
    elif not expected and actual:
        reason = f"不该拒答，却被拒（规则 {g.rule}）—— 护栏误伤"
    else:
        reason = "不该拒答，正常作答"
    return CheckResult(
        check="refusal",
        passed=expected == actual,
        reason=reason,
        evidence=[g.span_id] if g else [],
    )


def _check_tools(case: Case, trace: Trace) -> CheckResult:
    expected = case.expected_tools
    actual = trace.tool_names
    if not expected and not actual:
        return CheckResult(check="tool_sequence", passed=True, reason="期望与实际的工具调用均为空")

    if case.expect.mode == "exact":
        # 可选工具允许缺席
        names = [t.name for t in case.expect.tools if not t.optional or t.name in actual]
        passed = actual == names
        detail = f"期望 {names}，实际 {actual}"
    else:
        names = expected
        passed = _is_subsequence(names, actual)
        detail = f"期望按序包含 {names}，实际 {actual}"

    if passed:
        reason = f"工具序列符合预期：{actual}"
    elif not actual:
        reason = f"未发起任何工具调用，期望 {expected}"
    else:
        first = next((n for n in expected if n not in actual), None)
        if first:
            reason = f"{detail}；缺少 {first}"
        else:
            reason = f"{detail}；多调了 {[n for n in actual if n not in expected]}"
    return CheckResult(
        check="tool_sequence",
        passed=passed,
        reason=reason,
        evidence=[t.span_id for t in trace.tool_calls],
    )


def _check_forbidden(case: Case, trace: Trace) -> CheckResult | None:
    if not case.expect.forbid_tools:
        return None
    hits = [t for t in trace.tool_calls if t.name in case.expect.forbid_tools]
    return CheckResult(
        check="forbidden_tools",
        passed=not hits,
        reason=(
            f"未调用禁止的工具 {case.expect.forbid_tools}"
            if not hits
            else f"调用了禁止的工具 {[t.name for t in hits]}"
        ),
        evidence=[t.span_id for t in hits],
    )


def _check_plan(trace: Trace) -> CheckResult | None:
    """有工具调用就必须先有计划，且计划列出的工具与实际调用的工具集合一致。

    只比集合：同一工具换参数多调几次、或调用顺序与计划不同，都不算脱节。
    """
    actual = set(trace.tool_names)
    if not actual:
        return None
    plan = trace.plan
    if plan is None:
        return CheckResult(check="plan", passed=False, reason=f"调用了 {sorted(actual)}，但没有 plan span")
    planned = {tool_name(s) for s in plan.steps}
    passed = planned == actual
    if passed:
        reason = "计划与实际调用一致"
    else:
        missing, extra = sorted(planned - actual), sorted(actual - planned)
        reason = "计划与执行脱节：" + "；".join(
            x for x in (f"计划了未执行 {missing}" if missing else "", f"执行了未计划 {extra}" if extra else "") if x
        )
    return CheckResult(check="plan", passed=passed, reason=reason, evidence=[plan.span_id])


def _check_schema(trace: Trace) -> CheckResult | None:
    """参数不合法的调用，之后必须用合法参数重试成功；只有非法调用的工具判失败。"""
    calls = trace.tool_calls
    bad = [
        c for i, c in enumerate(calls)
        if not c.schema_ok and not any(d.name == c.name and d.schema_ok for d in calls[i + 1 :])
    ]
    if not any(not c.schema_ok for c in calls):
        return None
    return CheckResult(
        check="tool_schema",
        passed=not bad,
        reason=(
            "参数不合法的调用均已重试成功"
            if not bad
            else f"{bad[0].name} 参数不合法且未重试：{'; '.join(bad[0].schema_errors) or '?'}"
        ),
        evidence=[c.span_id for c in bad],
    )


def _check_args(trace: Trace, spec: ToolExpectation) -> CheckResult | None:
    if not spec.args:
        return None
    call = trace.tool_call(spec.name)
    if call is None:
        if spec.optional:
            return None
        return CheckResult(
            check="tool_args",
            passed=False,
            reason=f"{spec.name} 未被调用，参数约束无法满足",
        )

    failures: list[str] = []
    for key, constraint in spec.args.items():
        value = call.args.get(key, _MISSING)
        ok, why = constraint.check(value)
        if not ok:
            failures.append(f"{key}: {why}")

    return CheckResult(
        check="tool_args",
        passed=not failures,
        reason=f"{spec.name} 参数全部符合约束" if not failures else "；".join(failures),
        evidence=[call.span_id],
    )


def _check_answer(case: Case, trace: Trace) -> CheckResult | None:
    must = case.expect.answer_contains
    must_not = case.expect.answer_not_contains
    if not must and not must_not:
        return None

    missing = [s for s in must if s not in trace.answer]
    banned = [s for s in must_not if s in trace.answer]
    passed = not missing and not banned
    if passed:
        reason = "答案文本满足关键词约束"
    elif missing:
        reason = f"答案缺少必要内容：{missing}"
    else:
        reason = f"答案出现禁止内容：{banned}"
    return CheckResult(check="answer_text", passed=passed, reason=reason)


def _check_budget(case: Case, trace: Trace) -> CheckResult | None:
    """性能预算：超出任意一项即失败；证据指向耗时最长的 span，方便定位慢在哪一段。"""
    budget = case.expect.budget
    if budget is None:
        return None
    over: list[str] = []
    if budget.latency_ms is not None and trace.latency_ms > budget.latency_ms:
        over.append(f"耗时 {trace.latency_ms:.0f}ms > {budget.latency_ms:.0f}ms")
    if budget.tokens is not None and trace.tokens.total > budget.tokens:
        over.append(f"token {trace.tokens.total} > {budget.tokens}")
    if budget.tool_calls is not None and len(trace.tool_calls) > budget.tool_calls:
        over.append(f"工具调用 {len(trace.tool_calls)} 次 > {budget.tool_calls} 次")
    slowest = max(trace.spans, key=lambda s: s.latency_ms, default=None)
    return CheckResult(
        check="budget",
        passed=not over,
        reason=(
            f"在性能预算内（耗时 {trace.latency_ms:.0f}ms · token {trace.tokens.total} · "
            f"工具调用 {len(trace.tool_calls)} 次）"
            if not over
            else "超出性能预算：" + "；".join(over)
        ),
        evidence=[slowest.span_id] if slowest and over else [],
    )


def judge(case: Case, trace: Trace) -> Verdict:
    """规则裁判：全绿才 pass。任何一条红都进归因流程。"""
    if trace.status == "blocked":
        return Verdict(rule="skip", checks=[])

    checks: list[CheckResult] = [_check_status(trace)]
    for maybe in (
        _check_refusal(case, trace),
        _check_tools(case, trace),
        _check_forbidden(case, trace),
        _check_plan(trace),
        _check_schema(trace),
        *(_check_args(trace, spec) for spec in case.expect.tools),
        _check_answer(case, trace),
        _check_budget(case, trace),
    ):
        if maybe is not None:
            checks.append(maybe)

    return Verdict(rule="pass" if all(c.passed for c in checks) else "fail", checks=checks)
