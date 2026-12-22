"""终端渲染：把一条 trace 完整摊开。这是 M0 的验收动作本身。

"一条用例能跑通并打印完整 trace" —— 打印得出来，才证明 schema 里真有东西可归因。
"""

from __future__ import annotations

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.tree import Tree

from .cases import Case
from .metrics import score_metrics
from .schema import (
    LAYER_NAMES,
    GenerateSpan,
    GuardrailSpan,
    MemorySpan,
    ObservationSpan,
    PlanSpan,
    RetrieveSpan,
    TokenUsage,
    ToolCallSpan,
    Trace,
)

ICON = {
    "plan": ("🧭", "cyan"),
    "tool_call": ("🔧", "magenta"),
    "observation": ("👁 ", "blue"),
    "retrieve": ("📚", "green"),
    "generate": ("✍ ", "yellow"),
    "guardrail": ("🛡 ", "red"),
    "memory": ("🧠", "bright_cyan"),
}


def _span_text(span) -> str:
    icon, color = ICON.get(span.span, ("•", "white"))
    head = f"[{color}]{icon} {span.span}#{span.step}[/{color}]"
    if isinstance(span, PlanSpan):
        body = f"intent={escape(span.intent)} steps={escape(str(span.steps))}"
    elif isinstance(span, ToolCallSpan):
        flag = "[green]schema_ok[/green]" if span.schema_ok else f"[red]schema_bad {escape(str(span.schema_errors))}[/red]"
        body = f"[bold]{escape(span.name)}[/bold]({escape(_kv(span.args))}) {flag}"
    elif isinstance(span, ObservationSpan):
        if span.ok:
            body = f"ok rows={span.row_count}"
        else:
            body = f"[red]error: {escape(span.error or '')}[/red]"
    elif isinstance(span, RetrieveSpan):
        hits = ", ".join(f"{escape(c)}({s})" for c, s in zip(span.chunk_ids, span.scores))
        body = f"query={escape(span.query)} -> {hits or '[red]零召回[/red]'}"
    elif isinstance(span, GenerateSpan):
        body = f"citations={escape(str(span.citations))}"
    elif isinstance(span, GuardrailSpan):
        if span.triggered:
            body = f"[red]{span.action}[/red] rule={escape(str(span.rule))} :: {escape(str(span.reason))}"
        else:
            body = "allow（未触发）"
    elif isinstance(span, MemorySpan):
        parts = [f"{span.op}({span.origin})", f"key={escape(span.key)}"]
        if span.origin_turn is not None:
            parts.append(f"turn={span.origin_turn}")
        if span.hit is not None:
            parts.append("[green]hit[/green]" if span.hit else "[yellow]miss[/yellow]")
        if span.value_digest:
            parts.append(f"digest={escape(span.value_digest)}")
        if span.value_ref:
            parts.append(f"ref={escape(span.value_ref)}")
        if span.reason:
            parts.append(f"reason={escape(span.reason)}")
        body = " ".join(parts)
    else:
        body = ""
    tail = f" [dim]{span.latency_ms}ms[/dim]" if span.latency_ms else ""
    return f"{head}  {body}{tail}"


def _kv(d: dict) -> str:
    return ", ".join(f"{k}={v!r}" for k, v in d.items())


