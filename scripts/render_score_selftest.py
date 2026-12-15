"""终端摘要与 HTML 首页的已判定口径必须一致（同一个 run，不相等即红）。

    .venv/bin/python scripts/render_score_selftest.py
"""

from __future__ import annotations

import io
import re
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rich.console import Console  # noqa: E402

from agentlens import report  # noqa: E402
from agentlens.render import print_summary  # noqa: E402
from agentlens.schema import Trace, Verdict  # noqa: E402

JUDGED = re.compile(r"已判定 (\d+) / (\d+) · 跳过 (\d+) 条未计入")


def _pairs(rules: list[str]):
    pairs = []
    for index, rule in enumerate(rules):
        case = SimpleNamespace(id=f"sc_{index:02d}", dimension="functional_accuracy", inject=None)
        trace = Trace(run_id="r", case_id=case.id, adapter="selfcheck", verdict=Verdict(rule=rule))
        pairs.append((case, trace))
    return pairs


def _terminal(rules: list[str]) -> str:
    stream = io.StringIO()
    console = Console(file=stream, force_terminal=False, width=200)
    print_summary(console, _pairs(rules), "render-selftest")
    return stream.getvalue()


def _summary(rules: list[str]) -> dict:
    return {"pass": rules.count("pass"), "fail": rules.count("fail"), "skip": rules.count("skip")}


def main() -> int:
    ok = True
    for label, rules in (
        ("有跳过", ["pass"] * 9 + ["fail"] * 2 + ["skip"] * 2),
        ("无跳过", ["pass"] * 9 + ["fail"] * 2),
        ("全跳过", ["skip"] * 3),
    ):
        text = _terminal(rules)
        match = JUDGED.search(text)
        value, sub = report._score_kpi(_summary(rules), False)
        sub_match = JUDGED.search(sub)
        same = (match is None and sub_match is None) or bool(
            match and sub_match and match.groups() == sub_match.groups())
        score_ok = f"可靠性分 {value}" in text or value == "无已判定样本"
        print(f"{label}：终端「{match.group(0) if match else '已判定通过 / 已判定'}」"
              f" HTML「{sub}」 -> {'一致' if same else '不一致'}")
        ok &= same and score_ok
    print("通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
