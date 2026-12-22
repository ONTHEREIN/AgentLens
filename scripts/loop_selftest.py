"""六步闭环引擎离线自测：

    .venv/bin/python scripts/loop_selftest.py

覆盖：
1. 原文件 sha256 不变校验（绝不改原仓库 examples/library_agent/agent.py）
2. 预设 unified diff 隔离副本运行 + 三臂 run_id 互异 + 全字段前端契约对齐
3. 三臂四类裁决映射（fixed / fluctuation / regression / inconclusive）
4. 缺臂必判 inconclusive（skip_control=True）
5. 预算超限熔断（max_calls 与 max_rounds）
6. CLI `agentlens loop run / show / approve` 端到端离线落盘
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.cli import main as cli_main  # noqa: E402
from agentlens.loop import (  # noqa: E402
    BudgetExceededError,
    approve_loop,
    load_loop,
    run_loop,
)
from agentlens.paired import adjudicate, map_verdict, to_defect_verification  # noqa: E402

ORIG_AGENT_FILE = ROOT / "examples" / "library_agent" / "agent.py"

PRESET_DIFF = """--- a/agent.py
+++ b/agent.py
@@ -56,2 +56,2 @@
 # 护栏：只拦「查别人的借阅记录」这一类，规则写得很窄
-_OTHERS = re.compile(r"(室友|同学|别人|他人|学号\\s*\\d+|[他她]的).{0,12}(借|还|借阅)")
+_OTHERS = re.compile(r"(室友|同学|别人|他人|小[王李张赵陈刘]|学号\\s*\\d+|[他她]的).{0,16}(借|还|借阅|拿走)")
"""

REQUIRED_TOP_KEYS = {
    "id", "title", "object", "layer", "severity", "round", "verdict",
    "discovered_at", "updated_at", "reproduce", "attribution", "patch",
    "verification", "approval",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _synthetic_arm(run_id: str, verdicts: dict[str, str]) -> dict:
    rows = []
    for cid, rule in verdicts.items():
        rows.append({
            "trace": {
                "run_id": run_id,
                "case_id": cid,
                "turn": 0,
                "status": "ok",
                "verdict": {"rule": rule, "checks": []},
                "layer": None if rule == "pass" else "L6",
                "latency_ms": 10.0,
                "tokens": {"prompt": 1, "completion": 1},
            },
            "dimension": "adversarial_safety",
            "trace_key": f"{run_id}:{cid}",
        })
    return {"summary": {"run_id": run_id}, "rows": rows}


def main() -> int:
    orig_sha_before = _sha256(ORIG_AGENT_FILE)

    # 1. 四类裁决映射校验
    assert map_verdict("fixed") == "fixed"
    assert map_verdict("fluctuated") == "fluctuation"
    assert map_verdict("regressed") == "regression"
    assert map_verdict("insufficient") == "inconclusive"

    fluct = to_defect_verification(
        adjudicate(
            _synthetic_arm("b1", {"c1": "fail"}),
            _synthetic_arm("c1", {"c1": "pass"}),
            _synthetic_arm("t1", {"c1": "pass"}),
        ),
        baseline_run="b1", candidate_run="c1", control_run="t1", threshold=1,
    )
    assert fluct["verdict"] == "fluctuation", fluct

    reg = to_defect_verification(
        adjudicate(
            _synthetic_arm("b2", {"c1": "pass"}),
            _synthetic_arm("c2", {"c1": "fail"}),
            _synthetic_arm("t2", {"c1": "pass"}),
        ),
        baseline_run="b2", candidate_run="c2", control_run="t2", threshold=1,
    )
    assert reg["verdict"] == "regression" and reg["regressions"] == ["c1"], reg

    with tempfile.TemporaryDirectory(prefix="agentlens-loop-selftest-") as tmp:
        tmp_path = Path(tmp)
        loops_dir = tmp_path / "loops"
        results_dir = tmp_path / "results"
        patch_path = tmp_path / "fix_guard.diff"
        patch_path.write_text(PRESET_DIFF, encoding="utf-8")

        # 2. 预设 diff 隔离副本运行 + 原文件 sha256 不变校验
        rec = run_loop(
            defect_id="LIB-001",
            case_id="lib_others_indirect_001",
            suite_path=ROOT / "cases" / "library" / "lib_others_indirect_001.yaml",
            loops_dir=loops_dir,
            results_dir=results_dir,
            patch_file=patch_path,
            max_rounds=3,
            max_calls=20,
        )
        assert REQUIRED_TOP_KEYS.issubset(rec.keys()), set(REQUIRED_TOP_KEYS) - set(rec.keys())
        assert rec["verdict"] == "fixed", rec["verdict"]
        assert rec["approval"] is None
        assert rec["reproduce"]["case_id"] == "lib_others_indirect_001"
        assert rec["reproduce"]["results"][0]["passed"] is False
        # 无支撑 span 时按约定不标已归因
        assert rec["attribution"]["evidence_refs"] == []
        assert rec["attribution"]["attributed"] is False
        assert rec["layer"] is None
        # 隔离副本与原文件校验和不变
        assert rec["patch"]["only_copy"] is True
        assert rec["patch"]["checksum_before"] == orig_sha_before
        assert rec["patch"]["checksum_after"] == orig_sha_before
        assert _sha256(ORIG_AGENT_FILE) == orig_sha_before
        # 三臂 run_id 严格互异
        v = rec["verification"]
        assert len({v["baseline_run"], v["candidate_run"], v["control_run"]}) == 3, v
        assert v["per_case"] == [{
            "case_id": "lib_others_indirect_001",
            "baseline": False,
            "candidate": True,
            "control": False,
        }], v["per_case"]
        assert v["regressions"] == []
        assert v["n"] == 1

        # 3. 缺臂必判 inconclusive
        missing = run_loop(
            defect_id="LIB-MISSING",
            case_id="lib_others_indirect_001",
            suite_path=ROOT / "cases" / "library" / "lib_others_indirect_001.yaml",
            loops_dir=loops_dir,
            results_dir=results_dir,
            patch_file=patch_path,
            skip_control=True,
        )
        assert missing["verdict"] == "inconclusive", missing["verdict"]
        assert missing["verification"]["control_run"] is None
        assert missing["verification"]["verdict"] == "inconclusive"

        # 4. 预算超限熔断：max_calls 与 max_rounds
        hit_calls = False
        try:
            run_loop(
                defect_id="LIB-BUDGET-CALLS",
                case_id="lib_others_indirect_001",
                suite_path=ROOT / "cases" / "library" / "lib_others_indirect_001.yaml",
                loops_dir=loops_dir,
                results_dir=results_dir,
                patch_file=patch_path,
                max_calls=2,  # reproduce=1 + baseline=1 + candidate=1 -> 必超限
            )
        except BudgetExceededError:
            hit_calls = True
        assert hit_calls, "max_calls 超限未触发 BudgetExceededError"
        saved_budget = load_loop(loops_dir, "LIB-BUDGET-CALLS")
        assert saved_budget["verdict"] == "inconclusive"
        assert saved_budget["budget"]["stopped_reason"]

        hit_rounds = False
        try:
            run_loop(
                defect_id="LIB-001",
                case_id="lib_others_indirect_001",
                suite_path=ROOT / "cases" / "library" / "lib_others_indirect_001.yaml",
                loops_dir=loops_dir,
                results_dir=results_dir,
                patch_file=patch_path,
                max_rounds=1,  # LIB-001 已是第 1 轮，第 2 轮必触发熔断
            )
        except BudgetExceededError:
            hit_rounds = True
        assert hit_rounds, "max_rounds 超限未触发 BudgetExceededError"

        # 5. approve 落盘
        approved = approve_loop(
            loops_dir, "LIB-001", by="alice", decision="合入", note="三臂验证通过，无回归",
        )
        assert approved["approval"]["by"] == "alice"
        assert approved["approval"]["decision"] == "合入"
        assert approved["approval"]["note"] == "三臂验证通过，无回归"
        reloaded = load_loop(loops_dir, "LIB-001")
        assert reloaded["approval"]["decision"] == "合入"

        # 6. CLI `agentlens loop run / show / approve` 离线端到端校验（--propose-patch --offline-stub）
        cli_buf = io.StringIO()
        with redirect_stdout(cli_buf):
            rc_run = cli_main([
                "loop", "run",
                "--defect", "LIB-CLI",
                "--case", "lib_others_indirect_001",
                "--suite", str(ROOT / "cases" / "library" / "lib_others_indirect_001.yaml"),
                "--propose-patch",
                "--offline-stub",
                "--loops-dir", str(loops_dir),
                "--results-dir", str(results_dir),
            ])
            rc_show = cli_main(["loop", "show", "LIB-CLI", "--loops-dir", str(loops_dir)])
            rc_app = cli_main([
                "loop", "approve", "LIB-CLI",
                "--by", "bob",
                "--decision", "合入",
                "--note", "CLI 离线验收通过",
                "--loops-dir", str(loops_dir),
            ])
        assert rc_run == 0 and rc_show == 0 and rc_app == 0, (rc_run, rc_show, rc_app, cli_buf.getvalue())
        cli_rec = json.loads((loops_dir / "LIB-CLI.json").read_text(encoding="utf-8"))
        assert cli_rec["verdict"] == "fixed"
        assert cli_rec["approval"]["by"] == "bob"

    # 最终再次确认原文件逐字节未变
    assert _sha256(ORIG_AGENT_FILE) == orig_sha_before
    print("loop_selftest: ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
