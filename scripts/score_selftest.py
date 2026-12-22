"""通过率口径的跨路径等式自测：runner.metrics() vs audit.summarize()。

两条生产路径各算一遍（runner 从 Trace 对象、audit 从落盘后的 trace dict），
比较 `score` 与 `score_judged` 必须逐字段相等；再覆盖「全部未判定」与
「历史 summary 没有 score_judged」两种情况。输出是断言失败时的第一手现场。

    .venv/bin/python scripts/score_selftest.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentlens import audit, report  # noqa: E402
from agentlens.runner import RunResult  # noqa: E402
from agentlens.schema import Trace, Verdict  # noqa: E402


def _run(rules: list[str]) -> RunResult:
    pairs = []
    for index, rule in enumerate(rules):
        case = SimpleNamespace(id=f"selftest_{index:02d}")
        trace = Trace(
            run_id="selftest-run",
            case_id=case.id,
            adapter="selftest",
            model="selftest@v0",
            verdict=Verdict(rule=rule),  # type: ignore[arg-type]
        )
        pairs.append((case, trace))
    return RunResult(run_id="selftest-run", pairs=pairs)


def _roundtrip(result: RunResult) -> dict:
    traces = [trace.dump() for trace in result.traces]
    return audit.summarize("selftest-run", "2026-12-15T00:00:00", traces, source="selftest")


def _compare(label: str, a: dict, b: dict) -> bool:
    keys = ("total", "pass", "fail", "skip", "score", "score_judged")
    ok = all(a[k] == b[k] for k in keys)
    print(f"{label}")
    print(f"  runner.metrics()  " + " ".join(f"{k}={a[k]!r}" for k in keys))
    print(f"  audit.summarize() " + " ".join(f"{k}={b[k]!r}" for k in keys))
    print(f"  {'等式成立' if ok else '不一致！'}")
    return ok


def main() -> int:
    ok = True

    result = _run(["pass"] * 9 + ["fail"] * 2 + ["skip"] * 2)
    ok &= _compare("A. 9 通过 / 2 失败 / 2 跳过", result.metrics(), _roundtrip(result))
    value, sub = report._score_kpi(result.metrics(), False)
    print(f"  报告首页：可靠性分 {value} · {sub}")
    ok &= value == "81.8"

    skipped = _run(["skip"] * 3)
    ok &= _compare("B. 全部未判定", skipped.metrics(), _roundtrip(skipped))
    value, sub = report._score_kpi(skipped.metrics(), False)
    print(f"  报告首页：可靠性分 {value} · {sub}")
    ok &= value == "无已判定样本" and "跳过 3 条未计入" in sub

    legacy = {"pass": 9, "fail": 2, "skip": 2}  # 历史 summary 没有 score_judged
    value, sub = report._score_kpi(legacy, False)
    print(f"C. 历史 summary 现算：可靠性分 {value} · {sub}")
    ok &= value == "81.8"

    print("通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
