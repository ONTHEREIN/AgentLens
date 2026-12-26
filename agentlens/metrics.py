"""通过率口径的唯一实现：runner 与 audit 都调这里，避免两处各算一套数字。

- `score` 保持历史口径：`passed / total`，分母含 skip（旧 summary 不重写）。
- `score_judged` 是派生指标：`passed / (passed + failed)`，只算真正判过的条目；
  分母为 0 时给 `None`，不拿 100% 或 0 充数。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, TypedDict


class Scores(TypedDict):
    score: float
    score_judged: float | None


def score_metrics(passed: int, failed: int, skip: int) -> Scores:
    total = passed + failed + skip
    judged = passed + failed
    return {
        "score": round(passed / total * 100, 1) if total else 0.0,
        "score_judged": round(passed / judged * 100, 1) if judged else None,
    }


def health_breakdown(traces: Iterable[Any]) -> dict[str, int]:
    """聚合一组 trace 的四态体检计数：{pass, warn, fail, skip}。"""
    counts = {"pass": 0, "warn": 0, "fail": 0, "skip": 0}
    for trace in traces:
        meta = getattr(trace, "meta", None) or {}
        hs = meta.get("health_status") if isinstance(meta, dict) else None
        if hs in counts:
            counts[hs] += 1
            continue
        verdict = getattr(trace, "verdict", None)
        rule = getattr(verdict, "rule", None)
        if rule in ("pass", "fail", "skip"):
            counts[rule] += 1
        else:
            counts["skip"] += 1
    return counts
