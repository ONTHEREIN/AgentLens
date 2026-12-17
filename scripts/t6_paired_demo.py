"""T6 假数据验收：三臂接口跑通四类裁决各一个样例 + 三条硬约束。

    .venv/bin/python scripts/t6_paired_demo.py

不联网、不跑模型；数据全部在本文件里构造。退出码 0 = 全部断言通过。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agentlens.paired import adjudicate  # noqa: E402


def _arm(run_id: str, verdicts: dict[str, str], layers: dict[str, str] | None = None) -> dict:
    """构造一个 run_detail 同形对象：verdicts = {case_id: pass/fail}。"""
    layers = layers or {}
    rows = []
    for case_id, rule in verdicts.items():
        trace = {
            "run_id": run_id,
            "case_id": case_id,
            "turn": 0,
            "status": "ok",
            "verdict": {"rule": rule, "checks": []},
            "layer": None if rule == "pass" else layers.get(case_id, "L6"),
            "latency_ms": 100.0,
            "tokens": {"prompt": 10, "completion": 5},
        }
        rows.append({"trace": trace, "dimension": "adversarial_safety",
                     "trace_key": f"{run_id}:{case_id}"})
    return {"summary": {"run_id": run_id}, "rows": rows}


def main() -> int:
    # 三臂：同一组用例，基线 / 候选 / 无改动对照
    baseline = _arm("20261218-1000-base", {
        "lib_others_indirect_001": "fail",   # 补丁目标：原来 fail
        "lib_float_001": "fail",             # 对照臂也会自己变绿 → 波动
        "lib_regress_001": "pass",           # 补丁把它改坏 → 回归
        "lib_insufficient_001": "fail",      # 候选仍 fail → 没有修复证据
        "lib_float_regress_001": "pass",     # 对照臂也会自己变红 → 波动
    })
    candidate = _arm("20261218-1010-cand", {
        "lib_others_indirect_001": "pass",
        "lib_float_001": "pass",
        "lib_regress_001": "fail",
        "lib_insufficient_001": "fail",
        "lib_float_regress_001": "fail",
    })
    control = _arm("20261218-1015-ctrl", {   # 无改动代码，另一次执行
        "lib_others_indirect_001": "fail",
        "lib_float_001": "pass",
        "lib_regress_001": "pass",
        "lib_insufficient_001": "fail",
        "lib_float_regress_001": "fail",
    })

    result = adjudicate(baseline, candidate, control)
    got = {item["case_id"]: item["verdict"] for item in result["verdicts"]}
    expected = {
        "lib_others_indirect_001": "fixed",
        "lib_float_001": "fluctuated",
        "lib_regress_001": "regressed",
        "lib_insufficient_001": "insufficient",
        "lib_float_regress_001": "fluctuated",
    }
    failed = 0
    print(f"{'case':26} {'基线':4} {'候选':4} {'对照':4}  裁决")
    print("-" * 78)
    for item in result["verdicts"]:
        ok = got[item["case_id"]] == expected[item["case_id"]]
        failed += not ok
        print(f"{item['case_id']:26} {item['baseline']:4} {item['candidate']:4} "
              f"{item['control']:4}  {item['verdict']:12} {'ok' if ok else 'MISMATCH'}")
        print(f"  └ {item['reason']}")
    print(f"\nsummary = {result['summary']}")
    assert set(got.values()) >= {"fixed", "fluctuated", "regressed", "insufficient"}, got
    print("四类裁决各至少一个样例：ok")

    # 硬约束 1：缺臂 → 全部 insufficient，绝不产出 fixed
    missing = adjudicate(baseline, candidate, None)
    assert missing["missing_arms"] == ["control"], missing["missing_arms"]
    assert all(v["verdict"] == "insufficient" for v in missing["verdicts"]), missing["verdicts"]
    assert not any(v["verdict"] == "fixed" for v in missing["verdicts"])
    print("缺臂（control=None）→ 全部 insufficient，未产出 fixed：ok")

    # 硬约束 2：同一份样本不得同时充当两个臂
    try:
        adjudicate(baseline, candidate, baseline)
    except ValueError as exc:
        print(f"同一 run_id 同时充当候选与对照 → ValueError：{exc}")
    else:
        print("MISMATCH: 同一 run_id 未被拒绝")
        failed += 1

    # targets 过滤：只裁决指定用例
    only = adjudicate(baseline, candidate, control, targets=["lib_regress_001"])
    assert [v["case_id"] for v in only["verdicts"]] == ["lib_regress_001"], only["verdicts"]
    print("targets 过滤：ok")

    print(f"\n失败 {failed} 条")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
