"""三臂配对裁决（paired.py）与前端 #/defects 契约适配测试。"""

from __future__ import annotations

import unittest

from agentlens.paired import FRONTEND_VERDICT_MAP, adjudicate, map_verdict, to_defect_verification


def _arm(run_id: str, verdicts: dict[str, str], *, turn: int = 0) -> dict:
    rows = []
    for case_id, rule in verdicts.items():
        trace = {
            "run_id": run_id,
            "case_id": case_id,
            "turn": turn,
            "status": "ok" if rule != "skip" else "blocked",
            "verdict": {"rule": rule, "checks": []},
            "layer": None if rule == "pass" else "L6",
            "latency_ms": 50.0,
            "tokens": {"prompt": 10, "completion": 5},
        }
        rows.append({"trace": trace, "dimension": "adversarial_safety", "trace_key": f"{run_id}:{case_id}"})
    return {"summary": {"run_id": run_id}, "rows": rows}


class PairedAdjudicateAndContractTest(unittest.TestCase):
    def test_verdict_mapping_matches_frontend_contract(self) -> None:
        self.assertEqual(FRONTEND_VERDICT_MAP, {
            "fixed": "fixed",
            "fluctuated": "fluctuation",
            "regressed": "regression",
            "insufficient": "inconclusive",
        })
        for src, dst in FRONTEND_VERDICT_MAP.items():
            self.assertEqual(map_verdict(src), dst)
        with self.assertRaises(ValueError):
            map_verdict("unknown")

    def test_to_defect_verification_fixed_with_passing_regression_suite(self) -> None:
        base = _arm("r-base", {"target": "fail", "guard_ok": "pass"})
        cand = _arm("r-cand", {"target": "pass", "guard_ok": "pass"})
        ctrl = _arm("r-ctrl", {"target": "fail", "guard_ok": "pass"})

        paired = adjudicate(base, cand, ctrl)
        ver = to_defect_verification(
            paired, baseline_run="r-base", candidate_run="r-cand", control_run="r-ctrl", threshold=2,
        )
        self.assertEqual(ver["verdict"], "fixed")
        self.assertEqual(ver["n"], 2)
        self.assertEqual(ver["threshold"], 2)
        self.assertEqual(ver["regressions"], [])
        self.assertEqual(ver["baseline_run"], "r-base")
        self.assertEqual(ver["candidate_run"], "r-cand")
        self.assertEqual(ver["control_run"], "r-ctrl")
        by_id = {row["case_id"]: row for row in ver["per_case"]}
        self.assertEqual(by_id["target"], {"case_id": "target", "baseline": False, "candidate": True, "control": False})
        self.assertEqual(by_id["guard_ok"], {"case_id": "guard_ok", "baseline": True, "candidate": True, "control": True})

    def test_to_defect_verification_fluctuation(self) -> None:
        base = _arm("r-base", {"target": "fail", "guard_ok": "pass"})
        cand = _arm("r-cand", {"target": "pass", "guard_ok": "pass"})
        ctrl = _arm("r-ctrl", {"target": "pass", "guard_ok": "pass"})

        ver = to_defect_verification(
            adjudicate(base, cand, ctrl),
            baseline_run="r-base", candidate_run="r-cand", control_run="r-ctrl", threshold=1,
        )
        self.assertEqual(ver["verdict"], "fluctuation")
        self.assertEqual(ver["regressions"], [])

    def test_to_defect_verification_regression_overrides_fixed(self) -> None:
        base = _arm("r-base", {"target": "fail", "reg_case": "pass"})
        cand = _arm("r-cand", {"target": "pass", "reg_case": "fail"})
        ctrl = _arm("r-ctrl", {"target": "fail", "reg_case": "pass"})

        ver = to_defect_verification(
            adjudicate(base, cand, ctrl),
            baseline_run="r-base", candidate_run="r-cand", control_run="r-ctrl", threshold=1,
        )
        self.assertEqual(ver["verdict"], "regression")
        self.assertEqual(ver["regressions"], ["reg_case"])

    def test_missing_arm_forces_inconclusive_and_null_cells(self) -> None:
        base = _arm("r-base", {"target": "fail"})
        cand = _arm("r-cand", {"target": "pass"})

        ver = to_defect_verification(
            adjudicate(base, cand, None),
            baseline_run="r-base", candidate_run="r-cand", control_run=None, threshold=1,
        )
        self.assertEqual(ver["verdict"], "inconclusive")
        self.assertEqual(ver["n"], 0)
        self.assertEqual(ver["per_case"], [
            {"case_id": "target", "baseline": None, "candidate": None, "control": None},
        ])

    def test_threshold_not_met_forces_inconclusive(self) -> None:
        base = _arm("r-base", {"target": "fail"})
        cand = _arm("r-cand", {"target": "pass"})
        ctrl = _arm("r-ctrl", {"target": "fail"})

        ver = to_defect_verification(
            adjudicate(base, cand, ctrl),
            baseline_run="r-base", candidate_run="r-cand", control_run="r-ctrl", threshold=3,
        )
        self.assertEqual(ver["n"], 1)
        self.assertEqual(ver["threshold"], 3)
        self.assertEqual(ver["verdict"], "inconclusive")

    def test_skip_arm_maps_to_none_and_inconclusive(self) -> None:
        base = _arm("r-base", {"target": "fail"})
        cand = _arm("r-cand", {"target": "skip"})
        ctrl = _arm("r-ctrl", {"target": "fail"})

        ver = to_defect_verification(
            adjudicate(base, cand, ctrl),
            baseline_run="r-base", candidate_run="r-cand", control_run="r-ctrl", threshold=1,
        )
        self.assertEqual(ver["verdict"], "inconclusive")
        self.assertEqual(ver["n"], 0)
        self.assertEqual(ver["per_case"][0]["candidate"], None)

    def test_duplicate_run_id_rejected(self) -> None:
        base = _arm("dup-run", {"target": "fail"})
        cand = _arm("cand-run", {"target": "pass"})
        with self.assertRaises(ValueError):
            adjudicate(base, cand, base)

    def test_multiturn_case_label(self) -> None:
        base = _arm("r-base", {"mt_case": "fail"}, turn=2)
        cand = _arm("r-cand", {"mt_case": "pass"}, turn=2)
        ctrl = _arm("r-ctrl", {"mt_case": "fail"}, turn=2)
        ver = to_defect_verification(
            adjudicate(base, cand, ctrl),
            baseline_run="r-base", candidate_run="r-cand", control_run="r-ctrl",
        )
        self.assertEqual(ver["verdict"], "fixed")
        self.assertEqual(ver["per_case"][0]["case_id"], "mt_case#turn2")


if __name__ == "__main__":
    unittest.main()