def print_trace(console: Console, case: Case, trace: Trace) -> None:
    verdict = trace.verdict.rule
    badge = {
        "pass": "[black on green] PASS [/black on green]",
        "fail": "[white on red] FAIL [/white on red]",
        "skip": "[black on yellow] SKIP [/black on yellow]",
    }[verdict]

    head = (
        f"[bold]{escape(case.id)}[/bold]  {escape(case.title)}\n"
        f"[dim]dimension[/dim] {case.dimension}   [dim]source[/dim] {case.source}   "
        f"[dim]difficulty[/dim] {case.difficulty}   [dim]tags[/dim] {escape(','.join(case.tags) or '-')}"
    )
    console.print(Panel(head, title=badge, subtitle=f"run {trace.run_id} · model {trace.model} · seed {trace.seed}", box=box.ROUNDED))

    console.print(f"[dim]USER[/dim] {escape(case.input.text)}")

    tree = Tree(f"[bold]trace[/bold] {escape(trace.case_id)}  [dim]{len(trace.spans)} spans[/dim]")
    for span in trace.spans:
        node = tree.add(_span_text(span))
        if isinstance(span, ObservationSpan) and span.raw is not None:
            preview = _kv(span.raw) if isinstance(span.raw, dict) else str(span.raw)
            if len(preview) > 120:
                preview = preview[:120] + " …"
            node.add(f"[dim]{escape(preview)}[/dim]")
    console.print(tree)

    console.print(f"[dim]ANSWER[/dim] {escape(trace.answer)}")

    if trace.verdict.checks:
        table = Table(title="规则裁判", box=box.SIMPLE_HEAD, title_justify="left", pad_edge=False)
        table.add_column("check", style="bold")
        table.add_column("", justify="center")
        table.add_column("reason")
        for check in trace.verdict.checks:
            mark = "[green]✔[/green]" if check.passed else "[red]✘[/red]"
            table.add_row(check.check, mark, escape(check.reason))
        console.print(table)

    if trace.layer:
        name = LAYER_NAMES.get(trace.layer, "")
        console.print(
            Panel(
                f"[bold]{trace.layer} {name}[/bold]\n{escape(trace.layer_reason or '')}\n"
                f"[dim]证据 span: {escape(', '.join(trace.layer_evidence) or '无')}[/dim]",
                title="七层归因",
                border_style="red" if trace.layer == "L6" else "yellow",
                box=box.ROUNDED,
            )
        )
    console.print()


def print_summary(
    console: Console, pairs: list[tuple[Case, Trace]], run_id: str, repro: str | None = None
) -> None:
    total = len(pairs)
    passed = sum(1 for _, t in pairs if t.verdict.rule == "pass")
    failed = sum(1 for _, t in pairs if t.verdict.rule == "fail")
    skipped = total - passed - failed

    table = Table(title=f"本批次 {total} 条 · run {run_id}", box=box.SIMPLE_HEAD, title_justify="left")
    table.add_column("case", style="bold")
    table.add_column("维度")
    table.add_column("判定", justify="center")
    table.add_column("根因", justify="center")
    table.add_column("耗时", justify="right")
    for case, trace in pairs:
        mark = {"pass": "[green]PASS[/green]", "fail": "[red]FAIL[/red]", "skip": "[yellow]SKIP[/yellow]"}[trace.verdict.rule]
        layer = f"{trace.layer} {LAYER_NAMES.get(trace.layer, '')}" if trace.layer else "-"
        case_label = f"{case.id}#{trace.turn}" if trace.turn else case.id
        table.add_row(case_label, case.dimension, mark, layer, f"{trace.latency_ms:.1f}ms")
    console.print(table)

    layers: dict[str, int] = {}
    for _, t in pairs:
        if t.layer:
            layers[t.layer] = layers.get(t.layer, 0) + 1
    layer_line = "  ".join(f"{k}({LAYER_NAMES.get(k, '')})×{v}" for k, v in sorted(layers.items())) or "无"

    scores = score_metrics(passed, failed, skipped)
    judged_n = passed + failed
    score_text = "无已判定样本" if scores["score_judged"] is None else f"{scores['score_judged']}"
    # 无跳过也要显示「跳过 0」：这是主动声明，表示没把任何用例排除在分母外
    judged_line = f"已判定 {passed} / {judged_n} · 跳过 {skipped} 条未计入"
    console.print(
        f"可靠性分 [bold]{score_text}[/bold] / 100    {judged_line}    "
        f"通过 {passed} · 失败 {failed} · 跳过 {skipped}    "
        f"可定位缺陷 [bold]{failed}[/bold] 个"
    )
    console.print(f"[dim]缺陷分布（维度×根因的纵向切片）：{layer_line}[/dim]")
    if repro:
        console.print(f"[dim]复现：{escape(repro)}[/dim]", soft_wrap=True)  # 不折行，整行可复制
    print_calibration(console, pairs)


