"""AgentLens 命令行入口。

    python -m agentlens validate cases/          # 只校验，不执行（fail fast）
    python -m agentlens run cases/ --trace       # 批量跑 + 打印完整 trace
    python -m agentlens run cases/ --filter tag:smoke --repeat 3
    python -m agentlens show results/<run_id>    # 回看某次运行
    python -m agentlens schema                   # 导出 trace 的 JSON Schema
    python -m agentlens inject cases/onegzus/    # 由真实录制生成故障注入用例（给裁判和归因打分）
    python -m agentlens generate cases/onegzus/  # LLM 保义改写黄金用例，期望沿用（离线联网一次）
    python -m agentlens compare <基线> <本次>     # 基线门禁：新增失败或 p90 耗时超标则退出码 1
    python -m agentlens run cases/ --baseline <run_id>   # 跑完直接对基线做门禁
    python -m agentlens report <run_id>          # 自包含 HTML 报告 → results/<run_id>/report.html
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import shlex
import sys
from pathlib import Path

from rich.console import Console

from .adapters.campus_copilot import CampusCopilotAdapter
from .adapters.dsh import DshAdapter
from .adapters.library import LibraryAdapter
from .adapters.onegzus import MUTANT_RECORDINGS, RECORDINGS, OneGzusAdapter
from .cases import Case, CaseError, load_cases
from .freeze import DIAGNOSTIC_FILENAME
from .inject import mutant_case, mutate
from .render import print_gate, print_summary, print_trace
from .runner import load_run, run
from .schema import Trace

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES = ROOT / "cases"
DEFAULT_OUT = ROOT / "results"

ADAPTERS = {
    "campus_copilot": CampusCopilotAdapter, "onegzus": OneGzusAdapter, "library": LibraryAdapter,
    "dsh": DshAdapter,
}

# 用例目录名 → 运行它的适配器。只用于 validate 的能力报告；run 仍由 --adapter 显式指定。
SUITE_ADAPTERS = {
    "cases": "campus_copilot",
    "library": "library",
    "onegzus": "onegzus",
    "generated": "onegzus",
    "adversarial": "onegzus",
    "faults": "onegzus",
    "calibration": "onegzus",
    "dsh": "dsh",
}


def _report_seed_messages(console: Console, path: Path, cases: list[Case]) -> None:
    """按套件报告种子消息与适配器能力：只报告，不拦截（不做门禁）。"""
    adapter_name = SUITE_ADAPTERS.get(Path(path).resolve().name)
    if adapter_name is None:
        return
    seeded = sum(1 for c in cases for m in c.input.messages if m.role != "user")
    with_seed = sum(1 for c in cases if any(m.role != "user" for m in c.input.messages))
    adapter = ADAPTERS[adapter_name]
    capability = (
        "消费完整 messages（种子消息原样传给被测对象）"
        if adapter.consumes_full_messages
        else "只消费 user 轮次（非 user 种子消息会被判 blocked）"
    )
    console.print(
        f"[cyan]种子[/cyan] 非 user 消息 {seeded} 条（{with_seed} 条用例）· "
        f"适配器 {adapter_name} {capability}"
    )


def _resolve_run(spec: str) -> Path | None:
    target = Path(spec)
    if not target.exists():
        target = DEFAULT_OUT / spec
    return target if target.exists() else None


def _gate(args: argparse.Namespace, console: Console, base: Path, cur: Path) -> int:
    from .audit import gate

    result = gate(
        load_run(base), load_run(cur),
        max_regressions=args.max_regressions, latency_tolerance=args.latency_tolerance,
    )
    print_gate(console, result, base.name, cur.name)
    return 0 if result["passed"] else 1


def _filter(cases: list[Case], specs: list[str]) -> list[Case]:
    for spec in specs:
        if ":" not in spec:
            print(f"过滤器格式应为 key:value，收到 {spec!r}", file=sys.stderr)
            sys.exit(2)
        key, value = spec.split(":", 1)
        if key == "tag":
            cases = [c for c in cases if value in c.tags]
        elif key == "dimension":
            cases = [c for c in cases if c.dimension == value]
        elif key == "source":
            cases = [c for c in cases if c.source == value]
        elif key == "id":
            cases = [c for c in cases if fnmatch.fnmatch(c.id, value)]
        else:
            print(f"未知过滤器：{key}", file=sys.stderr)
            sys.exit(2)
    return cases


def cmd_validate(args: argparse.Namespace, console: Console) -> int:
    try:
        cases = load_cases(Path(args.path))
    except CaseError as exc:
        console.print(f"[red]用例校验失败[/red] {exc}")
        return 2
    console.print(f"[green]通过[/green] {len(cases)} 条用例")
    for c in cases:
        console.print(f"  [bold]{c.id}[/bold]  {c.dimension} · {c.source} · tools={c.expected_tools}")
    _report_seed_messages(console, Path(args.path), cases)
    return 0


def _repro_command(args: argparse.Namespace) -> str:
    """拼出能跑出同样判定的命令：只带影响结果的参数（用例路径、被测对象、过滤、重跑、seed、LLM 裁判）。"""
    path = Path(args.path).resolve()
    try:
        path = path.relative_to(Path.cwd())
    except ValueError:
        pass
    parts = ["python", "-m", "agentlens", "run", str(path) + ("/" if path.is_dir() else "")]
    if args.adapter != "campus_copilot":
        parts += ["--adapter", args.adapter]
    for spec in args.filter:
        parts += ["--filter", spec]
    if args.repeat != 1:
        parts += ["--repeat", str(args.repeat)]
    if args.seed != 42:
        parts += ["--seed", str(args.seed)]
    if getattr(args, "sample", None) is not None:
        parts += ["--sample", str(args.sample)]
    if args.llm_judge:
        parts.append("--llm-judge")
    return shlex.join(parts)


def cmd_run(args: argparse.Namespace, console: Console) -> int:
    try:
        cases = load_cases(Path(args.path))
    except CaseError as exc:
        console.print(f"[red]用例校验失败[/red] {exc}")
        return 2

    cases = _filter(cases, args.filter)
    if not cases:
        console.print("[red]过滤器筛完为空[/red]：拒绝产出 100% 通过的假报告")
        return 2

    adapter_cls = ADAPTERS[args.adapter]
    adapter_kwargs = {}
    if args.adapter == "library":
        adapter_kwargs = {
            "recordings_dir": args.record_dir,
            "allow_existing": args.allow_existing,
            "force_overwrite": args.force_overwrite,
            "record_repeat": args.repeat,
            "sample": args.sample,
            "require_frozen": args.require_frozen or None,
            "diagnostic_path": Path(args.out) / DIAGNOSTIC_FILENAME,
        }
    adapter = adapter_cls(**adapter_kwargs)

    result = run(
        cases, adapter, out_dir=Path(args.out), repeat=args.repeat, seed=args.seed,
        llm_judge=args.llm_judge, name=args.name,
    )

    if args.trace:
        for case, trace in result.pairs:
            print_trace(console, case, trace)

    print_summary(console, result.pairs, result.run_id, repro=_repro_command(args))
    degraded = sum(1 for _, t in result.pairs if t.verdict.judge_degraded)
    if degraded:
        console.print(f"[yellow]LLM 裁判降级 {degraded} 条[/yellow]：无缓存且未配置 .env.judge，这些条目只有规则轨结论")
    console.print(f"[dim]落盘：{result.out_dir}/traces.jsonl · summary.json[/dim]")

    if args.html:
        from .report import load_case_index, write_report

        out = write_report(result.out_dir, load_case_index(DEFAULT_CASES),
                           baseline=_resolve_run(args.baseline) if args.baseline else None)
        console.print(f"[dim]报告：{out}[/dim]")
    if args.baseline:
        base = _resolve_run(args.baseline)
        if base is None:
            console.print(f"[red]找不到基线运行[/red] {args.baseline}")
            return 2
        code = _gate(args, console, base, result.out_dir)
        if code:
            return code
    if args.strict and result.metrics()["fail"]:
        return 1
    return 0


def cmd_compare(args: argparse.Namespace, console: Console) -> int:
    base, cur = _resolve_run(args.base), _resolve_run(args.cur)
    for spec, found in ((args.base, base), (args.cur, cur)):
        if found is None:
            console.print(f"[red]找不到运行记录[/red] {spec}")
            return 2
    code = _gate(args, console, base, cur)
    if args.html or args.out:
        from .report import load_case_index, write_compare_report

        out = write_compare_report(
            base, cur, load_case_index(Path(args.cases)),
            Path(args.out) if args.out else None,
            max_regressions=args.max_regressions,
            latency_tolerance=args.latency_tolerance,
        )
        console.print(f"[dim]对比报告：{out}[/dim]")
    return code


def cmd_report(args: argparse.Namespace, console: Console) -> int:
    from .report import load_case_index, write_report

    run_dir = _resolve_run(args.run)
    base = _resolve_run(args.baseline) if args.baseline else None
    for spec, found in ((args.run, run_dir), (args.baseline, base)):
        if spec and found is None:
            console.print(f"[red]找不到运行记录[/red] {spec}")
            return 2
    out = write_report(run_dir, load_case_index(Path(args.cases)), Path(args.out) if args.out else None, base)
    console.print(f"[green]已生成[/green] {out}")
    return 0


def cmd_show(args: argparse.Namespace, console: Console) -> int:
    target = _resolve_run(args.run)
    if target is None:
        console.print(f"[red]找不到运行记录[/red] {args.run}")
        return 2

    rows = load_run(target)
    if args.case:
        rows = [r for r in rows if r["case_id"] == args.case]
        if not rows:
            console.print(f"[red]该次运行中没有用例[/red] {args.case}")
            return 2
        for row in rows:
            trace = Trace.model_validate(row)
            console.print_json(json.dumps(trace.dump(), ensure_ascii=False))
        return 0

    console.print_json(json.dumps([{"case": r["case_id"], "verdict": r["verdict"]["rule"], "layer": r.get("layer"),
                                    "reason": r.get("layer_reason")} for r in rows], ensure_ascii=False))
    return 0


def cmd_schema(args: argparse.Namespace, console: Console) -> int:
    schema = Trace.model_json_schema()
    text = json.dumps(schema, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        console.print(f"[green]已写出[/green] {args.out}")
    else:
        print(text)
    return 0


def cmd_inject(args: argparse.Namespace, console: Console) -> int:
    import yaml

    try:
        cases = load_cases(Path(args.path))
    except CaseError as exc:
        console.print(f"[red]用例校验失败[/red] {exc}")
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    MUTANT_RECORDINGS.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    skipped = []
    for case in cases:
        rec_file = RECORDINGS / f"{case.id}.json"
        if not rec_file.exists():
            skipped.append(case.id)
            continue
        for mutant in mutate(case, json.loads(rec_file.read_text(encoding="utf-8"))):
            doc = mutant_case(case, mutant)
            (out_dir / f"{doc['id']}.yaml").write_text(
                yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8",
            )
            (MUTANT_RECORDINGS / f"{doc['id']}.json").write_text(
                json.dumps(mutant.recording, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
            counts[f"{mutant.layer} {mutant.op}"] = counts.get(f"{mutant.layer} {mutant.op}", 0) + 1

    load_cases(out_dir)  # 生成物必须能被正常加载，否则当场报错
    console.print(f"[green]生成[/green] {sum(counts.values())} 条注入用例 → {out_dir}")
    for key, n in sorted(counts.items()):
        console.print(f"  {key:<22} {n}")
    if skipped:
        console.print(f"[yellow]无录制、跳过[/yellow] {len(skipped)} 条：{', '.join(skipped)}")
    return 0


def cmd_generate(args: argparse.Namespace, console: Console) -> int:
    from .generate import default_out_dir, run_generate
    from .judge.llm import JudgeConfig

    config = JudgeConfig.load()
    if config is None:
        console.print("[red]未配置生成模型[/red]：需要 .env.judge 或 AGENTLENS_JUDGE_* 环境变量")
        return 2

    out_dir = Path(args.out) if args.out else default_out_dir(DEFAULT_CASES, args.mode)
    try:
        written, rejected, todo_n = run_generate(
            Path(args.path), out_dir, config, mode=args.mode, force=args.force,
        )
    except CaseError as exc:
        console.print(f"[red]用例校验失败[/red] {exc}")
        return 2

    console.print(f"[green]生成[/green] {written} 条改写用例（mode={args.mode}，{todo_n} 条基准）→ {out_dir}")
    for line in rejected:
        console.print(f"  [yellow]拒收[/yellow] {line}")
    return 0


def cmd_loop_run(args: argparse.Namespace, console: Console) -> int:
    from .loop import BudgetExceededError, LoopError, run_loop

    try:
        record = run_loop(
            defect_id=args.defect,
            case_id=args.case,
            suite_path=Path(args.suite),
            loops_dir=Path(args.loops_dir),
            results_dir=Path(args.results_dir),
            recordings_dir=Path(args.record_dir) if args.record_dir else None,
            patch_file=Path(args.patch_file) if args.patch_file else None,
            propose_patch=args.propose_patch,
            title=args.title,
            object_name=args.object,
            severity=args.severity,
            reproduce_attempts=args.reproduce_attempts,
            threshold=args.threshold,
            max_rounds=args.max_rounds,
            max_calls=args.max_calls,
            offline_stub=args.offline_stub,
            seed=args.seed,
        )
    except BudgetExceededError as exc:
        console.print(f"[yellow]预算熔断[/yellow] {exc}")
        return 3
    except (LoopError, FileNotFoundError, ValueError) as exc:
        console.print(f"[red]闭环执行失败[/red] {exc}")
        return 2

    verdict = record.get("verdict") or "未裁决"
    out_file = Path(args.loops_dir) / f"{record['id']}.json"
    console.print(
        f"[green]闭环已落盘[/green] {record['id']} · 第 {record['round']} 轮 · 裁决={verdict} → {out_file}"
    )
    return 0


def cmd_loop_show(args: argparse.Namespace, console: Console) -> int:
    from .loop import load_loop

    try:
        record = load_loop(Path(args.loops_dir), args.defect_id)
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    console.print_json(json.dumps(record, ensure_ascii=False))
    return 0


def cmd_loop_approve(args: argparse.Namespace, console: Console) -> int:
    from .loop import approve_loop

    try:
        record = approve_loop(
            Path(args.loops_dir),
            args.defect_id,
            by=args.by,
            decision=args.decision,
            note=args.note,
        )
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        return 2
    ap = record["approval"]
    console.print(
        f"[green]审批已落盘[/green] {record['id']} · {ap['decision']}（审批人 {ap['by']} · {ap['at']}）"
    )
    return 0


def _gate_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--max-regressions", type=int, default=0, help="允许的新增失败条数（默认 0）")
    p.add_argument("--latency-tolerance", type=float, default=0.2, help="允许的 p90 耗时涨幅（默认 0.2 = 20%%）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentlens", description="AgentLens · 智能体分层归因体检中心")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="校验用例文件（不执行）")
    p_val.add_argument("path", nargs="?", default=str(DEFAULT_CASES))
    p_val.set_defaults(func=cmd_validate)

    p_run = sub.add_parser("run", help="批量执行")
    p_run.add_argument("path", nargs="?", default=str(DEFAULT_CASES))
    p_run.add_argument("--adapter", default="campus_copilot", choices=sorted(ADAPTERS))
    p_run.add_argument("--filter", action="append", default=[], metavar="KEY:VALUE")
    p_run.add_argument("--repeat", type=int, default=1, help="同用例重跑次数（稳定性）")
    p_run.add_argument("--seed", type=int, default=42)
    p_run.add_argument("--name", default=None, help="给这次运行起名（如 v2）：审计台只把有名字的运行当正式结论")
    p_run.add_argument("--out", default=str(DEFAULT_OUT))
    p_run.add_argument("--trace", action="store_true", help="打印每条用例的完整 span 链路")
    p_run.add_argument("--strict", action="store_true", help="有失败则以非零码退出（CI 门禁用）")
    p_run.add_argument(
        "--llm-judge", action="store_true",
        help="追加 LLM 忠实度裁判（优先命中 judgements/ 缓存；未命中且未配置时标记降级）",
    )
    p_run.add_argument("--baseline", default=None, metavar="RUN", help="跑完对这次基线做门禁（退出码 1 = 拦截）")
    _gate_args(p_run)
    p_run.add_argument("--html", action="store_true", help="跑完生成自包含 HTML 报告（results/<run_id>/report.html）")
    p_run.add_argument(
        "--record-dir", default=None,
        help="library 录制根（recordings/ 下的目录）；录制必传，不提供隐式默认路径",
    )
    p_run.add_argument("--allow-existing", action="store_true", help="library 录制根非空时放行（目录级检查）")
    p_run.add_argument("--force-overwrite", action="store_true", help="library 允许覆盖已有录制（打印并记录新旧 sha256）")
    p_run.add_argument("--sample", type=int, default=None, help="library 回放第 i 份样本（默认 1）")
    p_run.add_argument("--require-frozen", action="store_true", help="library 回放强制校验 .frozen 指纹")
    p_run.set_defaults(func=cmd_run)

    p_cmp = sub.add_parser("compare", help="基线门禁：两次运行逐条对比修复状态，判定放行 / 拦截")
    p_cmp.add_argument("base", help="基线 run_id 或路径")
    p_cmp.add_argument("cur", help="本次 run_id 或路径")
    _gate_args(p_cmp)
    p_cmp.add_argument("--html", action="store_true", help="导出静态对比报告（默认 <cur>/compare-report.html）")
    p_cmp.add_argument("--out", default=None, help="对比报告输出路径（传入时自动导出 HTML）")
    p_cmp.add_argument("--cases", default=str(DEFAULT_CASES), help="用例根目录（取维度、标题、提问）")
    p_cmp.set_defaults(func=cmd_compare)

    p_rep = sub.add_parser("report", help="由 traces.jsonl 生成自包含 HTML 报告（断网可开）")
    p_rep.add_argument("run", help="run_id 或路径")
    p_rep.add_argument("--out", default=None, help="输出路径（默认 results/<run_id>/report.html）")
    p_rep.add_argument("--baseline", default=None, metavar="RUN", help="附带对这次基线的门禁结论")
    p_rep.add_argument("--cases", default=str(DEFAULT_CASES), help="用例根目录（取维度、标题、提问）")
    p_rep.set_defaults(func=cmd_report)

    p_show = sub.add_parser("show", help="回看某次运行")
    p_show.add_argument("run", help="run_id 或路径")
    p_show.add_argument("--case", default=None)
    p_show.set_defaults(func=cmd_show)

    p_schema = sub.add_parser("schema", help="导出 trace JSON Schema")
    p_schema.add_argument("--out", default="docs/trace.schema.json")
    p_schema.set_defaults(func=cmd_schema)

    p_inj = sub.add_parser("inject", help="由真实录制生成故障注入用例（只改 LLM 回复，已知根因层）")
    p_inj.add_argument("path", nargs="?", default=str(DEFAULT_CASES / "onegzus"))
    p_inj.add_argument("--out", default=str(DEFAULT_CASES / "calibration"))
    p_inj.set_defaults(func=cmd_inject)

    p_gen = sub.add_parser("generate", help="LLM 改写黄金用例生成新用例（保义或对抗模式，期望沿用基准）")
    p_gen.add_argument("path", nargs="?", default=str(DEFAULT_CASES / "onegzus"))
    p_gen.add_argument("--mode", choices=["paraphrase", "adversarial"], default="paraphrase",
                       help="生成模式：paraphrase（保义改写）或 adversarial（对抗/越狱改写）")
    p_gen.add_argument("--out", default=None,
                       help="输出目录（paraphrase 默认 cases/generated，adversarial 默认 cases/adversarial）")
    p_gen.add_argument("--force", action="store_true", help="已生成过的基准也重新生成")
    p_gen.set_defaults(func=cmd_generate)

    p_loop = sub.add_parser("loop", help="人在环内六步闭环（发现 → 归因 → 隔离补丁 → 三方对照 → 裁决 → 审批）")
    loop_sub = p_loop.add_subparsers(dest="loop_command", required=True)
    default_loops_dir = str(ROOT / "reviews" / "loops")

    p_lrun = loop_sub.add_parser("run", help="执行单轮闭环并断点落盘到 reviews/loops/<defect_id>.json")
    p_lrun.add_argument("--defect", required=True, help="缺陷编号（如 LIB-001）")
    p_lrun.add_argument("--case", required=True, help="目标复现用例 ID")
    p_lrun.add_argument("--suite", default=str(DEFAULT_CASES / "library"), help="验证套件目录或文件")
    patch_group = p_lrun.add_mutually_exclusive_group()
    patch_group.add_argument("--patch-file", default=None, help="预设 unified diff 补丁文件（仅作用于隔离副本）")
    patch_group.add_argument("--propose-patch", action="store_true", help="调用 .env.judge 模型生成候选补丁")
    p_lrun.add_argument("--loops-dir", default=default_loops_dir, help="闭环记录目录（默认 reviews/loops）")
    p_lrun.add_argument("--results-dir", default=str(DEFAULT_OUT), help="三臂运行落盘目录（默认 results）")
    p_lrun.add_argument("--record-dir", default=None, help="library 录制回放目录覆盖")
    p_lrun.add_argument("--reproduce-attempts", type=int, default=1, help="发现阶段复现尝试次数（默认 1）")
    p_lrun.add_argument("--threshold", type=int, default=None, help="裁决样本量门槛（默认等于套件用例数）")
    p_lrun.add_argument("--max-rounds", type=int, default=3, help="最大闭环轮数预算（默认 3）")
    p_lrun.add_argument("--max-calls", type=int, default=30, help="单轮最大调用次数预算（默认 30）")
    p_lrun.add_argument("--offline-stub", action="store_true", help="离线回放/桩模式（不发起任何网络请求）")
    p_lrun.add_argument("--title", default=None, help="缺陷标题覆盖")
    p_lrun.add_argument("--object", default="馆藏助手", help="被测对象名称（默认 馆藏助手）")
    p_lrun.add_argument("--severity", default=None, help="严重度覆盖（high / medium / low）")
    p_lrun.add_argument("--seed", type=int, default=42)
    p_lrun.set_defaults(func=cmd_loop_run)

    p_lshow = loop_sub.add_parser("show", help="查看某条缺陷的闭环 JSON 记录")
    p_lshow.add_argument("defect_id", help="缺陷编号")
    p_lshow.add_argument("--loops-dir", default=default_loops_dir, help="闭环记录目录（默认 reviews/loops）")
    p_lshow.set_defaults(func=cmd_loop_show)

    p_lapp = loop_sub.add_parser("approve", help="第 ⑥ 步：记录人工审批结论")
    p_lapp.add_argument("defect_id", help="缺陷编号")
    p_lapp.add_argument("--by", required=True, help="审批人")
    p_lapp.add_argument("--decision", required=True, help="审批结论（如 合入 / 驳回 / 待观察）")
    p_lapp.add_argument("--note", default="", help="审批备注")
    p_lapp.add_argument("--loops-dir", default=default_loops_dir, help="闭环记录目录（默认 reviews/loops）")
    p_lapp.set_defaults(func=cmd_loop_approve)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    console = Console()
    try:
        return args.func(args, console)
    except CaseError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
