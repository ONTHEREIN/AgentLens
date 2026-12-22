"""组装比赛提交包：dist/AgentLens-提交包/ + 同名 .zip。

全程离线：各用例集按录制回放、LLM 裁判只读缓存，结果现跑现装，不复用 results/ 里的旧运行。
被测智能体只打包回放所需的最小子集（agent 核心 + 演示数据 + 数据模型），不含真实教务系统的接入代码。

    .venv/bin/python scripts/pack_submission.py [--gzus-dir ../GZUS-PRO-agent]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentlens.audit import _run_dirs, run_detail  # noqa: E402
from agentlens.cases import load_cases  # noqa: E402
from agentlens.freeze import DIAGNOSTIC_FILENAME, FROZEN_FILENAME, FrozenError, verify_frozen  # noqa: E402
from scripts import red_proof  # noqa: E402

DIST = ROOT / "dist"
NAME = "AI智能体测试挑战赛-AgentLens"
# 红证证据与名单：名单是权威，证据按 <kind>/<case_id>__turnN/ 组织
EVIDENCE_DIR = ROOT / "notes" / "evidence"
RED_PROOF_LIST = ROOT / "scripts" / "red-proof-expected.json"

# 用例集顺序即打包顺序；预期失败改由 scripts/expected_failures.yaml 按 case id 校验，
# 不再对总通过数 / 失败数计数。校准集看检出率 / 归因准确率，单独校验。
# 后续若将 multiturn 等新套件合入 scripts/expected_failures.yaml，只需在下方 ADAPTER_OF
# 登记其适配器（multiturn 已预留为 library），resolve_suites() 会按 cases/<suite>/ 自动纳入；
# 如需指定打包顺序，也可直接追加到 SUITES。
SUITES = ("onegzus", "generated", "faults", "calibration", "library", "multiturn", "dsh")
ADAPTER_OF = {
    "library": "library",
    "multiturn": "library",  # 预留：multiturn 套件合入 expected_failures.yaml 后直接复用 library 适配器
    "dsh": "dsh",
}
EXPECTED_FILE = ROOT / "scripts" / "expected_failures.yaml"
# D-012 修复前后（onegzus 69 条：v1 20261112-0958-1278 → v2 20261112-1034-ee55）
# 由 `agentlens compare --html --cases cases/onegzus` 导出的自包含静态门禁对比报告
D012_COMPARE_REPORT = ROOT / "docs" / "提交包" / "d012-fix-compare-report.html"
D012_COMPARE_REPORT_NAME = "d012-fix-compare-report.html"

GZUS_FILES = [
    "services/api/pyproject.toml",
    "services/api/app/__init__.py",
    "services/api/app/agent/",
    "services/api/app/academic_period.py",
    "services/api/app/demo_data.py",
    "services/api/app/notice_utils.py",
    "services/api/app/schemas.py",
    "services/api/app/schedule_adjustment_models.py",
    "services/api/app/schedule_adjustment_batch_models.py",
    "services/api/tests/test_agent_core.py",
]

CASE_DOCS = ["用例扩充-2026-11-08.md", "用例生成与缺陷-2026-11-07.md", "故障注入校准-2026-11-07.md"]

PDF_CSS = """
@page { size: A4; margin: 18mm 16mm; }
body { font: 10.5pt/1.65 "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; color: #1d2421; }
h1 { font-size: 20pt; color: #1c6145; margin: 0 0 8pt; }
h2 { font-size: 14.5pt; color: #1c6145; border-bottom: 1.5px solid #cfe0d6; padding-bottom: 3pt; margin-top: 20pt; break-after: avoid; }
h3 { font-size: 12pt; margin-top: 14pt; break-after: avoid; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0; font-size: 9.5pt; break-inside: avoid; }
th, td { border: 1px solid #d5ddd8; padding: 3pt 6pt; text-align: left; vertical-align: top; }
th { background: #eef4f0; }
code { font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 8.8pt; background: #f2f4f3; padding: 0 2pt; border-radius: 2pt; }
pre { background: #f5f7f6; border: 1px solid #e1e6e3; padding: 6pt 8pt; border-radius: 4pt; white-space: pre-wrap; break-inside: avoid; }
pre code { background: none; padding: 0; }
blockquote { margin: 6pt 0; padding: 2pt 10pt; border-left: 3px solid #9cc5ae; color: #47534d; }
img { max-width: 100%; border: 1px solid #e1e6e3; border-radius: 4pt; break-inside: avoid; }
hr { border: none; border-top: 1px solid #e1e6e3; }
"""


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True, **kw)


def resolve_suites(expected_all: dict[str, dict], *, cases_root: Path | None = None) -> tuple[str, ...]:
    """解析本次打包的套件列表：以 SUITES 顺序为准，并自动纳管在 expected_failures.yaml 中新登记的套件。

    例如后续将 `multiturn` 合入 `scripts/expected_failures.yaml` 且 `cases/multiturn/` 存在时，
    无需改写打包逻辑即可自动纳入回放、用例拷贝与报告归档（适配器取自 ADAPTER_OF）。
    """
    base = cases_root or (ROOT / "cases")
    ordered = list(SUITES)
    seen = set(ordered)
    for suite in expected_all:
        if suite not in seen and (base / suite).is_dir():
            ordered.append(suite)
            seen.add(suite)
    return tuple(ordered)


def load_expectations() -> dict[str, dict]:
    """读取 scripts/expected_failures.yaml：一个文件同时放清单与变更记录。"""
    if not EXPECTED_FILE.is_file():
        sys.exit(f"缺少 {EXPECTED_FILE}：预期失败清单必须随提交包一起提交")
    try:
        doc = yaml.safe_load(EXPECTED_FILE.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        sys.exit(f"{EXPECTED_FILE} 不是合法 YAML：{exc}")
    suites = doc.get("suites") or {}
    if not isinstance(suites, dict):
        sys.exit(f"{EXPECTED_FILE}: suites 必须是映射")
    return suites


def load_calibration() -> dict:
    """校准集的期望：不是通过条数，而是裁判自己的检出率 / 归因准确率下限。"""
    if not EXPECTED_FILE.is_file():
        sys.exit(f"缺少 {EXPECTED_FILE}：预期失败清单必须随提交包一起提交")
    doc = yaml.safe_load(EXPECTED_FILE.read_text(encoding="utf-8")) or {}
    cal = doc.get("calibration") or {}
    for key in ("detected_rate", "attributed_rate"):
        if key not in cal:
            sys.exit(f"{EXPECTED_FILE}: 缺少 calibration.{key}；校准集不按条数硬编码，按这两条阈值校验")
    return cal


def calibration_rates(run_dir: Path) -> tuple[float, float]:
    """按这次运行现算：检出（裁判有没有报失败）与归因（层是否等于注入层）。"""
    cases = {c.id: c for c in load_cases(ROOT / "cases" / "calibration")}
    cal = run_detail(run_dir, cases)["calibration"]
    return float(cal["detected"]["rate"]), float(cal["attributed"]["rate"])


def check_calibration(run_dir: Path, cal: dict) -> None:
    detected, attributed = calibration_rates(run_dir)
    problems = []
    if detected < float(cal["detected_rate"]):
        problems.append(f"检出率 {detected:.1f}% < {cal['detected_rate']}%")
    if attributed < float(cal["attributed_rate"]):
        problems.append(f"归因准确率 {attributed:.1f}% < {cal['attributed_rate']}%")
    if problems:
        sys.exit(
            "calibration: " + "；".join(problems)
            + "（阈值在 scripts/expected_failures.yaml 的 calibration，改阈值要留 changelog）"
        )
    print(f"  calibration  检出 {detected:.1f}% · 归因 {attributed:.1f}%")


def check_expectations(suite: str, summary: dict, expected_all: dict[str, dict]) -> None:
    """实际失败集合必须是清单的子集；层也一起校验。

    多轮按 case id 聚合：只按 failed_checks 判失败，warnings（severity=warn）不算失败，
    全 skip 的轮次也不进失败集；同一用例多个失败轮层的取并集。

    清单外失败 → 拦截并报 case id 与 layer；清单内但本次未失败（已修复或用例移除）
    → 只告警，不拦截，修好一个缺陷不该让打包失败。
    """
    body = expected_all.get(suite)
    if body is None:
        sys.exit(f"{suite}: expected_failures.yaml 未登记该套件，拒绝打包")
    expected: dict[str, set[str]] = {}
    for item in body.get("failures") or []:
        layers = item.get("layers") or ([item["layer"]] if item.get("layer") else [])
        expected[item["case"]] = set(layers)

    actual: dict[str, set[str]] = {}
    for row in summary["cases"]:
        if not row.get("failed_checks"):
            continue
        actual.setdefault(row["case_id"], set()).add(row.get("layer") or "?")

    problems = []
    for case, layers in sorted(actual.items()):
        want = expected.get(case)
        if want is None:
            problems.append(f"{case}（{sorted(layers)}）：清单外失败")
        elif not layers <= want:
            problems.append(f"{case}（{sorted(layers)}）：归因层变化，清单登记 {sorted(want)}")
    if problems:
        sys.exit(
            f"{suite}: 实际失败与预期清单不一致：\n  " + "\n  ".join(problems)
            + "\n若确属预期变化，请在同一提交更新 scripts/expected_failures.yaml 的清单，"
              "并在 changelog 写日期、改了哪条、依据哪次验证或 run id。"
        )

    fixed = sorted(case for case in expected if case not in actual)
    if fixed:
        print(
            f"  ! {suite}: 清单内但本次未失败（已修复或用例移除）：{', '.join(fixed)}；"
            "如属修复，请在提交里更新清单与 changelog"
        )


def _scan_results(results_dir: Path) -> tuple[set[Path], list[str]]:
    """运行目录 = 目录且含 summary.json；其余条目点名，供报错直接说清是什么。

    目录扫描复用 audit._run_dirs()（只按 is_dir 过滤），这里再按 summary.json 收紧：
    打包只关心本次是否新建出真正的运行目录，判据可以比审计台更严。
    """
    runs = {d for d in _run_dirs(results_dir) if (d / "summary.json").is_file()}
    stray: list[str] = []
    if results_dir.is_dir():
        for entry in sorted(results_dir.iterdir()):
            if entry in runs:
                continue
            stray.append(f"{entry.name}（目录，缺 summary.json）" if entry.is_dir() else f"{entry.name}（文件）")
    return runs, stray


def _new_runs(results_dir: Path, before: set[Path]) -> tuple[list[Path], list[str]]:
    runs, stray = _scan_results(results_dir)
    return sorted(runs - before), stray


def run_suite(suite: str, expected_all: dict[str, dict]) -> Path:
    """回放跑一个用例集，返回新建的 results/<run_id>/。"""
    results_dir = ROOT / "results"
    before, _ = _scan_results(results_dir)
    env = {**os.environ, "AGENTLENS_RECORD": "0"}
    proc = sh([sys.executable, "-m", "agentlens", "run", f"cases/{suite}/", "--adapter", ADAPTER_OF.get(suite, "onegzus"),
               "--llm-judge", "--html"], cwd=ROOT, env=env, capture_output=True)
    new, stray = _new_runs(results_dir, before)
    if len(new) != 1:
        detail = "、".join(stray) or "无"
        sys.exit(
            f"{suite}: 期望新建 1 个运行目录，实际 {len(new)}\n"
            f"results/ 下发现非运行目录：{detail}\n"
            "这些不是运行产物（freeze-check.failed.json 这类是诊断文件），请移出 results/ 后重试；"
            "本错误与打包逻辑无关。若新建目录都是含 summary.json 的运行，则是有别的运行并发写入。\n"
            + proc.stdout[-2000:]
        )
    run_dir = new[0]
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    if suite == "calibration":
        check_calibration(run_dir, load_calibration())
    else:
        check_expectations(suite, summary, expected_all)
    print(f"  {suite:<12} {run_dir.name}")
    return run_dir


def _softbreak(self, tokens, idx, options, env) -> str:
    """中文段落的源码折行不该变成空格；两侧都是西文字符时才保留。"""
    prev = tokens[idx - 1].content[-1:] if idx > 0 else ""
    nxt = tokens[idx + 1].content[:1] if idx + 1 < len(tokens) else ""
    return " " if prev.isascii() and nxt.isascii() and prev.strip() and nxt.strip() else ""


def md_to_pdf(md_file: Path, pdf: Path) -> None:
    md = MarkdownIt("commonmark").enable("table")
    md.add_render_rule("softbreak", _softbreak)
    html_body = md.render(md_file.read_text(encoding="utf-8"))
    html = (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<base href="{md_file.parent.as_uri()}/"><style>{PDF_CSS}</style></head><body>{html_body}</body></html>')
    tmp = DIST / "_intro.html"
    tmp.write_text(html, encoding="utf-8")
    chrome = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    sh([chrome, "--headless", "--disable-gpu", "--no-pdf-header-footer", "--allow-file-access-from-files",
        f"--print-to-pdf={pdf}", tmp.as_uri()], capture_output=True)
    tmp.unlink()
    if not pdf.exists() or pdf.stat().st_size < 50_000:
        sys.exit(f"PDF 生成失败：{pdf}")


def git_archive(repo: Path, ref: str, dest: Path, paths: list[str] | None = None) -> None:
    dest.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(repo), "archive", ref, *(paths or [])],
                             check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)


_PUBLIC_SENSITIVE_PATTERNS = (
    re.compile(r'"account":\s*"real"'),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?:API_KEY|SECRET_KEY|ACCESS_TOKEN)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{12,}", re.I),
)


def _has_sensitive_content(path: Path) -> bool:
    text = path.read_text(encoding="utf-8", errors="ignore")
    return any(pat.search(text) for pat in _PUBLIC_SENSITIVE_PATTERNS)


def check_public(pkg: Path) -> None:
    """公开材料红线：不能带 .env、本地裁判缓存、真实账号的线上对话或敏感凭据。"""
    bad = [p for p in pkg.rglob("*") if p.name.startswith(".env") or "judgements/local" in p.as_posix()]
    for traces in pkg.rglob("traces.jsonl"):
        if _has_sensitive_content(traces):
            bad.append(traces)
    for html in pkg.rglob("*.html"):
        if _has_sensitive_content(html):
            bad.append(html)
    if bad:
        sys.exit("提交包里有不该公开的文件：\n" + "\n".join(map(str, bad)))


def copy_compare_report(pkg: Path, *, src: Path | None = None) -> Path:
    """将固化的 D-012 修复前后门禁对比报告拷入 05-报告/。"""
    report_src = src or D012_COMPARE_REPORT
    if not report_src.is_file():
        sys.exit(f"缺少 D-012 门禁对比报告：{report_src}")
    if _has_sensitive_content(report_src):
        sys.exit(f"D-012 门禁对比报告未通过公开材料红线检查：{report_src}")
    report_dir = pkg / "05-报告"
    report_dir.mkdir(exist_ok=True)
    dst = report_dir / D012_COMPARE_REPORT_NAME
    shutil.copy(report_src, dst)
    return dst


def check_frozen(
    *,
    recordings_dir: Path | None = None,
    cases_dir: Path | None = None,
    require_frozen: bool = False,
    diagnostic_path: Path | None = None,
) -> dict | None:
    """与冻结回放共用同一 verify_frozen() 函数校验 .frozen 指纹。"""
    rec_dir = recordings_dir or (ROOT / "recordings" / "library")
    if not require_frozen and not (rec_dir / FROZEN_FILENAME).is_file():
        print(f"  ! library: {rec_dir / FROZEN_FILENAME} 不存在（尚未冻结，跳过指纹校验）")
        return None
    try:
        res = verify_frozen(
            rec_dir,
            cases_dir=cases_dir,
            repo_root=ROOT,
            require_frozen=True,
            diagnostic_path=diagnostic_path or (ROOT / "results" / DIAGNOSTIC_FILENAME),
            check_git_untracked=True,
        )
    except FrozenError as exc:
        sys.exit(str(exc))
    assert res is not None
    print(f"  frozen       {rec_dir.name} ({res['tree_sha256'][:12]}…)")
    return res


def check_red_proofs() -> list[dict]:
    """红证校验链：名单 → 用例 → run → manifest → 事实 → 白名单 → 体积。"""
    try:
        entries = red_proof.check_evidence(EVIDENCE_DIR, RED_PROOF_LIST)
    except red_proof.RedProofError as exc:
        sys.exit(str(exc))
    print(f"  红证 {len(entries)} 条，名单与证据目录一致")
    return entries


def check_only(*, require_frozen: bool = False) -> None:
    """只读校验：在临时目录回放各套件（不进 results/、不碰 dist/、不出 zip），再按清单与阈值核对。

    打包器正常路径会新建 results/ 运行并覆盖 dist/；这个模式只回答
    「照现在的仓库状态，提交包能过校验吗」，不产出任何提交物。
    """
    check_frozen(require_frozen=require_frozen)
    expected_all = load_expectations()
    suites = resolve_suites(expected_all)
    cal = load_calibration()
    if not D012_COMPARE_REPORT.is_file():
        sys.exit(f"缺少 D-012 门禁对比报告：{D012_COMPARE_REPORT}")
    if _has_sensitive_content(D012_COMPARE_REPORT):
        sys.exit(f"D-012 门禁对比报告未通过公开材料红线检查：{D012_COMPARE_REPORT}")
    with tempfile.TemporaryDirectory(prefix="packcheck-") as tmp:
        for suite in suites:
            out = Path(tmp) / suite
            env = {**os.environ, "AGENTLENS_RECORD": "0"}
            sh(
                [sys.executable, "-m", "agentlens", "run", f"cases/{suite}/",
                 "--adapter", ADAPTER_OF.get(suite, "onegzus"), "--llm-judge", "--out", str(out)],
                cwd=ROOT, env=env, capture_output=True,
            )
            run_dir = next(p for p in out.iterdir() if (p / "summary.json").is_file())
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            if suite == "calibration":
                check_calibration(run_dir, cal)
            else:
                check_expectations(suite, summary, expected_all)
            print(f"  {suite:<12} {run_dir.name}")
            for e in summary.get("plan_exemptions") or []:
                tools = "、".join(f"{name}×{n}" for name, n in e["tools"].items())
                print(f"    计划豁免（不计失败）：{e['case_id']} · {tools}")
    check_red_proofs()
    print("校验通过：预期失败清单、校准阈值、计划豁免单列、红证目录均符合；未生成 zip、未改动 results/。")


def exemptions_md(exemptions: list[dict]) -> str:
    """提交包里的豁免说明：豁免不是失败，但必须单列，否则材料里只剩一个通过率。"""
    lines = [
        "# 计划豁免（不计入失败）",
        "",
        "下列用例在用例文件的 `expect.plan_allow_extra` 里声明了允许的计划外工具调用。"
        "判定口径不变：**计划了未执行仍判失败**，**未声明的计划外调用仍判失败**；"
        "只放行声明过的那几个工具，且每条用例必须写明理由。",
        "",
        "| 套件 | 用例 | 轮次 | 计划外放行（工具×次数） | 样本数 | 理由 |",
        "|---|---|---|---|---|---|",
    ]
    for e in exemptions:
        tools = "、".join(f"{name}×{n}" for name, n in e["tools"].items())
        lines.append(
            f"| {e['suite']} | {e['case_id']} | {e.get('turn', 0)} | {tools} | "
            f"{e.get('samples', 1)} | {e['reason']} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gzus-dir", type=Path, default=Path(os.environ.get("ONEGZUS_DIR", ROOT.parent / "GZUS-PRO-agent")))
    ap.add_argument("--gzus-ref", default="feat/agent")
    ap.add_argument(
        "--check", action="store_true",
        help="只读校验：在临时目录回放六个套件，核对预期清单与校准阈值；不写 results/、不碰 dist/、不生成 zip",
    )
    ap.add_argument(
        "--require-frozen", action="store_true",
        help="强制要求 recordings/library/.frozen 存在并通过指纹校验",
    )
    args = ap.parse_args()

    if args.check:
        check_only(require_frozen=args.require_frozen)
        return

    if subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain"], capture_output=True, text=True).stdout.strip():
        sys.exit("AgentLens 工作区有未提交改动：提交包的源码取自 HEAD，先提交再打包")

    check_frozen(require_frozen=args.require_frozen)
    pkg = DIST / NAME
    shutil.rmtree(pkg, ignore_errors=True)
    pkg.mkdir(parents=True)

    print("回放各用例集…")
    expected_all = load_expectations()
    suites = resolve_suites(expected_all)
    runs = {suite: run_suite(suite, expected_all) for suite in suites}
    print("校验红证目录…")
    check_red_proofs()

    print("组装目录…")
    sub = ROOT / "docs" / "提交包"
    shutil.copy(sub / "00-先看这个.md", pkg)
    shutil.copy(sub / "07-复现指南.md", pkg)
    md_to_pdf(ROOT / "docs" / "作品介绍文档.md", pkg / "01-作品介绍文档.pdf")

    (pkg / "02-缺陷清单").mkdir()
    shutil.copy(ROOT / "docs" / "缺陷清单.md", pkg / "02-缺陷清单")
    shutil.copy(ROOT / "docs" / "修复验证-2026-11-12.md", pkg / "02-缺陷清单")

    cases = pkg / "03-测试用例"
    for suite in suites:
        shutil.copytree(ROOT / "cases" / suite, cases / suite)
    for doc in CASE_DOCS:
        shutil.copy(ROOT / "docs" / doc, cases)

    exemptions: list[dict] = []
    for suite, run_dir in runs.items():
        rec = pkg / "04-执行记录" / f"{suite}-{run_dir.name}"
        rec.mkdir(parents=True)
        for f in ("traces.jsonl", "summary.json"):
            shutil.copy(run_dir / f, rec)
        if (run_dir / "report.html").exists():
            (pkg / "05-报告").mkdir(exist_ok=True)
            shutil.copy(run_dir / "report.html", pkg / "05-报告" / f"{suite}-report.html")
        summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
        exemptions += [{**e, "suite": suite} for e in summary.get("plan_exemptions") or []]
    copy_compare_report(pkg)

    if exemptions:
        # 豁免不是失败，但要在包里看得见，否则材料里只剩一个通过率
        (pkg / "04-执行记录" / "计划豁免.md").write_text(exemptions_md(exemptions), encoding="utf-8")

    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    git_archive(ROOT, "HEAD", pkg / "06-源码" / "AgentLens")
    git_archive(args.gzus_dir, args.gzus_ref, pkg / "06-源码" / "GZUS-PRO-agent", GZUS_FILES)
    gzus_head = subprocess.run(["git", "-C", str(args.gzus_dir), "rev-parse", "--short", args.gzus_ref],
                               capture_output=True, text=True, check=True).stdout.strip()
    (pkg / "06-源码" / "版本.txt").write_text(
        f"AgentLens  {head}\nGZUS-PRO-agent  {args.gzus_ref} @ {gzus_head}（只含回放所需子集）\n", encoding="utf-8")

    # 红证证据与顶层名单；条数必须等于实际 run 目录数（不写常量）
    shutil.copytree(EVIDENCE_DIR, pkg / "08-红证")
    shutil.copy(RED_PROOF_LIST, pkg / "red-proof-manifest.json")
    try:
        red_proof.check_manifest_count(pkg / "red-proof-manifest.json", pkg / "08-红证")
    except red_proof.RedProofError as exc:
        sys.exit(str(exc))

    check_public(pkg)

    zip_path = DIST / f"{NAME}.zip"
    zip_path.unlink(missing_ok=True)
    sh(["zip", "-qr", "-X", zip_path.name, NAME], cwd=DIST)
    print(f"完成：{pkg}\n      {zip_path}（{zip_path.stat().st_size / 1e6:.1f} MB）")


if __name__ == "__main__":
    main()
