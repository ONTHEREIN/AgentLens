"""T6 配对验证：三臂（基线 / 候选 / 无改动对照）同用例裁决。

输入三份 `audit.run_detail()` 形态的运行结果，对每条用例输出四类裁决之一：

- `fixed`       修复有效：基线 fail、候选 pass，且对照臂仍 fail；
- `fluctuated`  自然波动：候选相对基线的翻转，在无改动对照臂里同方向出现；
- `regressed`   新增回归：基线 pass、候选 fail，且对照臂仍 pass；
- `insufficient` 证据不足：缺臂、skip/blocked、用例未在三臂都出现、候选没有可判定的翻转。

**硬约束（与 `docs/T6-配对验证接口.md` 一致）：**

1. 三臂必须齐全。缺任一臂时本接口只产出 `insufficient`，绝不产出 `fixed`。
2. 同一份样本不得同时充当候选与对照的证据：三臂 `run_id` 必须互不相同，重复直接抛 `ValueError`。
3. 任一侧 `skip` / `blocked` → 该用例 `insufficient`（没测到不等于通过）。
4. 逐用例状态复用 `audit.compare_runs()`（内部即 `audit.gate()`），McNemar 直接取 gate 的 `mcnemar_p`，
   不另造一套统计。
"""

from __future__ import annotations

from typing import Any

from .audit import compare_runs

VERDICTS = ("fixed", "fluctuated", "regressed", "insufficient")

# 前端 #/defects 契约（web_demo/static/app.js VERDICTS）键名映射
FRONTEND_VERDICT_MAP: dict[str, str] = {
    "fixed": "fixed",
    "fluctuated": "fluctuation",
    "regressed": "regression",
    "insufficient": "inconclusive",
}


def map_verdict(verdict: str) -> str:
    """将 adjudicate() 的四类裁决映射为前端 #/defects 契约键名。"""
    if verdict not in FRONTEND_VERDICT_MAP:
        raise ValueError(f"未知裁决值：{verdict!r}")
    return FRONTEND_VERDICT_MAP[verdict]


def _rule_to_bool(rule: str | None) -> bool | None:
    if rule == "pass":
        return True
    if rule == "fail":
        return False
    return None


def _case_label(item: dict[str, Any]) -> str:
    case_id = str(item["case_id"])
    turn = int(item.get("turn") or 0)
    return f"{case_id}#turn{turn}" if turn else case_id


def to_defect_verification(
    paired_result: dict[str, Any],
    *,
    baseline_run: str | None,
    candidate_run: str | None,
    control_run: str | None,
    threshold: int | None = None,
) -> dict[str, Any]:
    """将 adjudicate() 结果转为前端 #/defects 的 verification 对象。

    字段严格对齐 `web_demo/static/app.js` 第 779–814 行：
    `baseline_run / candidate_run / control_run / per_case / regressions / n / threshold / verdict`。
    """
    verdicts = list(paired_result.get("verdicts") or [])
    missing_arms = list(paired_result.get("missing_arms") or [])

    per_case: list[dict[str, Any]] = []
    regressions: list[str] = []
    mapped_verdicts: list[str] = []
    complete_n = 0

    for item in verdicts:
        label = _case_label(item)
        b_ok = _rule_to_bool(item.get("baseline"))
        c_ok = _rule_to_bool(item.get("candidate"))
        t_ok = _rule_to_bool(item.get("control"))
        per_case.append({
            "case_id": label,
            "baseline": b_ok,
            "candidate": c_ok,
            "control": t_ok,
        })
        if isinstance(b_ok, bool) and isinstance(c_ok, bool) and isinstance(t_ok, bool):
            complete_n += 1
        mapped = map_verdict(str(item.get("verdict", "insufficient")))
        mapped_verdicts.append(mapped)
        if mapped == "regression":
            regressions.append(label)

    # 聚合裁决：缺臂 / 无有效样本 / 未达样本门槛 → 必判 inconclusive；
    # 否则优先级：regression > fixed > fluctuation > inconclusive。
    if missing_arms or complete_n == 0 or (threshold is not None and complete_n < threshold):
        overall = "inconclusive"
    elif "regression" in mapped_verdicts:
        overall = "regression"
    elif "fixed" in mapped_verdicts:
        overall = "fixed"
    elif "fluctuation" in mapped_verdicts:
        overall = "fluctuation"
    else:
        overall = "inconclusive"

    return {
        "baseline_run": baseline_run,
        "candidate_run": candidate_run,
        "control_run": control_run,
        "per_case": per_case,
        "regressions": regressions,
        "n": complete_n,
        "threshold": threshold,
        "verdict": overall,
    }


def _rows(arm: dict[str, Any] | None) -> list[dict[str, Any]]:
    return list((arm or {}).get("rows") or [])


