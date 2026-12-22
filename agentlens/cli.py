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
from rich.markup import escape

from .adapters.campus_copilot import CampusCopilotAdapter
from .adapters.dsh import DshAdapter
from .adapters.library import LibraryAdapter
from .adapters.onegzus import MUTANT_RECORDINGS, RECORDINGS, OneGzusAdapter
from .adapters.otel import OtelAdapter
from .cases import Case, CaseError, load_cases
from .freeze import DIAGNOSTIC_FILENAME
from .inject import mutant_case, mutate
from .registry import AgentRegistry, RegistryError
from .render import print_gate, print_summary, print_trace
from .runner import load_run, run
from .schema import Trace
from .tool_catalog import ToolCatalogError, discover_tool_catalog, load_tool_catalog

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES = ROOT / "cases"
DEFAULT_OUT = ROOT / "results"

ADAPTERS = {
    "campus_copilot": CampusCopilotAdapter, "onegzus": OneGzusAdapter, "library": LibraryAdapter,
    "dsh": DshAdapter, "otel": OtelAdapter,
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


def _repro_command(
    args: argparse.Namespace,
    *,
    resolved_path: Path | None = None,
    resolved_profile: str | None = None,
) -> str:
    """拼出能跑出同样判定的命令：只带影响结果的参数（用例路径、被测对象、过滤、重跑、seed、LLM 裁判）。"""
    path = (resolved_path or Path(args.path or DEFAULT_CASES)).resolve()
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
        if getattr(args, "judge_cache_only", False):
            parts.append("--judge-cache-only")
        profile = resolved_profile or getattr(args, "judge_profile", None) or "campus"
        if profile and profile != "campus":
            parts += ["--judge-profile", profile]
        judges_csv = getattr(args, "judges", None)
        if judges_csv:
            parts += ["--judges", judges_csv]
    return shlex.join(parts)


def cmd_run(args: argparse.Namespace, console: Console) -> int:
    root = Path(args.root).resolve() if getattr(args, "root", None) else ROOT
    registry = AgentRegistry(root)
    try:
        spec = registry.get_agent(args.adapter)
    except RegistryError as exc:
        console.print(f"[red]读取智能体配置失败[/red] {escape(str(exc))}")
        return 2

    if spec is not None and not spec.enabled:
        console.print(f"[red]智能体已停用[/red] {spec.id}（请先执行 `agentlens agents enable {spec.id}`）")
        return 2
    if spec is None and args.adapter not in ADAPTERS:
        console.print(f"[red]未知适配器或未注册智能体[/red] {args.adapter}")
        return 2

    if args.path:
        target_path = Path(args.path)
    elif spec is not None:
        target_path = root / spec.cases_dir
    else:
        target_path = DEFAULT_CASES

    judge_profile = args.judge_profile or (spec.judge_profile if spec is not None else "campus")

    try:
        cases = load_cases(target_path)
    except CaseError as exc:
        console.print(f"[red]用例校验失败[/red] {exc}")
        return 2

    cases = _filter(cases, args.filter)
    if not cases:
        console.print("[red]过滤器筛完为空[/red]：拒绝产出 100% 通过的假报告")
        return 2

    if spec is not None:
        overrides: dict[str, object] = {}
        if args.record_dir:
            overrides["recordings_dir"] = Path(args.record_dir)
        if spec.adapter_type == "builtin" and spec.builtin_adapter == "library":
            overrides.update({
                "allow_existing": args.allow_existing,
                "force_overwrite": args.force_overwrite,
                "record_repeat": args.repeat,
                "sample": args.sample,
                "require_frozen": args.require_frozen or None,
                "diagnostic_path": Path(args.out) / DIAGNOSTIC_FILENAME,
            })
        try:
            adapter = registry.build_adapter(spec.id, **overrides)
        except RegistryError as exc:
            console.print(f"[red]适配器构造失败[/red] {escape(str(exc))}")
            return 2
    else:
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
        elif args.adapter == "otel" and args.record_dir:
            adapter_kwargs = {"recordings_dir": Path(args.record_dir)}
        adapter = adapter_cls(**adapter_kwargs)

    judges_list = [j.strip() for j in (args.judges or "").split(",") if j.strip()] or None
    result = run(
        cases, adapter, out_dir=Path(args.out), repeat=args.repeat, seed=args.seed,
        llm_judge=args.llm_judge, judge_profile=judge_profile, judges=judges_list,
        judge_cache_only=args.judge_cache_only,
        name=args.name,
    )

    if args.trace:
        for case, trace in result.pairs:
            print_trace(console, case, trace)

    print_summary(
        console,
        result.pairs,
        result.run_id,
        repro=_repro_command(args, resolved_path=target_path, resolved_profile=judge_profile),
    )
    degraded = sum(1 for _, t in result.pairs if t.verdict.judge_degraded)
    if degraded:
        reason = "只查缓存模式，未命中 judgements/ 缓存" if args.judge_cache_only else "无缓存且未配置 .env.judge"
        console.print(f"[yellow]LLM 裁判降级 {degraded} 条[/yellow]：{reason}，这些条目只有规则轨结论")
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

    suite_path = Path(args.path)
    try:
        cases = load_cases(suite_path)
    except CaseError as exc:
        console.print(f"[red]用例校验失败[/red] {exc}")
        return 2

    try:
        catalog = (
            load_tool_catalog(args.tools)
            if args.tools
            else discover_tool_catalog(suite_path)
        )
    except (ToolCatalogError, FileNotFoundError) as exc:
        console.print(f"[red]工具目录加载失败[/red] {exc}")
        return 2

    if args.recordings:
        rec_dir = Path(args.recordings)
    else:
        suite_rec = ROOT / "recordings" / (suite_path.name if suite_path.is_dir() else suite_path.parent.name)
        rec_dir = suite_rec if suite_rec.is_dir() else RECORDINGS

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    MUTANT_RECORDINGS.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    skipped = []
    for case in cases:
        rec_file = rec_dir / f"{case.id}.json"
        if not rec_file.exists():
            skipped.append(case.id)
            continue
        for mutant in mutate(case, json.loads(rec_file.read_text(encoding="utf-8")), catalog=catalog):
            doc = mutant_case(case, mutant)
            (out_dir / f"{doc['id']}.yaml").write_text(
                yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8",
            )
            (MUTANT_RECORDINGS / f"{doc['id']}.json").write_text(
                json.dumps(mutant.recording, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
            counts[f"{mutant.layer} {mutant.op}"] = counts.get(f"{mutant.layer} {mutant.op}", 0) + 1

    if counts:
        load_cases(out_dir)  # 生成物必须能被正常加载，否则当场报错
    console.print(f"[green]生成[/green] {sum(counts.values())} 条注入用例 → {out_dir}")
    for key, n in sorted(counts.items()):
        console.print(f"  {key:<22} {n}")
    if skipped:
        console.print(f"[yellow]无录制、跳过[/yellow] {len(skipped)} 条：{', '.join(skipped)}")
    return 0


def cmd_import_otel(args: argparse.Namespace, console: Console) -> int:
    from .ingest.otel import import_otel_file

    try:
        written = import_otel_file(
            Path(args.path),
            out_dir=Path(args.out),
            case_id=args.case,
            suite=args.suite,
            plan_tool=args.plan_tool,
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        console.print(f"[red]OTel 导入失败[/red] {exc}")
        return 2
    console.print(f"[green]已导入[/green] {len(written)} 条 OTel 录制 → {args.out}")
    for path in written:
        console.print(f"  {path}")
    return 0


def cmd_otel_serve(args: argparse.Namespace, console: Console) -> int:
    from .ingest.otel import serve_otel

    console.print(
        f"[cyan]OTLP Receiver 启动[/cyan] http://{args.host}:{args.port}/v1/traces → {args.out}"
    )
    try:
        serve_otel(
            Path(args.out),
            host=args.host,
            port=args.port,
            suite=args.suite,
            plan_tool=args.plan_tool,
        )
    except KeyboardInterrupt:
        console.print("[dim]OTLP Receiver 已停止[/dim]")
    return 0


def cmd_reindex(args: argparse.Namespace, console: Console) -> int:
    from .index import IndexStore, check_parity

    results_dir = Path(args.results_dir)
    labels_file = Path(args.labels)
    db_path = Path(args.db) if args.db else None
    store = IndexStore(results_dir, labels_file, db_path=db_path)
    try:
        report = store.rebuild() if args.rebuild else store.sync()
        console.print(
            f"[green]索引已同步[/green] db={store.db_path} · "
            f"runs +{report.runs_added}/~{report.runs_updated}/-{report.runs_deleted} · "
            f"traces {report.traces_indexed} · labels {report.labels_indexed}"
        )
        if args.check:
            parity = check_parity(results_dir, labels_file, index=store)
            if parity["ok"]:
                console.print(
                    f"[green]一致性校验通过[/green] runs={parity['checked_runs']} · "
                    f"labels={parity['checked_labels']} · 0 误差"
                )
                return 0
            console.print(f"[red]一致性校验失败[/red] 发现 {len(parity['mismatches'])} 处差异：")
            for item in parity["mismatches"][:20]:
                console.print(f"  - {item}")
            return 1
        return 0
    finally:
        store.close()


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


def cmd_mcp(args: argparse.Namespace, console: Console) -> int:
    from .mcp_server import AgentLensMCPServer

    server = AgentLensMCPServer(
        root=Path(args.root),
        index_db=Path(args.index_db) if args.index_db else None,
    )
    return server.serve_stdio()


def _parse_csv(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items


def cmd_agents_list(args: argparse.Namespace, console: Console) -> int:
    registry = AgentRegistry(Path(args.root))
    specs, errors = registry.scan(include_disabled=args.all)
    if args.json:
        print(json.dumps([registry.serialize_agent(s) for s in specs], ensure_ascii=False, indent=2))
    elif not specs:
        console.print("[dim]暂无已注册的被测智能体[/dim]")
    else:
        for s in specs:
            status = "[green]enabled[/green]" if s.enabled else "[yellow]disabled[/yellow]"
            prot = " · protected" if s.protected else ""
            console.print(
                f"  [bold]{s.id}[/bold]  {s.name}  ({s.adapter_type}{prot})  {status}  "
                f"cases={s.cases_dir}  profile={s.judge_profile}"
            )
    for err in errors:
        line = f"agents/{err['file']} 解析失败，已跳过：{err['message']}"
        if args.json:
            print(line, file=sys.stderr)
        else:
            console.print(f"[yellow]{escape(line)}[/yellow]")
    return 0


def cmd_agents_show(args: argparse.Namespace, console: Console) -> int:
    registry = AgentRegistry(Path(args.root))
    try:
        spec = registry.get_agent(args.id)
    except RegistryError as exc:
        console.print(f"[red]读取智能体配置失败[/red] {escape(str(exc))}")
        return 2
    if spec is None:
        console.print(f"[red]未找到智能体[/red] {args.id}")
        return 2
    print(json.dumps(registry.serialize_agent(spec), ensure_ascii=False, indent=2))
    return 0


def cmd_agents_add(args: argparse.Namespace, console: Console) -> int:
    registry = AgentRegistry(Path(args.root))
    spec_doc: dict[str, object] = {
        "id": args.id,
        "name": args.name,
        "adapter_type": args.type,
        "cases_dir": args.cases or f"cases/{args.id}",
        "judge_profile": args.profile or "general",
    }
    if args.short:
        spec_doc["short"] = args.short
    if args.description:
        spec_doc["description"] = args.description
    if args.recordings:
        spec_doc["recordings_dir"] = args.recordings
    elif args.type in ("otel", "http"):
        spec_doc["recordings_dir"] = f"recordings/{args.id}"
    if args.tools_yaml:
        spec_doc["tools_yaml"] = args.tools_yaml
    caps = _parse_csv(args.capabilities)
    if caps is not None:
        spec_doc["capabilities"] = caps

    if args.type == "builtin":
        spec_doc["builtin_adapter"] = args.builtin_adapter or args.id
    elif args.type == "otel":
        spec_doc["otel"] = {
            "suite": args.suite or args.id,
            "plan_tool": args.plan_tool,
        }
    elif args.type == "http":
        http_cfg: dict[str, object] = {
            "base_url": args.base_url or "",
            "model": args.model or "",
            "system_prompt": args.system_prompt or "",
        }
        if args.api_key_env:
            http_cfg["secret_ref"] = f"env:{args.api_key_env}"
        spec_doc["http"] = http_cfg

    try:
        created = registry.create_agent(spec_doc, api_key=args.api_key, init_scaffold=args.init)
    except RegistryError as exc:
        console.print(f"[red]新增智能体失败[/red] {escape(str(exc))}")
        return 2

    console.print(
        f"[green]已注册[/green] {created.id}（{created.name} · {created.adapter_type} · cases={created.cases_dir}）"
    )
    return 0


def cmd_agents_update(args: argparse.Namespace, console: Console) -> int:
    registry = AgentRegistry(Path(args.root))
    patch: dict[str, object] = {}
    if args.name is not None:
        patch["name"] = args.name
    if args.short is not None:
        patch["short"] = args.short
    if args.description is not None:
        patch["description"] = args.description
    if args.cases is not None:
        patch["cases_dir"] = args.cases
    if args.recordings is not None:
        patch["recordings_dir"] = args.recordings
    if args.profile is not None:
        patch["judge_profile"] = args.profile
    caps = _parse_csv(args.capabilities)
    if caps is not None:
        patch["capabilities"] = caps
    if args.enable:
        patch["enabled"] = True
    elif args.disable:
        patch["enabled"] = False

    http_patch: dict[str, object] = {}
    if args.base_url is not None:
        http_patch["base_url"] = args.base_url
    if args.model is not None:
        http_patch["model"] = args.model
    if args.api_key_env is not None:
        http_patch["secret_ref"] = f"env:{args.api_key_env}"
    if http_patch:
        patch["http"] = http_patch

    try:
        updated = registry.update_agent(args.id, patch, api_key=args.api_key)
    except RegistryError as exc:
        console.print(f"[red]更新智能体失败[/red] {escape(str(exc))}")
        return 2

    console.print(f"[green]已更新[/green] {updated.id}（{updated.name} · enabled={updated.enabled}）")
    return 0


def cmd_agents_enable(args: argparse.Namespace, console: Console) -> int:
    registry = AgentRegistry(Path(args.root))
    try:
        updated = registry.set_enabled(args.id, True)
    except RegistryError as exc:
        console.print(f"[red]启用失败[/red] {escape(str(exc))}")
        return 2
    console.print(f"[green]已启用[/green] {updated.id}")
    return 0


def cmd_agents_disable(args: argparse.Namespace, console: Console) -> int:
    registry = AgentRegistry(Path(args.root))
    try:
        updated = registry.set_enabled(args.id, False)
    except RegistryError as exc:
        console.print(f"[red]停用失败[/red] {escape(str(exc))}")
        return 2
    console.print(f"[yellow]已停用[/yellow] {updated.id}")
    return 0


def cmd_agents_remove(args: argparse.Namespace, console: Console) -> int:
    registry = AgentRegistry(Path(args.root))
    confirm_id = args.id if args.yes else None
    try:
        res = registry.delete_agent(
            args.id,
            confirm_id=confirm_id,
            delete_cases=args.delete_cases,
            delete_recordings=args.delete_recordings,
            delete_results=args.delete_results,
        )
    except RegistryError as exc:
        console.print(f"[red]删除智能体失败[/red] {escape(str(exc))}")
        return 2

    cleaned = f" · 已清理 {len(res['deleted_paths'])} 处磁盘路径" if res["deleted_paths"] else ""
    console.print(f"[green]已删除[/green] {args.id}{cleaned}")
    return 0


def cmd_agents_test(args: argparse.Namespace, console: Console) -> int:
    registry = AgentRegistry(Path(args.root))
    try:
        res = registry.test_agent(args.id)
    except RegistryError as exc:
        console.print(f"[red]测试失败[/red] {escape(str(exc))}")
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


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
    p_run.add_argument("path", nargs="?", default=None, help="用例文件或目录（省略时优先使用注册表智能体的 cases_dir）")
    p_run.add_argument("--adapter", default="campus_copilot", help="内置适配器名或注册表中已启用的 agent_id")
    p_run.add_argument("--root", default=str(ROOT), help="AgentLens 工作区根目录（用于定位注册表与默认路径）")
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
    p_run.add_argument(
        "--judge-profile", default=None,
        help="LLM 裁判 Domain Profile 名称或 YAML 路径（省略时优先使用注册表配置，回退 campus）",
    )
    p_run.add_argument(
        "--judges", default=None,
        help="启用的裁判插件名（逗号分隔，默认 llm_faithfulness）",
    )
    p_run.add_argument(
        "--judge-cache-only", action="store_true",
        help="LLM 裁判只命中 judgements/ 缓存，未命中不联网、只标记降级（配合 --llm-judge，离线 / CI 用）",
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
    p_inj.add_argument("--tools", default=None, help="工具目录 tools.yaml 路径（默认自动发现套件目录下 tools.yaml）")
    p_inj.add_argument("--recordings", default=None, help="录制目录覆盖（默认按套件名自动定位 recordings/<suite>/）")
    p_inj.add_argument("--out", default=str(DEFAULT_CASES / "calibration"))
    p_inj.set_defaults(func=cmd_inject)

    p_iotel = sub.add_parser("import-otel", help="将标准 OTLP/OpenInference JSON 导入为 AgentLens 离线录制")
    p_iotel.add_argument("path", help="OTLP JSON 文件或目录路径")
    p_iotel.add_argument("--case", default=None, help="目标 case_id（单文件导入时指定）")
    p_iotel.add_argument("--suite", default=None, help="可选套件子目录名")
    p_iotel.add_argument("--out", default=str(ROOT / "recordings" / "otel"), help="输出录制目录")
    p_iotel.add_argument("--plan-tool", default=None, help="显式规划工具名（可选）")
    p_iotel.set_defaults(func=cmd_import_otel)

    p_oserve = sub.add_parser("otel-serve", help="启动本地轻量 OTLP/HTTP 接收器（POST /v1/traces）")
    p_oserve.add_argument("--host", default="127.0.0.1")
    p_oserve.add_argument("--port", type=int, default=4318)
    p_oserve.add_argument("--out", default=str(ROOT / "recordings" / "otel"), help="录制落盘目录")
    p_oserve.add_argument("--suite", default=None, help="可选套件子目录名")
    p_oserve.add_argument("--plan-tool", default=None, help="显式规划工具名（可选）")
    p_oserve.set_defaults(func=cmd_otel_serve)

    p_reidx = sub.add_parser("reindex", help="同步/重建本地只读 SQLite 索引（.local/index.db）并可选一致性校验")
    p_reidx.add_argument("--results-dir", default=str(DEFAULT_OUT))
    p_reidx.add_argument("--labels", default=str(ROOT / "reviews" / "labels.jsonl"))
    p_reidx.add_argument("--db", default=None, help="索引数据库路径覆盖（默认 .local/index.db）")
    p_reidx.add_argument("--rebuild", action="store_true", help="强制删库全量重建")
    p_reidx.add_argument("--check", action="store_true", help="校验索引统计与原文件现算 0 误差（不一致返回退出码 1）")
    p_reidx.set_defaults(func=cmd_reindex)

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

    p_mcp = sub.add_parser("mcp", help="启动标准 MCP stdio JSON-RPC 2.0 Server（供 IDE/Agent 客户端调用）")
    p_mcp.add_argument("--root", default=str(ROOT), help="AgentLens 工作区根目录（默认仓库根目录）")
    p_mcp.add_argument("--index-db", default=None, help="SQLite 索引文件路径覆盖（默认 <root>/.local/index.db）")
    p_mcp.set_defaults(func=cmd_mcp)

    p_agents = sub.add_parser("agents", help="被测智能体注册表管理（新增 / 查看 / 修改 / 启停 / 删除 / 连通性测试）")
    agents_sub = p_agents.add_subparsers(dest="agents_command", required=True)

    p_alist = agents_sub.add_parser("list", help="列出已注册的被测智能体")
    p_alist.add_argument("--all", action="store_true", help="包含已停用的智能体")
    p_alist.add_argument("--json", action="store_true", help="以 JSON 格式输出（不含明文密钥）")
    p_alist.add_argument("--root", default=str(ROOT), help="工作区根目录（默认仓库根目录）")
    p_alist.set_defaults(func=cmd_agents_list)

    p_ashow = agents_sub.add_parser("show", help="查看指定智能体的注册配置（脱敏）")
    p_ashow.add_argument("id", help="智能体 ID")
    p_ashow.add_argument("--root", default=str(ROOT), help="工作区根目录")
    p_ashow.set_defaults(func=cmd_agents_show)

    p_aadd = agents_sub.add_parser("add", help="注册新的被测智能体")
    p_aadd.add_argument("id", help="智能体 ID（2~32 位小写字母、数字、-、_）")
    p_aadd.add_argument("--name", required=True, help="展示名称")
    p_aadd.add_argument("--type", required=True, choices=["otel", "http", "builtin"], help="接入类型")
    p_aadd.add_argument("--short", default=None, help="短名称（可选）")
    p_aadd.add_argument("--description", default=None, help="描述（可选）")
    p_aadd.add_argument("--cases", default=None, help="用例目录（默认 cases/<id>）")
    p_aadd.add_argument("--recordings", default=None, help="录制目录（otel/http 默认 recordings/<id>）")
    p_aadd.add_argument("--tools-yaml", default=None, help="工具目录 tools.yaml 路径（可选）")
    p_aadd.add_argument("--builtin-adapter", default=None, help="type=builtin 时的内置适配器名")
    p_aadd.add_argument("--base-url", default=None, help="type=http 时的 OpenAI 兼容 API Base URL")
    p_aadd.add_argument("--model", default=None, help="type=http 时的模型名")
    p_aadd.add_argument("--api-key-env", default=None, help="type=http 时的 API Key 环境变量名（写入 secret_ref=env:<VAR>）")
    p_aadd.add_argument("--api-key", default=None, help="type=http 时的本地 API Key（隔离写入 .local/agent_secrets.json）")
    p_aadd.add_argument("--system-prompt", default=None, help="type=http 时的系统提示词")
    p_aadd.add_argument("--suite", default=None, help="type=otel 时的套件子目录名")
    p_aadd.add_argument("--plan-tool", default=None, help="type=otel 时的显式规划工具名")
    p_aadd.add_argument("--profile", default=None, help="LLM 裁判 Domain Profile（默认 general）")
    p_aadd.add_argument("--capabilities", default=None, help="逗号分隔的观测能力列表（如 generate,tool_call）")
    p_aadd.add_argument("--init", action="store_true", help="自动在 cases_dir 生成 smoke_001.yaml 与 tools.yaml")
    p_aadd.add_argument("--root", default=str(ROOT), help="工作区根目录")
    p_aadd.set_defaults(func=cmd_agents_add)

    p_aupd = agents_sub.add_parser("update", help="更新已注册智能体配置")
    p_aupd.add_argument("id", help="智能体 ID")
    p_aupd.add_argument("--name", default=None, help="更新展示名称")
    p_aupd.add_argument("--short", default=None, help="更新短名称")
    p_aupd.add_argument("--description", default=None, help="更新描述")
    p_aupd.add_argument("--cases", default=None, help="更新用例目录")
    p_aupd.add_argument("--recordings", default=None, help="更新录制目录")
    p_aupd.add_argument("--profile", default=None, help="更新 LLM 裁判 Profile")
    p_aupd.add_argument("--capabilities", default=None, help="更新逗号分隔能力列表")
    p_aupd.add_argument("--base-url", default=None, help="更新 HTTP base_url")
    p_aupd.add_argument("--model", default=None, help="更新 HTTP model")
    p_aupd.add_argument("--api-key-env", default=None, help="更新 HTTP secret_ref=env:<VAR>")
    p_aupd.add_argument("--api-key", default=None, help="更新本地 API Key（写入 .local/agent_secrets.json）")
    en_group = p_aupd.add_mutually_exclusive_group()
    en_group.add_argument("--enable", action="store_true", help="启用该智能体")
    en_group.add_argument("--disable", action="store_true", help="停用该智能体")
    p_aupd.add_argument("--root", default=str(ROOT), help="工作区根目录")
    p_aupd.set_defaults(func=cmd_agents_update)

    p_aen = agents_sub.add_parser("enable", help="启用指定智能体")
    p_aen.add_argument("id", help="智能体 ID")
    p_aen.add_argument("--root", default=str(ROOT), help="工作区根目录")
    p_aen.set_defaults(func=cmd_agents_enable)

    p_adis = agents_sub.add_parser("disable", help="停用指定智能体")
    p_adis.add_argument("id", help="智能体 ID")
    p_adis.add_argument("--root", default=str(ROOT), help="工作区根目录")
    p_adis.set_defaults(func=cmd_agents_disable)

    p_arm = agents_sub.add_parser("remove", help="删除已注册智能体（默认仅删配置，磁盘清理需 --yes 确认）")
    p_arm.add_argument("id", help="智能体 ID")
    p_arm.add_argument("--delete-cases", action="store_true", help="同时删除用例目录")
    p_arm.add_argument("--delete-recordings", action="store_true", help="同时删除录制目录")
    p_arm.add_argument("--delete-results", action="store_true", help="同时删除该智能体的历史运行结果")
    p_arm.add_argument("--yes", action="store_true", help="确认执行磁盘清理操作")
    p_arm.add_argument("--root", default=str(ROOT), help="工作区根目录")
    p_arm.set_defaults(func=cmd_agents_remove)

    p_atest = agents_sub.add_parser("test", help="测试智能体连通性 / 用例与录制目录有效性")
    p_atest.add_argument("id", help="智能体 ID")
    p_atest.add_argument("--root", default=str(ROOT), help="工作区根目录")
    p_atest.set_defaults(func=cmd_agents_test)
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
