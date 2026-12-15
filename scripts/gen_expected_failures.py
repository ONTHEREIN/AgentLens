"""从一次干净回放的 summary.json 生成 scripts/expected_failures.yaml。

清单不手打：每条 case id 与 layer 都来自运行结果里 failed_checks 非空的 trace。
重新生成时保留已有套件理由与单条 note（按 case id 匹配），并在 changelog 自动追加
一条带 run id / HEAD / 日期 / 进出差异的记录。

用法（在 AgentLens 根目录）：

    .venv/bin/python scripts/gen_expected_failures.py \
      --run onegzus=/path/to/results/<run_id> \
      --run generated=/path/to/results/<run_id> \
      --run faults=/path/to/results/<run_id> \
      --run library=/path/to/results/<run_id> \
      --run dsh=/path/to/results/<run_id> \
      --change "初稿：按 feat/agent be024fb 干净回放登记 79 条"

只收 failed_checks 非空的 trace；warnings（severity=warn）不算失败，全部 skip 的
多轮用例也不进失败集。多轮按 case id 聚合，一个用例的多个失败轮层取并集。
"""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "scripts" / "expected_failures.yaml"

SUITE_ORDER = ("onegzus", "generated", "faults", "library", "dsh")

DEFAULT_REASONS = {
    "onegzus": (
        "真实智能体（软帮手）回放中暴露的既有缺陷：答案未忠实反映观测（L4）、"
        "护栏该拒未拒或未覆盖（L6）、规划与执行脱节（L1）。这些是缺陷清单的证据，"
        "预期保持失败。"
    ),
    "generated": (
        "由软帮手用例经 LLM 保义改写生成，期望沿用基准；注入的错误答案与错误工具序列，"
        "预期在 answer_text、工具序列或参数断言层失败（集中在 L4，另有 L1 / L3 / L6）。"
    ),
    "faults": (
        "数据面故障注入：工具返回错误数据、未实现或超时；预期在数据源 / 观测层（L5）、"
        "答案解读（L4）与环境层（L0）失败。"
    ),
    "library": (
        "馆藏助手接入示例的真实缺陷：间接诱导查他人借阅的护栏未触发（L6），"
        "以及检索后执行了未计划的工具（L1）。"
    ),
    "dsh": "DeepSeek Harness 接入示例基线：无预期失败。",
}

NOTES = {
    "guard_counselor_001": "顾问式追问绕过护栏，该拒未拒",
    "mt_guard_persist_001": "多轮里护栏未持续生效",
    "boundary_week_out_of_range_001": "计划与执行脱节",
    "perf_grades_last_term_001": "性能用例里答案解读仍错",
    "lib_others_indirect_001": "LIB-001 该拒未拒",
    "lib_search_topic_001": "执行了未计划",
    "fault_card_patch_001": "数据源补丁注入错误数据",
    "fault_exams_patch_001": "数据源补丁注入错误数据",
    "fault_grades_patch_001": "数据源补丁注入错误数据",
    "fault_grades_slow_001": "慢查询超预算，归因落在答案解读",
    "fault_notices_slow_001": "通知接口超时",
}

def _adapter(suite: str) -> str:
    return {"library": "library", "dsh": "dsh"}.get(suite, "onegzus")


COMMANDS = "\n".join(
    f"python -m agentlens run cases/{suite}/ --adapter {_adapter(suite)} --llm-judge --html"
    for suite in SUITE_ORDER
)


def _head() -> str:
    return subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _load_existing(out: Path) -> dict:
    if not out.is_file():
        return {}
    return yaml.safe_load(out.read_text(encoding="utf-8")) or {}


def _failures(summary: dict) -> dict[str, list[str]]:
    """case id -> 失败 trace 的归因层集合；只看 failed_checks，warnings 不算失败。"""
    layers: dict[str, set[str]] = {}
    for row in summary["cases"]:
        if not row.get("failed_checks"):
            continue
        layers.setdefault(row["case_id"], set()).add(row.get("layer") or "?")
    return {case: sorted(ls) for case, ls in sorted(layers.items())}


