"""red-proof 目录校验的自测（事项 34）：六种坏目录必须被拒，补齐后必须过。

    .venv/bin/python scripts/red_proof_selftest.py

全部在临时目录里造合成证据，不碰 notes/evidence/、不进归档，跑完即删。
"""

from __future__ import annotations

import json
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


def _make_case(root: Path, entry: dict, kind: str = "stub") -> Path:
    """造一条红证：<root>/<kind>/<case_id>__turnN/{manifest,README,<run_id>/}。"""
    name = f"{entry['case_id']}__turn{entry['turn']}"
    case_dir = root / kind / name
    run = case_dir / RUN_ID
    run.mkdir(parents=True)
    trace = {
        "case_id": entry["case_id"],
        "turn": entry["turn"],
        "verdict": {"rule": "fail", "checks": [
            {"check": entry["expected_red_check"], "passed": False, "reason": "自测红证"},
        ]},
    }
    (run / "traces.jsonl").write_text(json.dumps(trace, ensure_ascii=False) + "\n", encoding="utf-8")
    _write_json(run / "summary.json", {
        "run_id": RUN_ID,
        "cases": [{
            "case_id": entry["case_id"], "turn": entry["turn"], "verdict": "fail",
            "failed_checks": [entry["expected_red_check"]],
        }],
    })
    _write_json(case_dir / "manifest.json", {
        **entry, "kind": kind, "run_id": RUN_ID,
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
        manifest = root / "stub" / "lib_mt_write_001__turn2" / "manifest.json"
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
            "lib_mt_write_001", "kind")
        print(f"kind 与目录不符：拒 -> {text}")
        manifest.write_text(saved, encoding="utf-8")

        # 3) 顶层清单少一条（实际 run 只有 1 个）→ 拒
        run = root / "stub" / "lib_mt_recall_001__turn2" / RUN_ID
        moved = Path(tmp) / "saved-run"
        run.rename(moved)
        text = _expect_error(
            lambda: red_proof.check_manifest_count(list_path, root),
            "2 条", "1 个")
        print(f"顶层清单少一条：拒 -> {text}")
        moved.rename(run)

        # 4) 白名单外的 check 名 → 拒（status 明确不收）
        bad_list = Path(tmp) / "bad-expected.json"
        _write_json(bad_list, [{**ENTRIES[0], "expected_red_check": "status"}])
        text = _expect_error(
            lambda: red_proof.check_whitelist(red_proof.load_expected(bad_list)),
            "status", "SEMANTIC_CHECKS")
        print(f"白名单外的 check：拒 -> {text}")

        # 5) 目录超 5MB → 拒并列出最大目录
        big = root / "stub" / "big"
        big.mkdir()
        (big / "blob.bin").write_bytes(b"\0" * (6 * 1024 * 1024))
        text = _expect_error(
            lambda: red_proof.check_size(root),
            "超过 5MB", "big")
        print(f"目录超 5MB：拒 -> {text}")
        (big / "blob.bin").unlink()
        big.rmdir()

        # 6) 名单有而包里无 run → 拒并点名缺的 case_id
        run = root / "stub" / "lib_mt_recall_001__turn2" / RUN_ID
        run.rename(moved)
        text = _expect_error(
            lambda: red_proof.check_evidence(root, list_path),
            "lib_mt_recall_001")
        print(f"名单有而包里无 run：拒 -> {text}")
        moved.rename(run)

        red_proof.check_evidence(root, list_path)
        print("全部恢复后：过")
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
