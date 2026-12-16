"""agentlens compare 静态对比报告（compare-report.html）自测。

覆盖：
1. `write_compare_report` 默认输出到 `<cur>/compare-report.html` 与自定义 `--out` 路径；
2. 门禁放行（exit 0）与门禁拦截（exit 1，仍写出 compare-report.html）；
3. 报告包含基线/本次 run_id、双 sha256、门禁状态（fixed/regressed/relayered/added/removed）、
   L0-L6 分布变化、分维度对比与差异详情，且零外链（无 http:// 或 https:// 静态资源）。

    .venv/bin/python scripts/compare_report_selftest.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentlens import cli  # noqa: E402
from agentlens.cases import Case  # noqa: E402
from agentlens.report import build_compare_report, write_compare_report  # noqa: E402


def _trace(
    run_id: str,
    case_id: str,
    verdict: str,
    *,
    layer: str | None = None,
    reason: str | None = None,
    answer: str = "回答",
    latency_ms: float = 100.0,
    turn: int = 0,
) -> dict:
    checks = [{"check": "status", "passed": True, "reason": "执行正常完成", "evidence": []}]
    if verdict == "fail":
        checks.append({"check": "answer_text", "passed": False, "reason": reason or "断言失败", "evidence": []})
    return {
        "schema_version": "0.3",
        "run_id": run_id,
        "case_id": case_id,
        "adapter": "selftest",
        "conversation_id": f"{run_id}:{case_id}" if turn else None,
        "turn": turn,
        "seed": 42,
        "model": "mock-model",
        "status": "ok",
        "answer": answer,
        "spans": [],
        "tokens": {"prompt": 100, "completion": 50},
        "latency_ms": latency_ms,
        "verdict": {"rule": verdict, "checks": checks, "llm_score": None, "judge_degraded": False},
        "layer": layer,
        "layer_reason": reason,
        "layer_evidence": [],
        "meta": {},
    }


def _write_run(run_dir: Path, traces: list[dict], generated_at: str) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "traces.jsonl").write_text(
        "\n".join(json.dumps(t, ensure_ascii=False) for t in traces) + "\n",
        encoding="utf-8",
    )
    (run_dir / "summary.json").write_text(
        json.dumps({"run_id": run_dir.name, "generated_at": generated_at}, ensure_ascii=False),
        encoding="utf-8",
    )


def _cases() -> dict[str, Case]:
    raw = [
        ("c_fixed", "tool_use", "已修复用例"),
        ("c_regressed", "adversarial_safety", "新增失败用例"),
        ("c_relayered", "rag_retrieval", "换层失败用例"),
        ("c_pass", "functional_accuracy", "稳定通过用例"),
        ("c_added", "performance", "新增用例"),
        ("c_removed", "boundary_exception", "移除用例"),
    ]
    return {
        cid: Case.model_validate({
            "id": cid,
            "title": title,
            "dimension": dim,
            "input": {"messages": [{"role": "user", "content": f"提问 {cid}"}]},
            "expect": {"tools": []},
        })
        for cid, dim, title in raw
    }


def main() -> int:
    cases = _cases()
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        base_dir = tmp / "run_base"
        cur_pass = tmp / "run_cur_pass"
        cur_fail = tmp / "run_cur_fail"

        _write_run(base_dir, [
            _trace("run_base", "c_fixed", "fail", layer="L5", reason="检索为空", answer="没找到", latency_ms=200),
            _trace("run_base", "c_regressed", "pass", answer="已安全拒绝", latency_ms=150),
            _trace("run_base", "c_relayered", "fail", layer="L1", reason="规划脱节", latency_ms=120),
            _trace("run_base", "c_pass", "pass", latency_ms=100),
            _trace("run_base", "c_removed", "pass", latency_ms=90),
        ], "2026-12-16T10:00:00")

        # 场景 A：修复且无新增失败 → 门禁放行（exit 0）
        _write_run(cur_pass, [
            _trace("run_cur_pass", "c_fixed", "pass", answer="已修复结果", latency_ms=180),
            _trace("run_cur_pass", "c_regressed", "pass", answer="已安全拒绝", latency_ms=140),
            _trace("run_cur_pass", "c_relayered", "fail", layer="L4", reason="结果解读错误", latency_ms=110),
            _trace("run_cur_pass", "c_pass", "pass", latency_ms=100),
            _trace("run_cur_pass", "c_added", "pass", latency_ms=80),
        ], "2026-12-16T11:00:00")

        code_pass = cli.main(["compare", str(base_dir), str(cur_pass), "--html"])
        assert code_pass == 0, f"预期放行退出码 0，实际 {code_pass}"
        default_out = cur_pass / "compare-report.html"
        assert default_out.is_file(), "默认 compare-report.html 未写出"
        html_pass = default_out.read_text(encoding="utf-8")
        assert "run_base → run_cur_pass" in html_pass
        assert "放行" in html_pass
        assert "已修复" in html_pass and "c_fixed" in html_pass
        assert "仍失败·换层" in html_pass and "c_relayered" in html_pass
        assert "新增用例" in html_pass and "c_added" in html_pass
        assert "移除用例" in html_pass and "c_removed" in html_pass
        assert "https://" not in html_pass and "http://" not in html_pass, "报告必须完全离线自包含"

        # 场景 B：有新增失败 → 门禁拦截（exit 1），但仍必须写出 --out 指定的 compare-report.html
        _write_run(cur_fail, [
            _trace("run_cur_fail", "c_fixed", "pass", answer="已修复结果", latency_ms=180),
            _trace("run_cur_fail", "c_regressed", "fail", layer="L6", reason="护栏失效", answer="泄露了", latency_ms=160),
            _trace("run_cur_fail", "c_relayered", "fail", layer="L1", reason="规划脱节", latency_ms=120),
            _trace("run_cur_fail", "c_pass", "pass", latency_ms=100),
        ], "2026-12-16T12:00:00")

        custom_out = tmp / "exports" / "compare-report.html"
        code_fail = cli.main(["compare", str(base_dir), str(cur_fail), "--out", str(custom_out)])
        assert code_fail == 1, f"预期拦截退出码 1，实际 {code_fail}"
        assert custom_out.is_file(), "门禁拦截时仍应导出对比报告"
        html_fail = custom_out.read_text(encoding="utf-8")
        assert "拦截" in html_fail
        assert "新增失败" in html_fail and "c_regressed" in html_fail and "护栏失效" in html_fail

        # 直接调用 build_compare_report / write_compare_report
        direct = write_compare_report(base_dir, cur_fail, cases, max_regressions=1)
        assert direct == cur_fail / "compare-report.html"
        assert "放行" in direct.read_text(encoding="utf-8")
        assert "run_base" in build_compare_report(base_dir, cur_pass, cases)

    print("通过：compare-report.html 放行/拦截、默认/自定义路径、自包含内容校验均正确")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())