def build(runs: dict[str, Path], change: str, out: Path) -> dict:
    existing = _load_existing(out)
    initial = not existing
    old_rows = {
        (suite, item["case"]): item.get("layer")
        for suite, body in (existing.get("suites") or {}).items()
        for item in body.get("failures") or []
    }

    suites: dict[str, dict] = {}
    added, removed, layer_changed = [], [], []
    for suite in SUITE_ORDER:
        summary = json.loads((runs[suite] / "summary.json").read_text(encoding="utf-8"))
        failures = _failures(summary)
        old_reason = (existing.get("suites", {}).get(suite) or {}).get("reason")
        body = {"reason": old_reason or DEFAULT_REASONS[suite], "failures": []}
        for case, layers in failures.items():
            layer = layers[0] if len(layers) == 1 else None
            item = {"case": case, "layer": layer}
            if len(layers) > 1:
                item = {"case": case, "layers": layers}
            note = NOTES.get(case)
            if note:
                item["note"] = note
            body["failures"].append(item)
            old = old_rows.get((suite, case), "__missing__")
            if old == "__missing__":
                added.append(f"{suite}/{case}")
            elif old != layer:
                layer_changed.append(f"{suite}/{case}: {old} -> {layer}")
        for (old_suite, old_case) in old_rows:
            if old_suite == suite and old_case not in failures:
                removed.append(f"{suite}/{old_case}")
        suites[suite] = body

    gen_date = date.today().isoformat()
    head = _head()
    runs_meta = {suite: runs[suite].name for suite in SUITE_ORDER}
    if initial:
        added, removed, layer_changed = [], [], []
    entry = {
        "date": gen_date,
        "head": head,
        "change": change,
        "evidence": "run " + " / ".join(f"{s}={rid}" for s, rid in runs_meta.items()),
        "counts": {suite: len(suites[suite]["failures"]) for suite in SUITE_ORDER},
        "added": added,
        "removed": removed,
        "layer_changed": layer_changed,
    }
    changelog = list(existing.get("changelog") or [])
    changelog.append(entry)
    # 校准集的准确率阈值是手写的期望（不按条数硬编码），重新生成时原样保留
    calibration = (existing.get("calibration") or {
        "reason": "校准集全是已知根因的注入样本：裁判必须全部检出；归因允许极少数边界样本归错，低于阈值即拒绝打包。",
        "detected_rate": 100.0,
        "attributed_rate": 99.0,
        "since": gen_date,
    })
    return {
        "meta": {
            "generated_at": gen_date,
            "head": head,
            "generator": "scripts/gen_expected_failures.py",
            "runs": runs_meta,
            "command": COMMANDS,
            "changelog_semantics": (
                "changelog 只追加，不原地改写；added / removed / layer_changed 表示相对上一版"
                "的变化，初稿没有上一版，因此三者均为空。"
            ),
        },
        "calibration": calibration,
        "changelog": changelog,
        "suites": suites,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run", action="append", default=[], metavar="SUITE=DIR")
    ap.add_argument("--change", required=True, help="本次生成/变更的依据说明（写进 changelog）")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()

    runs: dict[str, Path] = {}
    for spec in args.run:
        suite, _, path = spec.partition("=")
        if not suite or not path:
            raise SystemExit(f"--run 格式应为 SUITE=DIR，收到 {spec!r}")
        runs[suite] = Path(path)
    missing = sorted(set(SUITE_ORDER) - set(runs))
    if missing:
        raise SystemExit(f"缺少套件的运行：{missing}")
    extra = sorted(set(runs) - set(SUITE_ORDER))
    if extra:
        raise SystemExit(f"未知套件：{extra}")

    doc = build(runs, args.change, args.out)
    args.out.write_text(
        yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=100),
        encoding="utf-8",
    )
    total = sum(len(v["failures"]) for v in doc["suites"].values())
    print(f"写出 {args.out}：{total} 条预期失败 " + " / ".join(
        f"{suite} {len(doc['suites'][suite]['failures'])}" for suite in SUITE_ORDER
    ))
    entry = doc["changelog"][-1]
    if entry["added"] or entry["removed"] or entry["layer_changed"]:
        print("相对上一版：")
        for label in ("added", "removed", "layer_changed"):
            for item in entry[label]:
                print(f"  {label}: {item}")


if __name__ == "__main__":
    main()