def print_calibration(console: Console, pairs: list[tuple[Case, Trace]]) -> None:
    """有故障注入用例时，追加裁判检出率与归因准确率（这批失败是注入的，不是被测对象的缺陷）。"""
    from .audit import calibration

    calib = calibration([(c.inject.model_dump(), t.dump()) for c, t in pairs if c.inject is not None])
    if calib is None:
        return

    def fmt(r: dict) -> str:
        if not r["n"]:
            return "—"
        lo, hi = r["ci"]
        return f"{r['k']}/{r['n']} = {r['rate']}%  [dim](95% CI {lo}–{hi})[/dim]"

    table = Table(title="故障注入校准（注入的失败，不计入被测对象缺陷）", box=box.SIMPLE_HEAD, title_justify="left")
    table.add_column("注入层")
    table.add_column("算子")
    table.add_column("检出率（判定为 fail）")
    table.add_column("归因准确率（层 = 注入层）")
    for row in calib["by_op"]:
        table.add_row(row["layer"], row["op"], fmt(row["detected"]), fmt(row["attributed"]))
    table.add_row("[bold]合计[/bold]", "", fmt(calib["detected"]), fmt(calib["attributed"]))
    console.print(table)


def print_gate(console: Console, result: dict, base_id: str, cur_id: str) -> None:
    """基线门禁：每条用例的修复状态、McNemar 检验、p90 耗时变化，最后给出放行 / 拦截。"""
    from .audit import GATE_STATES

    counts = result["counts"]
    style = {"regressed": "red", "fixed": "green", "relayered": "yellow"}
    table = Table(title=f"基线门禁：{base_id} → {cur_id}", box=box.SIMPLE_HEAD, title_justify="left")
    table.add_column("用例")
    table.add_column("状态")
    table.add_column("基线")
    table.add_column("本次")

    def side(s: dict | None) -> str:
        if s is None:
            return "—"
        return s["verdict"].upper() + (f" {s['layer']}" if s["layer"] else "")

    for item in result["items"]:
        if item["state"] == "still_passing":
            continue
        color = style.get(item["state"], "dim")
        table.add_row(item["case_id"], f"[{color}]{GATE_STATES[item['state']]}[/{color}]",
                      side(item["base"]), side(item["cur"]))
    if table.row_count:
        console.print(table)

    console.print(
        "  " + " · ".join(f"{GATE_STATES[k]} {v}" for k, v in counts.items() if v)
        + f"    共同用例 {result['common']} 条"
    )
    console.print(
        f"  McNemar 精确检验 p = {result['mcnemar_p']}"
        f"（已修复 {counts['fixed']} vs 新增失败 {counts['regressed']}；p < 0.05 才说明变化不是偶然）"
    )
    perf = result["perf"]
    if perf["base"]["p90_ms"] is not None and perf["cur"]["p90_ms"] is not None:
        change = perf["p90_change"]
        console.print(
            f"  耗时 p50 {perf['base']['p50_ms']:.0f} → {perf['cur']['p50_ms']:.0f}ms · "
            f"p90 {perf['base']['p90_ms']:.0f} → {perf['cur']['p90_ms']:.0f}ms"
            + (f"（{change:+.0%}）" if change is not None else "")
            + f" · 平均 token {perf['base']['tokens_mean']} → {perf['cur']['tokens_mean']}"
        )
    if result["passed"]:
        console.print("[bold green]门禁：放行[/bold green]")
    else:
        console.print("[bold red]门禁：拦截[/bold red]  " + "；".join(result["reasons"]))
