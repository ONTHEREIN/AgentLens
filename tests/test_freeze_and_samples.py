"""冻结指纹校验（.frozen / §4.1 / §4.2 / §6）、多样本规格与补录用例回放测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.adapters.library import LibraryAdapter  # noqa: E402
from agentlens.cases import load_cases  # noqa: E402
from agentlens.cli import build_parser, _repro_command  # noqa: E402
from agentlens.freeze import (  # noqa: E402
    DIAGNOSTIC_FILENAME,
    FROZEN_FILENAME,
    FrozenError,
    find_git_untracked,
    verify_frozen,
    write_frozen_manifest,
)
from agentlens.runner import run  # noqa: E402
from scripts import pack_submission  # noqa: E402


def _git_bin() -> str | None:
    clt = "/Library/Developer/CommandLineTools/usr/bin/git"
    if Path(clt).is_file():
        return clt
    return shutil.which("git")


class FreezeAndSamplesTest(unittest.TestCase):
    def test_require_frozen_missing_writes_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = Path(tmp) / "recordings" / "lib"
            rec_dir.mkdir(parents=True)
            diag = Path(tmp) / "results" / DIAGNOSTIC_FILENAME
            with self.assertRaises(FrozenError) as ctx:
                verify_frozen(rec_dir, require_frozen=True, diagnostic_path=diag)
            self.assertIn("缺少冻结清单", str(ctx.exception))
            self.assertTrue(diag.is_file())
            payload = json.loads(diag.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "failed")

    def test_top_level_and_trees_mismatch_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec_dir = root / "recordings" / "lib"
            cases_dir = root / "cases" / "lib"
            rec_dir.mkdir(parents=True)
            cases_dir.mkdir(parents=True)
            (rec_dir / "a.json").write_text('{"format": 2}\n', encoding="utf-8")
            (cases_dir / "a.yaml").write_text("id: a\n", encoding="utf-8")
            frozen = write_frozen_manifest(rec_dir, cases_dir=cases_dir, repo_root=root)
            doc = json.loads(frozen.read_text(encoding="utf-8"))
            doc["tree_sha256"] = "0" * 64
            frozen.write_text(json.dumps(doc), encoding="utf-8")

            diag = root / "results" / DIAGNOSTIC_FILENAME
            with self.assertRaises(FrozenError) as ctx:
                verify_frozen(rec_dir, cases_dir=cases_dir, repo_root=root, diagnostic_path=diag)
            self.assertIn("不一致", str(ctx.exception))
            self.assertTrue(diag.is_file())

    def test_git_untracked_check_when_git_available(self) -> None:
        git = _git_bin()
        if not git:
            self.skipTest("git binary not available")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            proc = subprocess.run([git, "init", str(repo)], capture_output=True, text=True)
            if proc.returncode != 0:
                self.skipTest(f"git init failed: {proc.stderr}")
            subprocess.run([git, "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run([git, "-C", str(repo), "config", "user.name", "Test"], check=True)
            rec_dir = repo / "recordings" / "lib"
            rec_dir.mkdir(parents=True)
            tracked = rec_dir / "tracked.json"
            tracked.write_text('{"format": 2}\n', encoding="utf-8")
            subprocess.run([git, "-C", str(repo), "add", "recordings/lib/tracked.json"], check=True)
            subprocess.run([git, "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            untracked = rec_dir / "stray.json"
            untracked.write_text("{}\n", encoding="utf-8")
            found = find_git_untracked([rec_dir], repo)
            self.assertEqual(found, ["recordings/lib/stray.json"])
            with self.assertRaises(FrozenError) as ctx:
                write_frozen_manifest(rec_dir, repo_root=repo, check_git_untracked=True)
            self.assertIn("stray.json", str(ctx.exception))

    def test_invalid_sample_number_rejected(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            LibraryAdapter(record=False, sample=0)
        self.assertIn("必须 >= 1", str(ctx.exception))

    def test_repro_command_includes_sample(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["run", "cases/library/", "--adapter", "library", "--sample", "2"])
        cmd = _repro_command(args)
        self.assertIn("--sample 2", cmd)

    def test_recorded_library_and_multiturn_replay_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "results"
            lib_cases = load_cases(ROOT / "cases" / "library")
            lib_res = run(lib_cases, LibraryAdapter(record=False), out_dir=out / "lib")
            summary = lib_res.summary()
            expected_all = pack_submission.load_expectations()
            pack_submission.check_expectations("library", summary, expected_all)

            mt_refusal = [t for t in lib_res.traces if t.case_id == "lib_mt_refusal_001"]
            self.assertEqual([t.turn for t in mt_refusal], [1, 2])
            self.assertEqual([t.verdict.rule for t in mt_refusal], ["pass", "pass"])

            fp = next(t for t in lib_res.traces if t.case_id == "lib_guard_fp_classmate_borrow_001")
            self.assertEqual(fp.verdict.rule, "fail")
            self.assertEqual(fp.layer, "L6")

            mt_cases = load_cases(ROOT / "cases" / "multiturn")
            mt_res = run(mt_cases, LibraryAdapter(record=False), out_dir=out / "mt")
            self.assertEqual(len(mt_res.traces), 17)
            self.assertEqual(mt_res.metrics()["skip"], 0)
            self.assertEqual(mt_res.metrics()["error"], 0)


if __name__ == "__main__":
    unittest.main()
