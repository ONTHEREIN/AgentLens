"""results/ 目录扫描与失败清理的自测。

覆盖两条生产路径：
1. 打包脚本只把「目录且含 summary.json」当运行目录；results/ 里的诊断文件与空目录
   要点名报出，而不是让差集数量对不上。
2. runner 建目录后抛异常：空目录清理并记账；非空目录保留、stderr 点名且不记「清理」。

    .venv/bin/python scripts/results_selftest.py
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pack_submission  # noqa: E402
from agentlens import runner  # noqa: E402


class _BoomBeforeWrite:
    name = "selftest"
    model = "selftest@v0"

    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir

    def invoke_turns(self, case, *, run_id: str):
        raise RuntimeError("写到第一个文件之前失败")


class _BoomAfterWrite(_BoomBeforeWrite):
    def invoke_turns(self, case, *, run_id: str):
        (self.out_dir / run_id / "partial.txt").write_text("半成品", encoding="utf-8")
        raise RuntimeError("写出部分文件之后失败")


def _case() -> SimpleNamespace:
    return SimpleNamespace(id="selftest_case", expect=SimpleNamespace(turns=None))


def _log_state(results_dir: Path) -> tuple[int, list[str]]:
    log = results_dir / ".cleanup.log"
    assert log.is_file(), "清理日志未写出"
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# 累计 "), lines[0]
    total = int(lines[0].split()[2])
    return total, lines[1:]


def check_pack_scan(tmp: Path) -> None:
    results = tmp / "results"
    run = results / "20261215-0000-abcd"
    empty = results / "20261215-0000-empty"
    run.mkdir(parents=True)
    empty.mkdir()
    (run / "summary.json").write_text(json.dumps({"cases": []}), encoding="utf-8")
    diagnostic = results / "freeze-check.failed.json"
    diagnostic.write_text("{}", encoding="utf-8")

    before, _ = pack_submission._scan_results(results)
    assert before == {run}, before
    new, stray = pack_submission._new_runs(results, set())
    assert new == [run], new
    assert "freeze-check.failed.json（文件）" in stray, stray
    assert "20261215-0000-empty（目录，缺 summary.json）" in stray, stray
    print(f"  pack 扫描：运行目录 {len(new)} 个；点名 {stray}")


def check_runner_cleanup(tmp: Path) -> None:
    results = tmp / "results"
    results.mkdir(parents=True)

    stderr = io.StringIO()
    with redirect_stderr(stderr):
        try:
            runner.run([_case()], _BoomBeforeWrite(results), out_dir=results)
        except RuntimeError:
            pass
        else:
            raise AssertionError("预期异常没有抛出来")
    leftovers = [p for p in results.iterdir() if p.is_dir()]
    assert not leftovers, f"空目录未清理：{leftovers}"
    total, entries = _log_state(results)
    assert total == 1 and len(entries) == 1, (total, entries)
    assert "\t清理\t" in entries[0], entries[0]
    assert "BoomBeforeWrite" not in entries[0] and "RuntimeError" in entries[0], entries[0]
    print(f"  runner 空目录：已清理；日志累计 {total} 条：{entries[0]}")

    stderr = io.StringIO()
    with redirect_stderr(stderr):
        try:
            runner.run([_case()], _BoomAfterWrite(results), out_dir=results)
        except RuntimeError:
            pass
        else:
            raise AssertionError("预期异常没有抛出来")
    kept = [p for p in results.iterdir() if p.is_dir()]
    assert len(kept) == 1, f"非空目录应保留：{kept}"
    assert str(kept[0]) in stderr.getvalue(), stderr.getvalue()
    assert (kept[0] / "partial.txt").is_file()
    total, entries = _log_state(results)
    assert total == 2 and len(entries) == 2, (total, entries)
    assert not any("\t清理\t" in line and str(kept[0]) in line for line in entries), entries
    assert "\t保留非空目录\t" in entries[-1], entries[-1]
    print(f"  runner 半成品：保留 {kept[0]}；stderr 已点名；日志累计 {total} 条且无清理记录")


def check_log_truncation(tmp: Path) -> None:
    results = tmp / "results"
    results.mkdir(parents=True)
    old = [f"2026-01-01T00:00:00\t清理\t/x/old{i}\tRuntimeError\told{i}" for i in range(250)]
    (results / ".cleanup.log").write_text(
        "\n".join(["# 累计 250", *old]) + "\n", encoding="utf-8"
    )
    runner._log_cleanup(results, "清理", results / "new", RuntimeError("x"))
    total, entries = _log_state(results)
    assert total == 251, total
    assert len(entries) == 200, len(entries)
    dropped = 250 + 1 - len(entries)
    assert dropped == 51, dropped
    assert total == dropped + len(entries), (total, dropped, len(entries))
    assert "new" in entries[-1], entries[-1]
    assert "old0" not in "\n".join(entries), "截断后仍保留最旧条目"
    assert not (results / ".cleanup.log.tmp").exists(), "临时文件未 rename 掉"
    print(f"  清理日志轮转：正文 {len(entries)} 条，被轮转 {251 - len(entries)} 条，累计计数 {total}")


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        print("A. results/ 扫描")
        check_pack_scan(tmp / "pack")
        print("B. runner 异常路径")
        check_runner_cleanup(tmp / "runner")
        print("C. 清理日志截断")
        check_log_truncation(tmp / "log")
    print("通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
