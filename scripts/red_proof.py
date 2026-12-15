"""red-proof 目录校验（事项 34）：名单 → 用例 → run → manifest → 事实 → 白名单。

打包与红证生成共用这一份校验，但两边都直接读 run 数据（summary.json / traces.jsonl），
不读对方生成的结论文件。白名单单一来源是 `agentlens/judge/rules.py:SEMANTIC_CHECKS`。

证据目录约定：

    notes/evidence/<kind>/<case_id>__turnN/
        manifest.json        # case_id / turn / expected_red_check / kind
        README.md            # 这条红证怎么造、怎么复现
        <run_id>/
            traces.jsonl
            summary.json

`turn: null` 表示单轮，对应 trace 的 turn=0。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.cases import load_cases  # noqa: E402
from agentlens.judge.rules import SEMANTIC_CHECKS  # noqa: E402

KINDS = ("stub", "real")
MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
MANIFEST_KEYS = ("case_id", "turn", "expected_red_check", "kind")


class RedProofError(Exception):
    """红证目录不合规。where 是出问题的路径或 case_id#turn，message 直接可读。"""

    def __init__(self, where: Path | str, message: str) -> None:
        self.where = str(where)
        self.message = message
        super().__init__(f"{self.where}: {message}")


def _dump_turn(turn: int | None) -> str:
    return "单轮" if turn is None else f"turn{turn}"


def load_expected(path: Path) -> list[dict]:
    """读名单：每条 case_id / turn（可为 null）/ expected_red_check；重复 (case_id, turn) 直接拒。"""
    if not path.is_file():
        raise RedProofError(path, "缺红证名单")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RedProofError(path, f"不是合法 JSON：{exc}") from exc
    if not isinstance(raw, list):
        raise RedProofError(path, "名单顶层必须是数组")

    entries: list[dict] = []
    seen: set[tuple[str, int | None]] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise RedProofError(path, f"第 {index} 条不是对象")
        case_id, turn, check = item.get("case_id"), item.get("turn"), item.get("expected_red_check")
        if not isinstance(case_id, str) or not case_id:
            raise RedProofError(path, f"第 {index} 条缺 case_id")
        if turn is not None and (not isinstance(turn, int) or isinstance(turn, bool) or turn < 1):
            raise RedProofError(path, f"{case_id} 的 turn 必须是正整数或 null")
        if not isinstance(check, str) or not check:
            raise RedProofError(path, f"{case_id} 缺 expected_red_check")
        key = (case_id, turn)
        if key in seen:
            raise RedProofError(path, f"{case_id} {_dump_turn(turn)} 在名单里重复")
        seen.add(key)
        entries.append({"case_id": case_id, "turn": turn, "expected_red_check": check})
    return entries


def run_dirs(root: Path) -> list[Path]:
    """证据根下所有带 traces.jsonl 的目录，即一条红证的运行记录。"""
    return sorted(p for p in root.rglob("*") if p.is_dir() and (p / "traces.jsonl").is_file())


def check_whitelist(entries: list[dict]) -> None:
    """expected_red_check 必须取语义断言；名单外的名字（含将来的新 id）一律拒。"""
    for entry in entries:
        if entry["expected_red_check"] not in SEMANTIC_CHECKS:
            raise RedProofError(
                f"{entry['case_id']} {_dump_turn(entry['turn'])}",
                f"expected_red_check={entry['expected_red_check']!r} 不在 judge/rules.py 的 "
                f"SEMANTIC_CHECKS 里；要扩白名单，在 rules.py 里加并写理由",
            )


def check_case_yaml(entries: list[dict], cases_root: Path) -> None:
    """名单 → 用例：每个 case_id 在 cases/ 下必须有 YAML。"""
    known: dict[str, Path] = {}
    for file in sorted(cases_root.rglob("*.yaml")):
        for case in load_cases(file):
            known[case.id] = file
    for entry in entries:
        if entry["case_id"] not in known:
            raise RedProofError(cases_root, f"名单里的 {entry['case_id']} 在 cases/ 下没有 YAML")


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RedProofError(path, f"不是合法 JSON：{exc}") from exc


