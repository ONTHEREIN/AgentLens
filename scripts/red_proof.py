"""red-proof 目录校验（事项 34）：名单 → 用例 → 红证目录 → manifest → 事实 → 白名单。

打包与红证生成共用这一份校验，但两边都直接读 run 数据（summary.json / traces.jsonl），
不读对方生成的结论文件。白名单单一来源是 `agentlens/judge/rules.py:SEMANTIC_CHECKS`。

目录结构（目录名是规格的一部分，只认 red-proof-stub / red-proof-real）：

    notes/evidence/red-proof-stub/<case_id>__turnN/
        manifest.json
        README.md
        run-<run_id>/traces.jsonl
        run-<run_id>/summary.json

条数按 `<case_id>__turnN` 目录唯一计；`run-<run_id>/` 只是子项，三臂录制多跑几次
不会让条数变。`turn` 一律整数，单轮写 0（目录名 `<case_id>__turn0`）。

manifest 字段：case_id / turn / kind / assert_scope / expected_red_check /
actual_reason / script_sha256 / recorded_at / runs / canonical_run。
`runs` 是 `[{run_id, superseded_reason?}]`：非 canonical 的 run 必须写
`superseded_reason`（取值见 SUPERSEDED_REASONS），canonical 自己不需要。
第 4、5、8 条（声明一致、核对事实、白名单）只对 canonical_run 生效；`runs` 里
其余 run 只要求目录完整、manifest 自洽。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.cases import load_cases  # noqa: E402
from agentlens.judge.rules import SEMANTIC_CHECKS  # noqa: E402

KINDS = ("stub", "real")
KIND_DIRS = {"stub": "red-proof-stub", "real": "red-proof-real"}
DIR_KINDS = {name: kind for kind, name in KIND_DIRS.items()}
MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
MANIFEST_KEYS = (
    "case_id", "turn", "kind", "assert_scope", "expected_red_check",
    "actual_reason", "script_sha256", "recorded_at", "runs", "canonical_run",
)
_TURN_IN_NAME = re.compile(r"^(?P<case_id>.+)__turn(?P<turn>\d+)$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# 非 canonical 的 run 必须说明为什么还留着（改值要在这里加并写理由）
SUPERSEDED_REASONS = ("重录—判定能力变化", "三臂对照中的非目标臂", "早期草稿")


class RedProofError(Exception):
    """红证目录不合规。where 是出问题的路径或 case_id#turn，message 直接可读。"""

    def __init__(self, where: Path | str, message: str) -> None:
        self.where = str(where)
        self.message = message
        super().__init__(f"{self.where}: {message}")


def _dump_turn(turn: int) -> str:
    return f"turn{turn}"


def _entry_label(entry: dict) -> str:
    return f"{entry['case_id']} {_dump_turn(entry['turn'])}"


def load_expected(path: Path) -> list[dict]:
    """读名单：每条 case_id / turn（整数，单轮写 0）/ expected_red_check；重复 (case_id, turn) 直接拒。"""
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
        if not isinstance(turn, int) or isinstance(turn, bool) or turn < 0:
            raise RedProofError(path, f"{case_id} 的 turn 必须是 >=0 的整数（单轮写 0）")
        if not isinstance(check, str) or not check:
            raise RedProofError(path, f"{case_id} 缺 expected_red_check")
        key = (case_id, turn)
        if key in seen:
            raise RedProofError(path, f"{case_id} {_dump_turn(turn)} 在名单里重复")
        seen.add(key)
        entries.append({"case_id": case_id, "turn": turn, "expected_red_check": check})
    return entries


def case_dirs(root: Path) -> list[Path]:
    """证据根下的红证目录（<kind>/<case_id>__turnN）；缺 manifest 的也要找得到。"""
    out: list[Path] = []
    for kind_name in KIND_DIRS.values():
        kind_dir = root / kind_name
        if not kind_dir.is_dir():
            continue
        for case_dir in sorted(p for p in kind_dir.iterdir() if p.is_dir()):
            if (case_dir / "manifest.json").is_file() or any(case_dir.glob("run-*")):
                out.append(case_dir)
    return out


def run_dirs(case_dir: Path) -> list[Path]:
    """一个红证目录下的 run-<run_id>/ 子项（只认带 traces.jsonl 的）。"""
    return sorted(p for p in case_dir.glob("run-*") if p.is_dir() and (p / "traces.jsonl").is_file())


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


