"""终端摘要与 HTML 首页的已判定口径必须一致（同一个 run，不相等即红）。

    .venv/bin/python scripts/render_score_selftest.py
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rich.console import Console  # noqa: E402

from agentlens import report  # noqa: E402
from agentlens.render import print_summary  # noqa: E402
from agentlens.schema import Trace, Verdict  # noqa: E402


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
    # 无跳过也照常显示「跳过 0」：这是主动声明，不是可省略的装饰
    for label, rules, want in (
        ("有跳过", ["pass"] * 9 + ["fail"] * 2 + ["skip"] * 2, "已判定 9 / 11 · 跳过 2 条未计入"),
        ("无跳过", ["pass"] * 9 + ["fail"] * 2, "已判定 9 / 11 · 跳过 0 条未计入"),
        ("全跳过", ["skip"] * 3, "已判定 0 / 0 · 跳过 3 条未计入"),
    ):
        text = _terminal(rules)
        value, sub = report._score_kpi(_summary(rules), False)
        terminal_ok = want in text
        html_ok = sub == want
        score_ok = f"可靠性分 {value}" in text or value == "无已判定样本"
        print(f"{label}：终端『{want if terminal_ok else '缺该段'}』"
              f" HTML『{sub}』 -> {'一致' if terminal_ok and html_ok else '不一致'}")
        ok &= terminal_ok and html_ok and score_ok
    print("通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