def _index(arm: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    """(case_id, turn) → trace；同一键只认第一条（与 audit.gate 的 setdefault 口径一致）。"""
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for row in _rows(arm):
        trace = row["trace"]
        out.setdefault((trace["case_id"], trace.get("turn", 0)), trace)
    return out


def _run_ids(arm: dict[str, Any]) -> set[str]:
    return {t["run_id"] for t in _index(arm).values() if t.get("run_id")}


def _states(
    baseline: dict[str, Any], other: dict[str, Any]
) -> tuple[dict[tuple[str, int], str], dict[str, Any]]:
    """基线 → 某臂的逐用例 gate 状态；复用 compare_runs，不自己实现对齐。"""
    compared = compare_runs(baseline, other)
    gate = compared["gate"]
    return {(i["case_id"], i["turn"]): i["state"] for i in gate["items"]}, gate


def _classify(cs: str | None, ts: str | None) -> tuple[str, str]:
    """由「基线→候选」与「基线→对照」两个 gate 状态给出裁决与理由。"""
    if cs == "fixed" and ts in ("still_failing", "relayered"):
        return "fixed", "基线 fail → 候选 pass；对照臂仍 fail，排除自然波动"
    if cs == "fixed" and ts == "fixed":
        return "fluctuated", "候选 pass 的翻转在无改动对照臂同样出现，归因于自然波动"
    if cs == "regressed" and ts == "still_passing":
        return "regressed", "基线 pass → 候选 fail；对照臂仍 pass，判定为补丁引入的回归"
    if cs == "regressed" and ts == "regressed":
        return "fluctuated", "候选 fail 的翻转在无改动对照臂同样出现，归因于自然波动"
    if cs in ("still_failing", "relayered"):
        return "insufficient", "候选未相对基线翻转为 pass：没有修复证据"
    if cs == "still_passing":
        return "insufficient", "候选与基线均 pass：该用例不能证明修复"
    return "insufficient", f"状态不可判定（候选 {cs} / 对照 {ts}）"


def _item(
    case_id: str,
    turn: int,
    verdict: str,
    reason: str,
    baseline: str | None,
    candidate: str | None,
    control: str | None,
    cs: str | None,
    ts: str | None,
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "turn": turn,
        "verdict": verdict,
        "reason": reason,
        "baseline": baseline,
        "candidate": candidate,
        "control": control,
        "candidate_vs_baseline": cs,
        "control_vs_baseline": ts,
    }


def _result(
    verdicts: list[dict[str, Any]],
    missing_arms: list[str],
    run_ids: dict[str, list[str]],
    cand_gate: dict[str, Any] | None,
    ctrl_gate: dict[str, Any] | None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {v: sum(1 for i in verdicts if i["verdict"] == v) for v in VERDICTS}
    summary["p_candidate_vs_baseline"] = cand_gate["mcnemar_p"] if cand_gate else None
    summary["p_control_vs_baseline"] = ctrl_gate["mcnemar_p"] if ctrl_gate else None
    return {
        "verdicts": verdicts,
        "summary": summary,
        "missing_arms": missing_arms,
        "run_ids": run_ids,
    }


def adjudicate(
    baseline: dict[str, Any] | None,
    candidate: dict[str, Any] | None,
    control: dict[str, Any] | None,
    *,
    targets: list[str] | None = None,
) -> dict[str, Any]:
    """三臂配对裁决。

    baseline / candidate / control 为 `audit.run_detail()` 的返回值（或同形 dict），
    每臂含 `summary` 与 `rows`（row 至少带 `trace`）。`control=None` 表示缺臂。

    **缺任一臂时只产出 `insufficient`**（硬约束 1）；三臂 `run_id` 重复抛 `ValueError`（硬约束 2）。
    """
    arms: dict[str, dict[str, Any] | None] = {
        "baseline": baseline,
        "candidate": candidate,
        "control": control,
    }
    missing = [name for name, arm in arms.items() if not _rows(arm)]
    run_ids = {name: sorted(_run_ids(arm)) for name, arm in arms.items() if arm}

    present = [arm for arm in arms.values() if arm]
    keys = sorted(set().union(*(_index(arm) for arm in present))) if present else []
    if targets is not None:
        wanted = set(targets)
        keys = [key for key in keys if key[0] in wanted]

    if missing:
        return _result(
            [
                _item(case_id, turn, "insufficient",
                      f"缺少臂：{'、'.join(missing)}（三臂不齐只能判证据不足）",
                      None, None, None, None, None)
                for case_id, turn in keys
            ],
            missing, run_ids, None, None,
        )

    # 硬约束 2：同一份样本（同一 run_id）不得同时充当多个臂的证据
    seen: dict[str, str] = {}
    for name, arm in arms.items():
        assert arm is not None
        for run_id in _run_ids(arm):
            if run_id in seen:
                raise ValueError(
                    f"同一运行 {run_id!r} 同时出现在 {seen[run_id]} 与 {name}："
                    "同一份样本不得同时充当多个臂的证据"
                )
            seen[run_id] = name

    assert baseline is not None and candidate is not None and control is not None
    idx = {name: _index(arm) for name, arm in arms.items() if arm}
    cand_states, cand_gate = _states(baseline, candidate)
    ctrl_states, ctrl_gate = _states(baseline, control)

    verdicts: list[dict[str, Any]] = []
    for case_id, turn in keys:
        key = (case_id, turn)
        base_t = idx["baseline"].get(key)
        cand_t = idx["candidate"].get(key)
        ctrl_t = idx["control"].get(key)
        if not (base_t and cand_t and ctrl_t):
            which = [
                name for name, trace in
                (("baseline", base_t), ("candidate", cand_t), ("control", ctrl_t))
                if trace is None
            ]
            verdicts.append(_item(case_id, turn, "insufficient",
                                  f"用例没有在三臂都出现：缺 {which}", None, None, None, None, None))
            continue

        bv = base_t["verdict"]["rule"]
        cv = cand_t["verdict"]["rule"]
        tv = ctrl_t["verdict"]["rule"]
        if "skip" in (bv, cv, tv):
            verdicts.append(_item(case_id, turn, "insufficient",
                                  "存在 skip/blocked 的臂，没测到不等于通过", bv, cv, tv, None, None))
            continue

        cs, ts = cand_states.get(key), ctrl_states.get(key)
        if cs is None or ts is None:
            verdicts.append(_item(case_id, turn, "insufficient",
                                  "gate 未给出可对齐的状态（缺少可对齐的判定）", bv, cv, tv, cs, ts))
            continue

        verdict, reason = _classify(cs, ts)
        verdicts.append(_item(case_id, turn, verdict, reason, bv, cv, tv, cs, ts))

    return _result(verdicts, [], run_ids, cand_gate, ctrl_gate)