def manifest_of(case_dir: Path) -> dict:
    """红证目录的 manifest.json：声明（case_id / turn / check / kind / runs / canonical）。"""
    path = case_dir / "manifest.json"
    if not path.is_file():
        raise RedProofError(case_dir, f"缺 manifest.json（红证目录 {case_dir.name}）")
    body = _read_json(path)
    missing = [key for key in MANIFEST_KEYS if key not in body]
    if missing:
        raise RedProofError(path, f"manifest 缺字段 {missing}（红证目录 {case_dir.name}）")
    turn = body["turn"]
    if not isinstance(turn, int) or isinstance(turn, bool) or turn < 0:
        raise RedProofError(
            path, f"manifest.turn 必须是 >=0 的整数（单轮写 0；红证目录 {case_dir.name}）")
    runs = body["runs"]
    if not isinstance(runs, list) or not runs:
        raise RedProofError(path, f"manifest.runs 必须是非空列表（红证目录 {case_dir.name}）")
    ids: list[str] = []
    for index, item in enumerate(runs):
        if not isinstance(item, dict) or not isinstance(item.get("run_id"), str) or not item["run_id"]:
            raise RedProofError(
                path, f"manifest.runs[{index}] 必须是带 run_id 的对象（红证目录 {case_dir.name}）")
        ids.append(item["run_id"])
    if len(set(ids)) != len(ids):
        raise RedProofError(path, f"manifest.runs 有重复 run_id（红证目录 {case_dir.name}）")
    if body["canonical_run"] not in ids:
        raise RedProofError(
            path, f"manifest.canonical_run={body['canonical_run']!r} 不在 runs 里（红证目录 {case_dir.name}）")
    for item in runs:
        if item["run_id"] == body["canonical_run"]:
            continue
        reason = item.get("superseded_reason")
        if reason not in SUPERSEDED_REASONS:
            raise RedProofError(
                path,
                f"非 canonical run {item['run_id']!r} 缺合法 superseded_reason（{reason!r}）；"
                f"允许 {list(SUPERSEDED_REASONS)}（红证目录 {case_dir.name}）",
            )
    if body["kind"] not in KINDS:
        raise RedProofError(path, f"kind={body['kind']!r} 不在 {KINDS}（红证目录 {case_dir.name}）")
    for key in ("assert_scope", "actual_reason", "recorded_at"):
        if not isinstance(body[key], str) or not body[key]:
            raise RedProofError(path, f"manifest.{key} 必须是非空字符串（红证目录 {case_dir.name}）")
    if not isinstance(body["script_sha256"], str) or not _SHA256.match(body["script_sha256"]):
        raise RedProofError(path, f"manifest.script_sha256 不是 64 位小写 sha256（红证目录 {case_dir.name}）")
    return body


def _check_path_name(case_dir: Path, manifest: dict) -> None:
    """路径本身也是声明：<case_id>__turnN（单轮为 __turn0）必须与 manifest 相等。"""
    match = _TURN_IN_NAME.match(case_dir.name)
    if match is None:
        raise RedProofError(case_dir, f"目录名 {case_dir.name!r} 必须是 <case_id>__turnN")
    case_id = match.group("case_id")
    turn = int(match.group("turn"))
    if (case_id, turn) != (manifest["case_id"], manifest["turn"]):
        raise RedProofError(
            case_dir,
            f"目录名 {case_dir.name!r} 与 manifest 的 case_id={manifest['case_id']!r}、"
            f"turn={manifest['turn']!r} 不相等（路径本身也是声明）",
        )


def check_whitelist(entries: list[dict]) -> None:
    """expected_red_check 必须取语义断言；名单外的名字（含将来的新 id）一律拒。"""
    for entry in entries:
        if entry["expected_red_check"] not in SEMANTIC_CHECKS:
            raise RedProofError(
                _entry_label(entry),
                f"expected_red_check={entry['expected_red_check']!r} 不在 judge/rules.py 的 "
                f"SEMANTIC_CHECKS 里；要扩白名单，在 rules.py 里加并写理由",
            )


def check_case_yaml(entries: list[dict], cases_root: Path) -> None:
    """名单 → 用例：每个 case_id 在 cases/ 下必须有 YAML。"""
    from agentlens.tool_catalog import CATALOG_FILENAMES

    known: dict[str, Path] = {}
    for file in sorted(cases_root.rglob("*.yaml")):
        if file.name in CATALOG_FILENAMES:
            continue
        for case in load_cases(file):
            known[case.id] = file
    for entry in entries:
        if entry["case_id"] not in known:
            raise RedProofError(cases_root, f"名单里的 {entry['case_id']} 在 cases/ 下没有 YAML")


