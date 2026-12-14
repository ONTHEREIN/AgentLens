"""Runner：批量执行 + 落盘。结果写进 results/<run_id>/，一次运行一个目录，可回溯。

trace 先落盘、再统计 —— 顺序不能反：报告里的每个数字都必须能顺着 run_id 找回原始 span。
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .adapters.base import BaseAdapter
from .attribute import attribute
from .cases import Case
from .judge.llm import JudgeConfig, applicable, judge_faithfulness
from .judge.rules import judge
from .metrics import score_metrics
from .schema import Trace


def new_run_id() -> str:
    return f"{datetime.now().strftime('%Y%m%d-%H%M')}-{secrets.token_hex(2)}"


@dataclass
class RunResult:
    run_id: str
    pairs: list[tuple[Case, Trace]] = field(default_factory=list)
    out_dir: Path | None = None
    name: str | None = None  # 正式结论的名字（如 v2）；没名字的是临时运行

    @property
    def traces(self) -> list[Trace]:
        return [t for _, t in self.pairs]

    @property
    def cases(self) -> list[Case]:
        return [c for c, _ in self.pairs]

    def metrics(self) -> dict:
        traces = self.traces
        total = len(traces)
        passed = sum(1 for t in traces if t.verdict.rule == "pass")
        failed = sum(1 for t in traces if t.verdict.rule == "fail")
        layers: dict[str, int] = {}
        for t in traces:
            if t.layer:
                layers[t.layer] = layers.get(t.layer, 0) + 1

        # 稳定性：同一条用例（多轮按轮）多次执行判定是否一致（G4 的同源指标）
        seen: dict[tuple[str, int], set[str]] = {}
        for c, t in self.pairs:
            seen.setdefault((c.id, t.turn), set()).add(t.verdict.rule)
        unstable = [
            cid if turn == 0 else f"{cid}#turn{turn}"
            for (cid, turn), s in seen.items() if len(s) > 1
        ]

        scores = score_metrics(passed, failed, total - passed - failed)
        return {
            "total": total,
            "pass": passed,
            "fail": failed,
            "skip": total - passed - failed,
            "score": scores["score"],
            "score_judged": scores["score_judged"],
            "layers": dict(sorted(layers.items())),
            "unstable_cases": unstable,
        }

    def summary(self) -> dict:
        return {
            "run_id": self.run_id,
            "name": self.name,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "metrics": self.metrics(),
            "cases": [
                {
                    "case_id": c.id,
                    "turn": t.turn,
                    "dimension": c.dimension,
                    "verdict": t.verdict.rule,
                    "layer": t.layer,
                    "layer_reason": t.layer_reason,
                    "latency_ms": t.latency_ms,
                    "failed_checks": [ck.check for ck in t.verdict.failed],
                }
                for c, t in self.pairs
            ],
        }


def run(
    cases: list[Case],
    adapter: BaseAdapter,
    *,
    out_dir: Path,
    repeat: int = 1,
    seed: int = 42,
    llm_judge: bool = False,
    name: str | None = None,
) -> RunResult:
    run_id = new_run_id()
    run_dir = out_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    result = RunResult(run_id=run_id, out_dir=run_dir, name=(name or "").strip() or None)
    judge_config = JudgeConfig.load() if llm_judge else None

    for case in cases:
        multi_turn = bool(case.expect.turns)
        for _ in range(repeat):
            outputs = adapter.invoke_turns(case, run_id=run_id)
            for index, out in enumerate(outputs, start=1):
                trace = Trace(
                    run_id=run_id,
                    case_id=case.id,
                    adapter=adapter.name,
                    # 多轮：一个会话下按轮串多条 trace；单轮保持 turn=0 / conversation_id=None
                    conversation_id=f"{run_id}:{case.id}" if multi_turn else None,
                    turn=index if multi_turn else 0,
                    seed=seed,
                    model=adapter.model,
                    status=out.status,  # type: ignore[arg-type]
                    answer=out.answer,
                    spans=out.spans,
                    tokens=out.tokens,
                    latency_ms=out.latency_ms,
                    meta=out.meta,
                )
                trace.verdict = judge(case, trace)
                if llm_judge and trace.verdict.rule != "skip" and applicable(case, trace):
                    # 双轨判定：规则轨之后补语义轨；无法判定时只标记降级，不算失败
                    judged = judge_faithfulness(case, trace, judge_config)
                    if judged is None:
                        trace.verdict.judge_degraded = True
                    else:
                        check, score = judged
                        trace.verdict.checks.append(check)
                        trace.verdict.llm_score = score
                        if not check.passed:
                            trace.verdict.rule = "fail"

                if trace.verdict.rule == "fail":
                    att = attribute(case, trace)
                    trace.layer = att.layer  # type: ignore[assignment]
                    trace.layer_reason = att.reason
                    trace.layer_evidence = att.evidence

                result.pairs.append((case, trace))

    # 落盘：traces.jsonl 是唯一真相源，报告由它二次生成；多轮按 (case_id, turn) 排序
    with (run_dir / "traces.jsonl").open("w", encoding="utf-8") as fh:
        for _, trace in sorted(result.pairs, key=lambda pair: (pair[0].id, pair[1].turn)):
            fh.write(json.dumps(trace.dump(), ensure_ascii=False) + "\n")

    (run_dir / "summary.json").write_text(
        json.dumps(result.summary(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def load_run(path: Path) -> list[dict]:
    """读取一次运行的全部 trace（供 show / compare / 报告复用）。"""
    file = path / "traces.jsonl" if path.is_dir() else path
    return [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines() if line.strip()]
