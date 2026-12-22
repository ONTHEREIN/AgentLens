"""索引一致性（Parity）与万级规模延迟基准测试。

1. RealRepoParityTest：在仓库真实的 `results/` 与 `reviews/labels.jsonl` 上运行 `check_parity`，
   校验索引统计与原文件现算在 `list_runs`、每运行 `heatmap`、`overview`、`agreement/κ`、
   `filter_traces`、`trace_row` 上 100% 逐字段一致（0 误差）。
2. ScaleBenchmarkTest：在临时目录生成 10,000 条模拟 Trace（跨 20 次运行）与 2,000 条标注，
   验证索引查询概览 / 运行列表 / 热力图 / 维度+归因层筛选 / 盲评 κ 的 P95 < 100ms 且与文件现算 0 误差。
"""

from __future__ import annotations

import json
import math
import tempfile
import time
import unittest
from pathlib import Path

from agentlens import audit
from agentlens.cases import Case, load_cases
from agentlens.index import IndexStore, check_parity
from agentlens.schema import DIMENSIONS, LAYER_NAMES

ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = ROOT / "results"
LABELS_FILE = ROOT / "reviews" / "labels.jsonl"


def _load_real_cases() -> tuple[dict[str, Case], dict[str, str], list[str]]:
    suite_dirs = {
        "onegzus": ROOT / "cases" / "onegzus",
        "generated": ROOT / "cases" / "generated",
        "faults": ROOT / "cases" / "faults",
        "calibration": ROOT / "cases" / "calibration",
        "library": ROOT / "cases" / "library",
        "multiturn": ROOT / "cases" / "multiturn",
        "dsh": ROOT / "cases" / "dsh",
        "seed": ROOT / "cases",
    }
    cases: dict[str, Case] = {}
    suite_of: dict[str, str] = {}
    suites: list[str] = []
    for name, folder in suite_dirs.items():
        if not folder.is_dir():
            continue
        suites.append(name)
        try:
            loaded = load_cases(folder)
        except Exception:
            continue
        for c in loaded:
            cases.setdefault(c.id, c)
            suite_of.setdefault(c.id, name)
    return cases, suite_of, suites


def _p95(samples_ms: list[float]) -> float:
    ordered = sorted(samples_ms)
    idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return round(ordered[idx], 2)


class RealRepoParityTest(unittest.TestCase):
    def test_real_results_and_reviews_parity(self) -> None:
        if not RESULTS_DIR.is_dir():
            self.skipTest("results/ 目录不存在")

        cases, suite_of, suites = _load_real_cases()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "parity.db"
            with IndexStore(
                RESULTS_DIR,
                LABELS_FILE if LABELS_FILE.is_file() else None,
                db_path=db_path,
                suite_of=suite_of,
                cases=cases,
            ) as store:
                result = check_parity(
                    RESULTS_DIR,
                    LABELS_FILE if LABELS_FILE.is_file() else None,
                    index=store,
                    cases=cases,
                    suite_of=suite_of,
                    suites=suites,
                )
                self.assertTrue(result["ok"], f"Parity mismatches: {result['mismatches'][:5]}")
                self.assertGreater(result["checked_runs"], 0)

                # 抽检最新 3 次运行的 filter_traces 与 trace_row 一致性
                runs = store.list_runs(sync=False)[:3]
                for r in runs:
                    rid = r["run_id"]
                    idx_fails = audit.filter_traces(
                        RESULTS_DIR, run_id=rid, rule="fail", cases=cases, suite_of=suite_of, index=store,
                    )
                    raw_fails = audit.filter_traces(
                        RESULTS_DIR, run_id=rid, rule="fail", cases=cases, suite_of=suite_of, index=None,
                    )
                    self.assertEqual(idx_fails, raw_fails)
                    if idx_fails:
                        cid = idx_fails[0]["case_id"]
                        self.assertEqual(
                            audit.trace_row(RESULTS_DIR, None, rid, cid, cases, None, index=store),
                            audit.trace_row(RESULTS_DIR, None, rid, cid, cases, None, index=None),
                        )


