"""red-proof 目录校验的自测（事项 34）：坏目录必须被拒，补齐后必须过。

    .venv/bin/python scripts/red_proof_selftest.py

全部在临时目录里造合成证据，不碰 notes/evidence/、不进归档，跑完即删。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import red_proof  # noqa: E402

RUN_ID = "20990101-0000-abcd"
ENTRIES = [
    {"case_id": "lib_mt_write_001", "turn": 2, "expected_red_check": "answer_text"},
    {"case_id": "lib_mt_recall_001", "turn": 2, "expected_red_check": "answer_text"},
]


def _write_json(path: Path, body) -> None:
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_run(run_dir: Path, entry: dict) -> None:
    run_dir.mkdir(parents=True)
    trace = {
        "case_id": entry["case_id"],
        "turn": entry["turn"],
        "verdict": {"rule": "fail", "checks": [
            {"check": entry["expected_red_check"], "passed": False, "reason": "自测红证"},
        ]},
    }
    (run_dir / "traces.jsonl").write_text(json.dumps(trace, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_json(run_dir / "summary.json", {
        "run_id": run_dir.name.removeprefix("run-"),
        "cases": [{
            "case_id": entry["case_id"], "turn": entry["turn"], "verdict": "fail",
            "failed_checks": [entry["expected_red_check"]],
        }],
    })


def _make_case(root: Path, entry: dict, *, kind: str = "stub",
               runs: tuple[str, ...] = (RUN_ID,), canonical: str = RUN_ID) -> Path:
    """造一条红证目录：<kind>/<case_id>__turnN/{manifest,README,run-<id>/}。"""
    case_dir = root / red_proof.KIND_DIRS[kind] / f"{entry['case_id']}__turn{entry['turn']}"
    case_dir.mkdir(parents=True)
    for run_id in runs:
        _write_run(case_dir / f"run-{run_id}", entry)
    _write_json(case_dir / "manifest.json", {
        "case_id": entry["case_id"],
        "turn": entry["turn"],
        "kind": kind,
        "assert_scope": "turn" if entry["turn"] else "case",
        "expected_red_check": entry["expected_red_check"],
        "actual_reason": "自测红证",
        "script_sha256": "0" * 64,
        "recorded_at": "2099-01-01T00:00:00+08:00",
        "runs": [
            {"run_id": run_id, **({"superseded_reason": "早期草稿"} if run_id != canonical else {})}
            for run_id in runs
        ],
        "canonical_run": canonical,
    })
    (case_dir / "README.md").write_text("# 自测红证\n\n合成数据，跑完即删。\n", encoding="utf-8")
    return case_dir


def _expect_error(fn, *fragments: str) -> str:
    try:
        fn()
    except red_proof.RedProofError as exc:
        text = str(exc)
        for fragment in fragments:
            assert fragment in text, f"报错里没有 {fragment!r}：{text}"
        return text
    raise AssertionError("坏目录没有被拒绝")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="red-proof-selftest-") as tmp:
        root = Path(tmp) / "evidence"
        list_path = Path(tmp) / "expected.json"
        _write_json(list_path, ENTRIES)
        for entry in ENTRIES:
            _make_case(root, entry)

        # 0) 完整目录：过
        red_proof.check_evidence(root, list_path)
        print("完整目录：过")

        # 1) 缺 manifest → 拒，点名 case_id 与路径；补齐 → 过
        case_dir = root / "red-proof-stub" / "lib_mt_write_001__turn2"
        manifest = case_dir / "manifest.json"
        saved = manifest.read_text(encoding="utf-8")
        manifest.unlink()
        text = _expect_error(
            lambda: red_proof.check_evidence(root, list_path),
            "lib_mt_write_001", "manifest.json")
        print(f"缺 manifest：拒 -> {text}")
        manifest.write_text(saved, encoding="utf-8")
        red_proof.check_evidence(root, list_path)
        print("补齐 manifest：过")

        # 2) kind 与目录不符 → 拒
        body = json.loads(saved)
        _write_json(manifest, {**body, "kind": "real"})
        text = _expect_error(
            lambda: red_proof.check_evidence(root, list_path),
            "lib_mt_write_001", "red-proof-real")
        print(f"kind 与目录不符：拒 -> {text}")
        manifest.write_text(saved, encoding="utf-8")

        # 3) 顶层清单与红证目录数不等 → 拒
        other = root / "red-proof-stub" / "lib_mt_recall_001__turn2"
        moved = Path(tmp) / "saved-case"
        other.rename(moved)
        text = _expect_error(
            lambda: red_proof.check_manifest_count(list_path, root),
            "2 条", "1 个")
        print(f"顶层条数不等：拒 -> {text}")
        moved.rename(other)

        # 4) 白名单外的 check 名 → 拒（status 明确不收）
        bad_list = Path(tmp) / "bad-expected.json"
        _write_json(bad_list, [{**ENTRIES[0], "expected_red_check": "status"}])
        text = _expect_error(
            lambda: red_proof.check_whitelist(red_proof.load_expected(bad_list)),
            "status", "SEMANTIC_CHECKS")
        print(f"白名单外的 check：拒 -> {text}")

        # 5) 同一目录两份 run：非 canonical 带理由 → 过（条数仍按目录计，不按 run 计）；
        #    缺 superseded_reason → 拒
        extra = {"case_id": "lib_mt_authority_001", "turn": 1, "expected_red_check": "refusal"}
        multi_list = Path(tmp) / "with-authority.json"
        _write_json(multi_list, [*ENTRIES, extra])
        multi = _make_case(root, extra, runs=(RUN_ID, "20990101-0000-beef"), canonical=RUN_ID)
        red_proof.check_evidence(root, multi_list)
        assert len(red_proof.case_dirs(root)) == 3, len(red_proof.case_dirs(root))
        print("同一目录两份 run（非 canonical 带理由）：过，条数仍按目录计")
        body = json.loads((multi / "manifest.json").read_text(encoding="utf-8"))
        body["runs"][1].pop("superseded_reason")
        _write_json(multi / "manifest.json", body)
        text = _expect_error(
            lambda: red_proof.check_evidence(root, multi_list),
            "20990101-0000-beef", "superseded_reason")
        print(f"非 canonical run 缺理由：拒 -> {text}")
        shutil.rmtree(multi)
        red_proof.check_evidence(root, list_path)

        # 6) 路径与 manifest 不符 → 拒（路径本身也是声明）
        wrong = root / "red-proof-stub" / "lib_mt_write_001__turn2"
        renamed = wrong.with_name("lib_mt_write_001__turn3")
        wrong.rename(renamed)
        text = _expect_error(
            lambda: red_proof.check_evidence(root, list_path),
            "lib_mt_write_001__turn3", "不相等")
        print(f"路径与 manifest 不符：拒 -> {text}")
        renamed.rename(wrong)

        # 7) 目录超 5MB → 拒并列出最大目录
        blob = root / "red-proof-stub" / "lib_mt_write_001__turn2" / "blob.bin"
        blob.write_bytes(b"\0" * (6 * 1024 * 1024))
        text = _expect_error(
            lambda: red_proof.check_size(root),
            "超过 5MB", "lib_mt_write_001__turn2")
        print(f"目录超 5MB：拒 -> {text}")
        blob.unlink()

        red_proof.check_evidence(root, list_path)
        print("全部恢复后：过")
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
