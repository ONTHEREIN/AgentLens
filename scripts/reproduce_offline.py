#!/usr/bin/env python3
"""一键离线复现脚本：零联网、零 API 额度，批量回放全部套件并核对预期结果。

特性：
- 强制设置 `AGENTLENS_RECORD=0` 与 `AGENTLENS_JUDGE_API_KEY=''`，确保绝不联网重录或调用外部裁判；
- 自动探测软帮手 `services/api`（支持同级目录与提交包 `06-源码/` 路径回退，也可用 `--onegzus-dir` 指定）；
- 将全部结果隔离写入指定目录（默认 `results/offline-<时间戳>/`），默认导出 `report.html` 并校验 `expected_failures.yaml`。

用法：
    .venv/bin/python scripts/reproduce_offline.py
    .venv/bin/python scripts/reproduce_offline.py --skip-onegzus
    .venv/bin/python scripts/reproduce_offline.py --suites onegzus,library,dsh --out /tmp/repro
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from rich.console import Console
from rich.table import Table

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from agentlens.adapters.onegzus import _has_agent_cli, _venv_python, resolve_api_dir  # noqa: E402
import pack_submission  # noqa: E402

SUITES: dict[str, tuple[str, str, bool]] = {
    "seed": ("cases", "campus_copilot", False),
    "onegzus": ("cases/onegzus", "onegzus", True),
    "generated": ("cases/generated", "onegzus", True),
    "faults": ("cases/faults", "onegzus", True),
    "calibration": ("cases/calibration", "onegzus", True),
    "library": ("cases/library", "library", True),
    "multiturn": ("cases/multiturn", "library", True),
    "dsh": ("cases/dsh", "dsh", True),
}
ONEGZUS_SUITES = {"onegzus", "generated", "faults", "calibration"}


def normalize_api_dir(path: Path) -> Path:
    """兼容传入 GZUS-PRO-agent 仓库根目录或 services/api 目录。"""
    resolved = path.resolve()
    if (resolved / "services" / "api" / "app" / "agent" / "cli.py").is_file():
        return resolved / "services" / "api"
    return resolved


def parse_suites(raw: list[str] | None, *, skip_onegzus: bool) -> list[str]:
    if not raw:
        chosen = list(SUITES)
    else:
        chosen = []
        for item in raw:
            for part in item.split(","):
                name = part.strip()
                if not name:
                    continue
                if name not in SUITES:
                    raise ValueError(f"未知套件：{name}（可选：{', '.join(SUITES)}）")
                if name not in chosen:
                    chosen.append(name)
    if skip_onegzus:
        chosen = [s for s in chosen if s not in ONEGZUS_SUITES]
    if not chosen:
        raise ValueError("筛选后没有要运行的套件")
    return chosen


def run_one_suite(
    suite: str,
    out_root: Path,
    *,
    env: dict[str, str],
    with_html: bool,
    verify: bool,
    expected_all: dict[str, dict],
    cal_thresholds: dict[str, Any],
) -> dict[str, Any]:
    rel_cases, adapter, llm_judge = SUITES[suite]
    suite_out = out_root / suite
    suite_out.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-m", "agentlens", "run", rel_cases,
        "--adapter", adapter,
        "--out", str(suite_out),
    ]
    if llm_judge:
        cmd.append("--llm-judge")
    if with_html:
        cmd.append("--html")

    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"{suite} 执行失败（退出码 {proc.returncode}）：\n{proc.stderr or proc.stdout}")

    run_dirs = [d for d in suite_out.iterdir() if d.is_dir() and (d / "summary.json").is_file()]
    if len(run_dirs) != 1:
        raise RuntimeError(f"{suite} 期望产出 1 个运行目录，实际 {len(run_dirs)}")
    run_dir = run_dirs[0]
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    metrics = summary["metrics"]

    status_note = "已执行"
    if adapter == "onegzus" and metrics["pass"] == 0 and metrics["fail"] == 0 and metrics["skip"] > 0:
        raise RuntimeError(f"{suite} 全部用例被跳过（skip={metrics['skip']}），请检查软帮手环境或录制文件")

    if verify:
        if suite == "calibration":
            pack_submission.check_calibration(run_dir, cal_thresholds)
            detected, attributed = pack_submission.calibration_rates(run_dir)
            status_note = f"校准检出 {detected:.1f}% · 归因 {attributed:.1f}%"
        elif suite in expected_all:
            pack_submission.check_expectations(suite, summary, expected_all)
            status_note = "符合预期清单"
        elif suite == "seed":
            if not (metrics["pass"] == 3 and metrics["fail"] == 2):
                raise RuntimeError(f"seed 期望 3 PASS / 2 FAIL，实际 {metrics['pass']} / {metrics['fail']}")
            status_note = "种子基线 3/2 符合"

    report_path = run_dir / "report.html"
    return {
        "suite": suite,
        "run_id": summary["run_id"],
        "run_dir": str(run_dir),
        "report": str(report_path) if report_path.is_file() else None,
        "metrics": metrics,
        "status_note": status_note,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AgentLens 一键离线复现脚本（零联网 / 零 API 消耗）")
    ap.add_argument("--suites", action="append", default=None,
                    help=f"指定套件（逗号分隔，默认全部）：{', '.join(SUITES)}")
    ap.add_argument("--skip-onegzus", action="store_true",
                    help="跳过依赖 GZUS-PRO-agent 的套件，仅跑 seed / library / multiturn / dsh")
    ap.add_argument("--onegzus-dir", type=Path, default=None,
                    help="显式指定 GZUS-PRO-agent 根目录或其 services/api 目录")
    ap.add_argument("--out", type=Path, default=None,
                    help="产物输出目录（默认 results/offline-<时间戳>）")
    ap.add_argument("--no-html", action="store_true", help="不生成各套件的 report.html")
    ap.add_argument("--no-verify", action="store_true", help="只执行并汇总，不校验 expected_failures.yaml")
    ap.add_argument("--keep-going", action="store_true", help="单个套件失败后继续执行其余套件")
    args = ap.parse_args(argv)

    console = Console()
    try:
        chosen = parse_suites(args.suites, skip_onegzus=args.skip_onegzus)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 2

    env = {
        **os.environ,
        "AGENTLENS_RECORD": "0",
        "AGENTLENS_JUDGE_API_KEY": "",
    }
    if args.onegzus_dir is not None:
        api_dir = normalize_api_dir(args.onegzus_dir)
        env["ONEGZUS_API_DIR"] = str(api_dir)
    elif env_api := os.environ.get("ONEGZUS_API_DIR"):
        api_dir = normalize_api_dir(Path(env_api))
        env["ONEGZUS_API_DIR"] = str(api_dir)
    else:
        api_dir = resolve_api_dir(ROOT, Path.cwd())
        if _has_agent_cli(api_dir):
            env["ONEGZUS_API_DIR"] = str(api_dir)

    need_onegzus = any(s in ONEGZUS_SUITES for s in chosen)
    if need_onegzus:
        if not _has_agent_cli(api_dir):
            console.print(
                f"[red]找不到软帮手智能体目录[/red]：{api_dir}\n"
                "请将 GZUS-PRO-agent 放在同级目录（或提交包 06-源码/GZUS-PRO-agent），"
                "或传 --onegzus-dir / 设置 ONEGZUS_API_DIR；若只需本地自检可加 --skip-onegzus。"
            )
            return 2
        py = _venv_python(api_dir)
        py_note = f"独立环境 {py}" if py else f"回放回退 {sys.executable}"
        console.print(f"[cyan]软帮手环境[/cyan] {api_dir}（{py_note}）")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_root = (args.out or (ROOT / "results" / f"offline-{stamp}")).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    console.print(f"[cyan]离线模式[/cyan] AGENTLENS_RECORD=0 · 无 LLM 裁判联网调用 · 输出目录：{out_root}")

    expected_all = pack_submission.load_expectations() if not args.no_verify else {}
    cal_thresholds = pack_submission.load_calibration() if not args.no_verify else {}

    records: list[dict[str, Any]] = []
    errors: list[str] = []
    for suite in chosen:
        console.print(f"[dim]→ 运行 {suite}...[/dim]")
        try:
            rec = run_one_suite(
                suite, out_root,
                env=env,
                with_html=not args.no_html,
                verify=not args.no_verify,
                expected_all=expected_all,
                cal_thresholds=cal_thresholds,
            )
            records.append(rec)
        except (RuntimeError, SystemExit) as exc:
            msg = f"{suite}: {exc}"
            errors.append(msg)
            console.print(f"[red]✘ {msg}[/red]")
            if not args.keep_going:
                break

    if records:
        table = Table(title="离线复现汇总")
        table.add_column("套件", style="bold")
        table.add_column("run_id")
        table.add_column("总数", justify="right")
        table.add_column("通过", justify="right", style="green")
        table.add_column("失败", justify="right", style="red")
        table.add_column("跳过", justify="right", style="yellow")
        table.add_column("可靠性分", justify="right")
        table.add_column("校验状态")
        for rec in records:
            m = rec["metrics"]
            score = "—" if m["score_judged"] is None else f"{m['score_judged']}"
            table.add_row(
                rec["suite"], rec["run_id"], str(m["total"]),
                str(m["pass"]), str(m["fail"]), str(m["skip"]),
                score, rec["status_note"],
            )
        console.print(table)

    summary_file = out_root / "repro-summary.json"
    summary_file.write_text(
        json.dumps({"out_root": str(out_root), "suites": records, "errors": errors}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    console.print(f"[dim]汇总文件：{summary_file}[/dim]")
    if errors:
        return 1
    console.print("[bold green]离线复现全部完成[/bold green]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