def check_layout(root: Path) -> None:
    """目录完整性：只认两套 kind 目录；红证目录齐备；runs 与磁盘一一对应；路径是声明。"""
    for child in sorted(root.iterdir()):
        if child.is_dir() and child.name not in DIR_KINDS:
            raise RedProofError(
                child, f"未知的证据目录 {child.name!r}；只认 {sorted(KIND_DIRS.values())}")

    for case_dir in case_dirs(root):
        for name in ("manifest.json", "README.md"):
            if not (case_dir / name).is_file():
                raise RedProofError(
                    case_dir, f"缺 {name}（红证目录 {case_dir.name}：manifest 与 README 必须齐备）")
        manifest = manifest_of(case_dir)
        expected_dir = KIND_DIRS[manifest["kind"]]
        if case_dir.parent.name != expected_dir:
            raise RedProofError(
                case_dir,
                f"manifest.kind={manifest['kind']!r} 应放在 {expected_dir!r}，"
                f"实际 {case_dir.parent.name!r}（红证目录 {case_dir.name}）",
            )
        _check_path_name(case_dir, manifest)

        dirs = {p.name[4:]: p for p in case_dir.iterdir() if p.is_dir() and p.name.startswith("run-")}
        unknown = sorted(p.name for p in case_dir.iterdir() if p.is_dir() and not p.name.startswith("run-"))
        if unknown:
            raise RedProofError(case_dir, f"红证目录下只能有 run-<run_id>/ 子目录，发现 {unknown}")
        declared = {item["run_id"] for item in manifest["runs"]}
        if declared != set(dirs):
            raise RedProofError(
                case_dir,
                f"manifest.runs 与磁盘上的 run 目录对不上：manifest 多 "
                f"{sorted(declared - set(dirs))}，磁盘多 {sorted(set(dirs) - declared)}",
            )
        for run_id, run_dir in sorted(dirs.items()):
            for name in ("traces.jsonl", "summary.json"):
                if not (run_dir / name).is_file():
                    raise RedProofError(
                        run_dir, f"run 目录缺 {name}（红证目录 {case_dir.name} · run {run_id}）")
            if _summary(run_dir).get("run_id") != run_id:
                raise RedProofError(
                    run_dir,
                    f"summary.run_id={_summary(run_dir).get('run_id')!r} 与目录名 run-{run_id} 不符",
                )


def check_runs_vs_list(root: Path, entries: list[dict]) -> None:
    """名单 ↔ 红证目录：目录的 (case_id, turn) 必须在名单里；名单里有而包里没有的，点名缺的。"""
    wanted = {(entry["case_id"], entry["turn"]) for entry in entries}
    seen: set[tuple[str, int | None]] = set()
    for case_dir in case_dirs(root):
        manifest = manifest_of(case_dir)
        key = (manifest["case_id"], manifest["turn"])
        if key not in wanted:
            raise RedProofError(case_dir, f"{_dump_turn(manifest['turn'])} 不在 red-proof 名单里（{manifest['case_id']}）")
        seen.add(key)
        for run in run_dirs(case_dir):
            ids = _run_case_ids(run)
            if len(ids) != 1 or next(iter(ids)) != manifest["case_id"]:
                raise RedProofError(
                    run, f"run 的 case_id {sorted(ids)} 与 manifest 的 {manifest['case_id']!r} 不符")

    missing = sorted(wanted - seen)
    if missing:
        label = "、".join(f"{case} {_dump_turn(turn)}" for case, turn in missing)
        raise RedProofError(root, f"名单里的红证没有对应目录：{label}")


def _run_case_ids(run_dir: Path) -> set[str]:
    ids = {trace["case_id"] for trace in _read_traces(run_dir)}
    summary_ids = {row["case_id"] for row in _summary(run_dir).get("cases", [])}
    if ids != summary_ids:
        raise RedProofError(run_dir, f"summary.json 与 traces.jsonl 的 case_id 对不上：{sorted(summary_ids)} vs {sorted(ids)}")
    return ids


def check_declaration(root: Path, entries: list[dict]) -> None:
    """声明一致：名单与 manifest 的 expected_red_check、turn 必须相等。"""
    by_key = {(entry["case_id"], entry["turn"]): entry for entry in entries}
    for case_dir in case_dirs(root):
        manifest = manifest_of(case_dir)
        entry = by_key.get((manifest["case_id"], manifest["turn"]))
        if entry is None:
            continue  # 名单外由 check_runs_vs_list 报
        if entry["expected_red_check"] != manifest["expected_red_check"]:
            raise RedProofError(
                case_dir / "manifest.json",
                f"{manifest['case_id']} {_dump_turn(manifest['turn'])} 名单写 "
                f"{entry['expected_red_check']!r}，manifest 写 {manifest['expected_red_check']!r}",
            )


