"""CLI-level tests for scripts/check_kappa_queue.py.

The queue loader must refuse a queue file with a duplicated queue id instead
of silently taking the first match: a duplicate id would otherwise produce a
plausible hash chain from the wrong object.  Run with:

    python -m unittest discover -s tests -p 'test_check_kappa_queue.py' -v
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_kappa_queue.py"
QUEUE_ID = "q_test"


def trace_row(case_id: str) -> dict:
    return {
        "case_id": case_id,
        "answer": "测试回答",
        "spans": [],
        "status": "ok",
        "turn": 0,
    }


def write_fixture(tmp: Path, duplicate: bool) -> tuple[Path, Path, Path]:
    """Create a one-run/one-case fixture and return (queue, runs, bundle) paths."""
    runs = tmp / "results"
    run_dir = runs / "20260101-0000-0000"
    run_dir.mkdir(parents=True)
    row = trace_row("case_one")
    (run_dir / "traces.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")

    sys.path.insert(0, str(ROOT))
    from agentlens.audit import trace_key

    queue = {
        "id": QUEUE_ID,
        "name": "test queue",
        "blind": True,
        "rule": "test",
        "created_at": "2026-01-01T00:00:00",
        "items": [{"run_id": "20260101-0000-0000", "case_id": "case_one", "trace_key": trace_key(row)}],
    }
    queues = [queue, queue] if duplicate else [queue]
    queue_path = tmp / "queues.json"
    queue_path.write_text(json.dumps(queues, ensure_ascii=False), encoding="utf-8")
    return queue_path, runs, tmp / "bundle.jsonl"


def run_cli(mode: str, queue: Path, runs: Path, bundle: Path, report: Path, sealed: Path) -> subprocess.CompletedProcess:
    cmd = [
        sys.executable,
        str(SCRIPT),
        mode,
        "--queue", str(queue),
        "--queue-id", QUEUE_ID,
        "--runs", str(runs),
        "--bundle", str(bundle),
        "--report", str(report),
        "--sealed-ids", str(sealed),
    ]
    return subprocess.run(cmd, capture_output=True, text=True)


class DuplicateQueueIdTest(unittest.TestCase):
    def test_duplicate_id_fails_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            queue, runs, bundle = write_fixture(tmp, duplicate=True)
            proc = run_cli("verify", queue, runs, bundle, tmp / "r.json", tmp / "sealed.txt")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("got 2", proc.stderr)
            self.assertIn("expected exactly one queue", proc.stderr)

    def test_unique_id_builds_and_verifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            queue, runs, bundle = write_fixture(tmp, duplicate=False)
            build = run_cli("build", queue, runs, bundle, tmp / "r.json", tmp / "sealed.txt")
            self.assertEqual(build.returncode, 0, build.stderr)
            self.assertIn("bundle sha256 written:", build.stdout)

            verify = run_cli("verify", queue, runs, bundle, tmp / "r.json", tmp / "sealed.txt")
            self.assertEqual(verify.returncode, 0, verify.stderr)
            self.assertIn("bundle sha256 matches committed value:", verify.stdout)
            self.assertIn("self-verify: 1/1 passed", verify.stdout)


if __name__ == "__main__":
    unittest.main()