def _read_traces(run_dir: Path) -> list[dict]:
    traces = []
    for line in (run_dir / "traces.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            traces.append(json.loads(line))
    return traces


def _summary(run_dir: Path) -> dict:
    path = run_dir / "summary.json"
    if not path.is_file():
        raise RedProofError(run_dir, "缺 summary.json")
    return _read_json(path)


def manifest_of(run_dir: Path) -> dict:
    """run 目录同级的 manifest.json：红证声明（case_id / turn / expected_red_check / kind）。"""
    path = run_dir.parent / "manifest.json"
    if not path.is_file():
        raise RedProofError(run_dir.parent, f"缺 manifest.json（红证 {_case_label(run_dir)}）")
    body = _read_json(path)
    missing = [key for key in MANIFEST_KEYS if key not in body]
    if missing:
        raise RedProofError(path, f"manifest 缺字段 {missing}（红证 {_case_label(run_dir)}）")
    return body


def _case_label(run_dir: Path) -> str:
    """报错用标签：优先读 manifest，读不到就退回目录名，不能因坏 manifest 丢 case_id。"""
    try:
        body = _read_json(run_dir.parent / "manifest.json")
        return f"{body.get('case_id', run_dir.parent.name)} {_dump_turn(body.get('turn'))}"
    except (RedProofError, OSError):
        return run_dir.parent.name


def _run_case_ids(run_dir: Path) -> set[str]:
    ids = {trace["case_id"] for trace in _read_traces(run_dir)}
    summary_ids = {row["case_id"] for row in _summary(run_dir).get("cases", [])}
    if ids != summary_ids:
        raise RedProofError(run_dir, f"summary.json 与 traces.jsonl 的 case_id 对不上：{sorted(summary_ids)} vs {sorted(ids)}")
    return ids


def check_layout(root: Path) -> None:
    """目录完整性：run 目录同级有 manifest.json + README.md；kind 与所在目录一致。"""
    for run in run_dirs(root):
        case_dir = run.parent
        for name in ("manifest.json", "README.md"):
            if not (case_dir / name).is_file():
                raise RedProofError(
                    case_dir, f"缺 {name}（红证 {_case_label(run)}：run 目录同级必须齐备）")
        manifest = manifest_of(run)
        kind = manifest["kind"]
        if kind not in KINDS:
            raise RedProofError(
                case_dir / "manifest.json", f"kind={kind!r} 不在 {KINDS}（红证 {_case_label(run)}）")
        if case_dir.parent.name != kind:
            raise RedProofError(
                case_dir,
                f"manifest.kind={kind!r} 与所在目录 {case_dir.parent.name!r} 不符（红证 {_case_label(run)}）",
            )


def check_runs_vs_list(root: Path, entries: list[dict]) -> None:
    """名单 ↔ run：run 的 case_id 必须在名单里；名单里有而包里没有 run 的，点名缺的 case_id。"""
    wanted = {(entry["case_id"], entry["turn"]) for entry in entries}
    seen: dict[tuple[str, int | None], Path] = {}
    for run in run_dirs(root):
        ids = _run_case_ids(run)
        if len(ids) != 1:
            raise RedProofError(run, f"一个 run 目录里出现多个 case_id：{sorted(ids)}")
        case_id = next(iter(ids))
        manifest = manifest_of(run)
        if manifest["case_id"] != case_id:
            raise RedProofError(
                run.parent / "manifest.json",
                f"manifest.case_id={manifest['case_id']!r} 与运行记录 {case_id!r} 不符",)
        key = (case_id, manifest["turn"])
        if key not in wanted:
            raise RedProofError(run, f"{case_id} {_dump_turn(manifest['turn'])} 不在 red-proof 名单里")
        if key in seen:
            raise RedProofError(
                run, f"{case_id} {_dump_turn(manifest['turn'])} 有两份 run 目录：{seen[key]} 与 {run}")
        seen[key] = run

    missing = sorted(wanted - set(seen))
    if missing:
        label = "、".join(f"{case} {_dump_turn(turn)}" for case, turn in missing)
        raise RedProofError(root, f"名单里的红证没有对应 run 目录：{label}")


def check_declaration(root: Path, entries: list[dict]) -> None:
    """声明一致：名单与 manifest 的 expected_red_check、turn 必须相等（null = 单轮）。"""
    by_key = {(entry["case_id"], entry["turn"]): entry for entry in entries}
    for run in run_dirs(root):
        manifest = manifest_of(run)
        entry = by_key.get((manifest["case_id"], manifest["turn"]))
        if entry is None:
            continue  # 缺 run / 名单外由 check_runs_vs_list 报
        if entry["expected_red_check"] != manifest["expected_red_check"]:
            raise RedProofError(
                run.parent / "manifest.json",
                f"{manifest['case_id']} {_dump_turn(manifest['turn'])} 名单写 "
                f"{entry['expected_red_check']!r}，manifest 写 {manifest['expected_red_check']!r}",
            )


def _failed_checks(trace: dict) -> set[str]:
    return {check["check"] for check in trace.get("verdict", {}).get("checks", []) if not check.get("passed")}


def check_fact(root: Path) -> None:
    """核对事实：指定 check 在指定轮必须是 failed；summary 与 traces 对不上也失败。

    `turn: null` = 单轮，读 trace 的 turn=0。两个文件各查一次，互为交叉验证。
    """
    for run in run_dirs(root):
        _check_fact_one(run)


def _check_fact_one(run_dir: Path) -> None:
    manifest = manifest_of(run_dir)
    case_id = manifest["case_id"]
    turn = 0 if manifest["turn"] is None else manifest["turn"]
    check = manifest["expected_red_check"]
    label = f"{case_id} {_dump_turn(manifest['turn'])}"

    summary = _summary(run_dir)
    rows = {(row["case_id"], row["turn"]): row for row in summary.get("cases", [])}
    traces = {(trace["case_id"], trace["turn"]): trace for trace in _read_traces(run_dir)}
    if set(rows) != set(traces):
        only_summary = sorted(set(rows) - set(traces))
        only_traces = sorted(set(traces) - set(rows))
        raise RedProofError(
            run_dir,
            f"summary.json 与 traces.jsonl 的 (case_id, turn) 对不上：仅在 summary {only_summary}，"
            f"仅在 traces {only_traces}（红证 {label}）",
        )

    for key, row in rows.items():
        summary_failed = set(row.get("failed_checks") or [])
        trace = traces[key]
        trace_failed = _failed_checks(trace)
        if summary_failed != trace_failed:
            raise RedProofError(
                run_dir,
                f"{key[0]} turn{key[1]} 的 failed_checks 对不上：summary {sorted(summary_failed)}，"
                f"traces {sorted(trace_failed)}（红证 {label}）",
            )

    key = (case_id, turn)
    if key not in rows:
        raise RedProofError(run_dir, f"找不到 {label} 的 trace（红证 {label}）")
    if rows[key].get("verdict") != "fail":
        raise RedProofError(
            run_dir, f"{label} 判定是 {rows[key].get('verdict')!r}，红证必须判红（红证 {label}）")
    if check not in set(rows[key].get("failed_checks") or []):
        raise RedProofError(
            run_dir,
            f"{label} 的 failed_checks={rows[key].get('failed_checks')} 里没有 {check!r}（红证 {label}）",
        )
    if check not in _failed_checks(traces[key]):
        raise RedProofError(
            run_dir, f"{label} 的 trace 里 {check!r} 不是 failed（红证 {label}）")


def check_size(root: Path, limit: int = MAX_EVIDENCE_BYTES) -> None:
    """体积：notes/evidence 复制前总大小超过 5MB 就拒，并列出最大的几个红证目录。"""
    def _size(path: Path) -> int:
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())

    total = _size(root)
    if total <= limit:
        return
    sizes: list[tuple[int, Path]] = []
    for kind_dir in sorted(root.iterdir()):
        if not kind_dir.is_dir():
            continue
        for case_dir in sorted(kind_dir.iterdir()):
            if case_dir.is_dir():
                sizes.append((_size(case_dir), case_dir))
    top = "、".join(
        f"{path.relative_to(root)}（{size / 1024 / 1024:.1f}MB）"
        for size, path in sorted(sizes, reverse=True)[:5]) or "无"
    raise RedProofError(
        root, f"红证证据总大小 {total / 1024 / 1024:.1f}MB 超过 {limit // 1024 // 1024}MB；"
              f"最大的目录：{top}")


def check_manifest_count(manifest_path: Path, root: Path) -> None:
    """汇总：顶层 red-proof-manifest.json 条数 == 实际 run 目录数（不写常量）。"""
    entries = load_expected(manifest_path)
    actual = len(run_dirs(root))
    if len(entries) != actual:
        raise RedProofError(
            manifest_path, f"红证清单 {len(entries)} 条，实际 run 目录 {actual} 个，数量对不上")


def check_evidence(root: Path, expected_path: Path, cases_root: Path | None = None) -> list[dict]:
    """打包前的完整校验链；任一不过抛 RedProofError（点名 case_id 与路径）。"""
    entries = load_expected(expected_path)
    check_whitelist(entries)
    check_case_yaml(entries, cases_root or ROOT / "cases")
    check_runs_vs_list(root, entries)
    check_layout(root)
    check_declaration(root, entries)
    check_fact(root)
    check_size(root)
    return entries