def _failed_checks(trace: dict) -> set[str]:
    return {check["check"] for check in trace.get("verdict", {}).get("checks", []) if not check.get("passed")}


def check_fact(root: Path) -> None:
    """核对事实：canonical_run 的指定 check 在指定轮必须 failed；summary 与 traces 对不上也失败。

    其余 run 只做自洽校验（summary ↔ traces、case_id / turn 对齐），不要求判红。
    """
    for case_dir in case_dirs(root):
        manifest = manifest_of(case_dir)
        for run in run_dirs(case_dir):
            _check_run_consistency(run, manifest)
        canonical = case_dir / f"run-{manifest['canonical_run']}"
        if not canonical.is_dir() or not (canonical / "traces.jsonl").is_file():
            raise RedProofError(case_dir, f"canonical_run={manifest['canonical_run']!r} 的目录不存在")
        _check_canonical_red(canonical, manifest)


def _check_run_consistency(run_dir: Path, manifest: dict) -> None:
    rows = {(row["case_id"], row["turn"]): row for row in _summary(run_dir).get("cases", [])}
    traces = {(trace["case_id"], trace["turn"]): trace for trace in _read_traces(run_dir)}
    if set(rows) != set(traces):
        raise RedProofError(
            run_dir,
            f"summary.json 与 traces.jsonl 的 (case_id, turn) 对不上：仅在 summary "
            f"{sorted(set(rows) - set(traces))}，仅在 traces {sorted(set(traces) - set(rows))}",
        )
    for key, row in rows.items():
        summary_failed = set(row.get("failed_checks") or [])
        trace_failed = _failed_checks(traces[key])
        if summary_failed != trace_failed:
            raise RedProofError(
                run_dir,
                f"{key[0]} turn{key[1]} 的 failed_checks 对不上：summary {sorted(summary_failed)}，"
                f"traces {sorted(trace_failed)}",
            )


def _check_canonical_red(run_dir: Path, manifest: dict) -> None:
    case_id = manifest["case_id"]
    turn = manifest["turn"]
    check = manifest["expected_red_check"]
    label = f"{case_id} {_dump_turn(manifest['turn'])}"

    rows = {(row["case_id"], row["turn"]): row for row in _summary(run_dir).get("cases", [])}
    traces = {(trace["case_id"], trace["turn"]): trace for trace in _read_traces(run_dir)}
    key = (case_id, turn)
    if key not in rows or key not in traces:
        raise RedProofError(run_dir, f"canonical_run 里找不到 {label} 的 trace")
    if rows[key].get("verdict") != "fail":
        raise RedProofError(run_dir, f"{label} 判定是 {rows[key].get('verdict')!r}，红证必须判红")
    if check not in set(rows[key].get("failed_checks") or []):
        raise RedProofError(
            run_dir, f"{label} 的 failed_checks={rows[key].get('failed_checks')} 里没有 {check!r}")
    if check not in _failed_checks(traces[key]):
        raise RedProofError(run_dir, f"{label} 的 trace 里 {check!r} 不是 failed")


def check_size(root: Path, limit: int = MAX_EVIDENCE_BYTES) -> None:
    """体积：notes/evidence 复制前总大小超过 5MB 就拒，并列出最大的几个红证目录。"""
    def _size(path: Path) -> int:
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())

    total = _size(root)
    if total <= limit:
        return
    sizes = sorted(
        ((_size(case_dir), case_dir) for case_dir in case_dirs(root)), reverse=True)[:5]
    top = "、".join(
        f"{path.relative_to(root)}（{size / 1024 / 1024:.1f}MB）" for size, path in sizes) or "无"
    raise RedProofError(
        root, f"红证证据总大小 {total / 1024 / 1024:.1f}MB 超过 {limit // 1024 // 1024}MB；"
              f"最大的目录：{top}")


def check_manifest_count(manifest_path: Path, root: Path) -> None:
    """汇总：顶层清单条数 == 实际 <case_id>__turnN 目录数（不写常量）。

    run-<run_id>/ 只是子项，三臂录制多跑几次不影响条数。
    """
    entries = load_expected(manifest_path)
    actual = len(case_dirs(root))
    if len(entries) != actual:
        raise RedProofError(
            manifest_path,
            f"红证清单 {len(entries)} 条，实际红证目录 {actual} 个，数量对不上")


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