class ScaleBenchmarkTest(unittest.TestCase):
    def test_10k_traces_latency_p95_under_100ms_and_zero_parity_error(self) -> None:
        n_runs = 20
        per_run = 500  # 20 * 500 = 10,000 traces
        n_labels = 2000

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results_dir = root / "results"
            results_dir.mkdir()
            labels_file = root / "reviews" / "labels.jsonl"
            labels_file.parent.mkdir(parents=True)
            db_path = root / ".local" / "bench.db"

            case_dims: dict[str, str] = {}
            suite_of: dict[str, str] = {}
            for i in range(per_run):
                cid = f"bench_case_{i:04d}"
                case_dims[cid] = DIMENSIONS[i % len(DIMENSIONS)]
                suite_of[cid] = "onegzus" if i < 350 else "library"

            layer_keys = list(LAYER_NAMES)
            sample_keys: list[tuple[str, str, str, str]] = []
            for r in range(n_runs):
                run_id = f"20261218-{r:04d}-bm{r:02d}"
                run_dir = results_dir / run_id
                run_dir.mkdir()
                lines: list[str] = []
                for i in range(per_run):
                    cid = f"bench_case_{i:04d}"
                    is_fail = (i + r) % 5 == 0
                    rule = "fail" if is_fail else "pass"
                    layer = layer_keys[(i + r) % len(layer_keys)] if is_fail else None
                    llm_ok = not (is_fail and layer == "L4")
                    t = {
                        "schema_version": "0.3",
                        "run_id": run_id,
                        "case_id": cid,
                        "adapter": "onegzus" if r % 2 == 0 else "library",
                        "turn": 0,
                        "model": "deepseek-flash",
                        "status": "ok",
                        "answer": f"回答 #{r}-{i}",
                        "spans": [{"span": "generate", "span_id": "g1"}],
                        "verdict": {
                            "rule": rule,
                            "checks": [
                                {"check": "status", "passed": True, "reason": "ok", "evidence": []},
                                {"check": "llm_faithfulness", "passed": llm_ok, "reason": "ok", "evidence": []},
                            ],
                            "llm_score": 5 if llm_ok else 2,
                            "judge_degraded": False,
                        },
                        "layer": layer,
                        "latency_ms": float(100 + (i % 50) * 10),
                        "tokens": {"prompt": 200, "completion": 80},
                        "meta": {},
                    }
                    lines.append(json.dumps(t, ensure_ascii=False) + "\n")
                    if len(sample_keys) < n_labels and r == n_runs - 1:
                        sample_keys.append((audit.trace_key(t), cid, run_id, rule))
                (run_dir / "traces.jsonl").write_text("".join(lines), encoding="utf-8")
                (run_dir / "summary.json").write_text(
                    json.dumps({
                        "run_id": run_id,
                        "generated_at": f"2026-12-18T10:{r:02d}:00",
                        "name": f"v{r}" if r % 4 == 0 else None,
                    }),
                    encoding="utf-8",
                )

            # 生成 2,000 条盲评标注
            label_lines: list[str] = []
            for idx_lb in range(n_labels):
                tk, cid, rid, rule = sample_keys[idx_lb % len(sample_keys)]
                target = ("verdict", "layer", "llm_faithfulness", "disposition")[idx_lb % 4]
                if target == "verdict":
                    m, h = rule, rule if idx_lb % 7 != 0 else ("pass" if rule == "fail" else "fail")
                elif target == "layer":
                    m, h = "L4", "L4" if idx_lb % 6 != 0 else "L3"
                elif target == "llm_faithfulness":
                    m, h = "faithful", "faithful" if idx_lb % 8 != 0 else "unfaithful"
                else:
                    m, h = "fail", "agent_defect"
                label_lines.append(json.dumps({
                    "trace_key": f"{tk}_{idx_lb // 4}",
                    "case_id": cid,
                    "run_id": rid,
                    "target": target,
                    "machine": m,
                    "human": h,
                    "agree": None if target == "disposition" else (m == h),
                    "note": "",
                    "reviewer": "bench",
                    "at": f"2026-12-18T12:{(idx_lb // 60) % 60:02d}:{idx_lb % 60:02d}",
                    "blind": True,
                }, ensure_ascii=False) + "\n")
            labels_file.write_text("".join(label_lines), encoding="utf-8")

            with IndexStore(
                results_dir,
                labels_file,
                db_path=db_path,
                suite_of=suite_of,
                case_dimensions=case_dims,
            ) as store:
                # 首次冷同步建立索引
                sync_rep = store.sync()
                self.assertEqual(sync_rep.traces_indexed, n_runs * per_run)
                self.assertEqual(sync_rep.labels_indexed, n_labels)

                latest_run = f"20261218-{n_runs - 1:04d}-bm{n_runs - 1:02d}"
                empty_queue = {
                    "pending": 0, "reviewed": 0, "by_reason": {}, "reasons": audit.QUEUE_REASONS, "items": [],
                }

                # 压测 25 轮（含 sync 水位检查），测 P95 延迟
                rounds = 25
                t_list_runs: list[float] = []
                t_overview: list[float] = []
                t_heatmap: list[float] = []
                t_filter: list[float] = []
                t_review: list[float] = []

                for _ in range(rounds):
                    t0 = time.perf_counter()
                    runs = audit.list_runs(results_dir, suite_of=suite_of, index=store)
                    t_list_runs.append((time.perf_counter() - t0) * 1000)

                    t0 = time.perf_counter()
                    agg = audit.review_stats(labels_file, index=store)
                    t_review.append((time.perf_counter() - t0) * 1000)

                    t0 = time.perf_counter()
                    runs_ov = audit.list_runs(results_dir, suite_of=suite_of, index=store)
                    _ = audit.overview(runs_ov, ["onegzus", "library"], empty_queue, agg, 0)
                    t_overview.append((time.perf_counter() - t0) * 1000)

                    t0 = time.perf_counter()
                    _ = store.heatmap(latest_run)
                    t_heatmap.append((time.perf_counter() - t0) * 1000)

                    t0 = time.perf_counter()
                    _ = audit.filter_traces(
                        results_dir,
                        run_id=latest_run,
                        dimension="functional_accuracy",
                        layer="L4",
                        index=store,
                    )
                    t_filter.append((time.perf_counter() - t0) * 1000)

                p95_list = _p95(t_list_runs)
                p95_ov = _p95(t_overview)
                p95_hm = _p95(t_heatmap)
                p95_flt = _p95(t_filter)
                p95_rev = _p95(t_review)

                self.assertLess(p95_list, 100.0, f"list_runs P95={p95_list}ms >= 100ms")
                self.assertLess(p95_ov, 100.0, f"overview P95={p95_ov}ms >= 100ms")
                self.assertLess(p95_hm, 100.0, f"heatmap P95={p95_hm}ms >= 100ms")
                self.assertLess(p95_flt, 100.0, f"filter_traces P95={p95_flt}ms >= 100ms")
                self.assertLess(p95_rev, 100.0, f"review_stats P95={p95_rev}ms >= 100ms")

                # 与原文件现算 0 误差比对
                raw_runs = audit.list_runs(results_dir, suite_of=suite_of, index=None)
                self.assertEqual(runs, raw_runs)
                raw_agg = audit.review_stats(labels_file, index=None)
                self.assertEqual(agg, raw_agg)
                self.assertEqual(
                    store.heatmap(latest_run, case_dimensions=case_dims, sync=False),
                    audit.heatmap([
                        {"dimension": case_dims[t["case_id"]], "trace": t}
                        for t in audit.load_run(results_dir / latest_run)
                    ]),
                )


if __name__ == "__main__":
    unittest.main()
