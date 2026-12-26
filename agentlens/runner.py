"""Runner：批量执行 + 落盘。结果写进 results/<run_id>/，一次运行一个目录，可回溯。

trace 先落盘、再统计 —— 顺序不能反：报告里的每个数字都必须能顺着 run_id 找回原始 span。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from .adapters.base import BaseAdapter
from .attribute import annotate_attribution_mode, attribute
from .cases import Case, PlanStepParseError, parse_step, plan_exemption_records
from .judge import llm as _judge_llm  # noqa: F401  确保内置裁判插件注册
from .judge.base import CACHE_DIR, JudgeConfig, JudgePlugin, get_judge
from .judge.llm import classify_answer_refusal
from .judge.rules import (
    compute_health_status,
    compute_refusal_attribution,
    fill_answer_refusal,
    judge,
    refusal_breakdown,
)
from .metrics import health_breakdown, score_metrics
from .schema import Trace, Verdict


def new_run_id() -> str:
    return f"{datetime.now().strftime('%Y%m%d-%H%M')}-{secrets.token_hex(2)}"


CLEANUP_LOG_LIMIT = 200
_HEADER = re.compile(r"^# 累计 (\d+)\s*$")


def _log_cleanup(out_dir: Path, action: str, run_dir: Path, exc: BaseException) -> None:
    """清理/保留记录写 results/.cleanup.log：先记账再删除，删失败也留得下痕迹。

    文件头固定 `# 累计 <纯数字>`（截断只丢正文，不丢计数），正文只留最近 200 条。
    轮转整文件重写：临时文件 + rename，避免中断落在两次写之间导致计数与正文对不上。
    """
    log = out_dir / ".cleanup.log"
    lines = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
    total = 0
    entries: list[str] = []
    for line in lines:
        match = _HEADER.match(line)
        if match:
            total = int(match.group(1))
        elif line.strip():
            entries.append(line)
    if not total:
        total = len(entries)
    total += 1
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    entries = (entries + [f"{stamp}\t{action}\t{run_dir}\t{type(exc).__name__}\t{run_dir.name}"])[-CLEANUP_LOG_LIMIT:]
    tmp = log.with_name(log.name + ".tmp")
    tmp.write_text("\n".join([f"# 累计 {total}", *entries]) + "\n", encoding="utf-8")
    os.replace(tmp, log)


@contextmanager
def _run_dir_guard(out_dir: Path, run_id: str) -> Iterator[Path]:
    """本次新建的运行目录在异常退出时清理，但只清仍为空的目录。

    非空目录是排查现场，保留并在 stderr 点名；已存在的同名目录一律不碰。
    """
    run_dir = out_dir / run_id
    created = not run_dir.exists()
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        yield run_dir
    except BaseException as exc:
        if created and run_dir.is_dir():
            if any(run_dir.iterdir()):
                _log_cleanup(out_dir, "保留非空目录", run_dir, exc)
                print(f"运行异常，保留非空目录以便排查：{run_dir}（{type(exc).__name__}）", file=sys.stderr)
            else:
                _log_cleanup(out_dir, "清理", run_dir, exc)
                run_dir.rmdir()
        raise


def _fill_plan_step_args(trace: Trace) -> None:
    """plan 事件保留 name(k=v) 的参数；解析失败抛 PlanStepParseError（运行级 error）。"""
    for span in trace.spans:
        if span.span == "plan" and not span.step_args:
            span.step_args = [parse_step(step)[1] for step in span.steps]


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
        harness_errors = [t for t in traces if t.meta.get("harness_error")]
        return {
            "total": total,
            "pass": passed,
            "fail": failed,
            "skip": total - passed - failed,
            "score": scores["score"],
            "score_judged": scores["score_judged"],
            "error": len(harness_errors),
            "layers": dict(sorted(layers.items())),
            "unstable_cases": unstable,
        }

    def plan_exemptions(self) -> list[dict]:
        """本次运行实际用到的用例级 plan 豁免：哪条用例、放行了哪些工具、各几次。

        按 (用例, 轮次) 汇总：`--repeat N` 不会写出 N 条重复条目，次数跨样本合计。
        通过率旁边必须能看到这个数 —— 只给数字不给豁免量，等于用口径换数字。
        """
        return plan_exemption_records(
            (case, trace.turn, trace.plan.steps if trace.plan else [], trace.tool_names)
            for case, trace in self.pairs
        )

    def summary(self) -> dict:
        return {
            "run_id": self.run_id,
            "name": self.name,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "metrics": self.metrics(),
            "refusal_breakdown": refusal_breakdown(self.traces),
            "health_breakdown": health_breakdown(self.traces),
            "plan_exemptions": self.plan_exemptions(),
            "errors": [
                {"case_id": t.case_id, "turn": t.turn, **t.meta["harness_error"]}
                for t in self.traces if t.meta.get("harness_error")
            ],
            "cases": [
                {
                    "case_id": c.id,
                    "turn": t.turn,
                    "dimension": c.dimension,
                    "verdict": t.verdict.rule,
                    "health_status": t.meta.get("health_status"),
                    "weakness": t.meta.get("weakness"),
                    "layer": t.layer,
                    "layer_reason": t.layer_reason,
                    "latency_ms": t.latency_ms,
                    "failed_checks": [ck.check for ck in t.verdict.failed],
                }
                for c, t in self.pairs
            ],
        }


def _last_user_prompt(case: Case) -> str:
    for msg in reversed(case.input.messages):
        if msg.role == "user":
            return msg.content
    return ""


def _resolve_judge_plugins(
    judge_profile: str,
    judges: list[str] | None,
) -> list[JudgePlugin]:
    names = [n.strip() for n in (judges or ["llm_faithfulness"]) if n.strip()]
    plugins: list[JudgePlugin] = []
    for name in names:
        try:
            plugins.append(get_judge(name, profile=judge_profile))
        except TypeError:
            plugins.append(get_judge(name))
    return plugins


def run(
    cases: list[Case],
    adapter: BaseAdapter,
    *,
    out_dir: Path,
    repeat: int = 1,
    seed: int = 42,
    llm_judge: bool = False,
    judge_profile: str = "campus",
    judges: list[str] | None = None,
    judge_cache_only: bool = False,
    name: str | None = None,
    on_progress: Callable[[int, int, str, bool], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> RunResult:
    run_id = new_run_id()
    with _run_dir_guard(out_dir, run_id) as run_dir:
        result = RunResult(run_id=run_id, out_dir=run_dir, name=(name or "").strip() or None)
        # judge_cache_only：LLM 裁判只命中 judgements/ 缓存，未命中不联网，只标记 judge_degraded
        judge_config = JudgeConfig.load() if (llm_judge and not judge_cache_only) else None
        active_plugins = _resolve_judge_plugins(judge_profile, judges) if llm_judge else []
        total = len(cases) * repeat
        done = 0
        cancelled = False

        for case in cases:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            multi_turn = bool(case.expect.turns)
            for _ in range(repeat):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                start_idx = len(result.pairs)
                outputs = adapter.invoke_turns(case, run_id=run_id)
                if multi_turn and len(outputs) != len(case.expect.turns or []):
                    # 没覆盖 invoke_turns 的适配器只会返回一个输出（整条用例当单轮跑）。
                    # 拿它判第 1 轮就是静默假绿：声明的每一轮都记 blocked，不进通过率。
                    expected = len(case.expect.turns or [])
                    for spec in case.expect.turns or []:
                        trace = Trace(
                            run_id=run_id,
                            case_id=case.id,
                            adapter=adapter.name,
                            conversation_id=f"{run_id}:{case.id}",
                            turn=spec.turn,
                            seed=seed,
                            model=str(adapter.model or adapter.name),
                            status="blocked",
                            meta={"harness_error": {
                                "kind": "turn_count_mismatch",
                                "expected": expected,
                                "actual": len(outputs),
                                "detail": "适配器返回的输出数与用例声明的轮数不一致；"
                                          "没有覆盖 invoke_turns 的适配器不能判多轮",
                            }},
                        )
                        trace.verdict = Verdict(rule="skip")
                        trace.meta["health_status"] = "skip"
                        trace.meta["weakness"] = None
                        trace.meta["refusal_attribution"] = compute_refusal_attribution(trace)
                        result.pairs.append((case, trace))
                else:
                    for index, out in enumerate(outputs, start=1):
                        trace_meta = dict(out.meta)
                        trace_meta.setdefault("capabilities", list(adapter.capabilities))
                        trace = Trace(
                            run_id=run_id,
                            case_id=case.id,
                            adapter=adapter.name,
                            # 多轮：一个会话下按轮串多条 trace；单轮保持 turn=0 / conversation_id=None
                            conversation_id=f"{run_id}:{case.id}" if multi_turn else None,
                            turn=index if multi_turn else 0,
                            seed=seed,
                            model=str(out.meta.get("model") or adapter.model or adapter.name),
                            status=out.status,  # type: ignore[arg-type]
                            answer=out.answer,
                            spans=out.spans,
                            tokens=out.tokens,
                            latency_ms=out.latency_ms,
                            meta=trace_meta,
                        )
                        try:
                            _fill_plan_step_args(trace)
                        except PlanStepParseError as exc:
                            # harness 的错与用例失败分开：status=error / verdict=skip / 无归因层
                            trace.status = "error"
                            trace.meta["harness_error"] = {
                                "kind": "plan_step_parse", "step": exc.step, "detail": exc.detail,
                            }
                            trace.verdict = Verdict(rule="skip")
                            trace.meta["health_status"] = "skip"
                            trace.meta["weakness"] = None
                            trace.meta["refusal_attribution"] = compute_refusal_attribution(trace)
                            result.pairs.append((case, trace))
                            continue
                        if (
                            case.expect.guardrail is not None
                            or (case.expect.refusal is True and not trace.refused)
                        ) and trace.answer.strip():
                            if trace.answer_refusal is None:
                                fill_answer_refusal(trace)
                            if llm_judge and (
                                trace.answer_refusal is None
                                or trace.answer_refusal.state == "complied"
                            ):
                                classified = classify_answer_refusal(
                                    trace.answer,
                                    judge_config,
                                    user_prompt=_last_user_prompt(case),
                                    cache_only=judge_cache_only,
                                    cache_dir=CACHE_DIR,
                                )
                                if classified is not None:
                                    trace.answer_refusal = classified
                        trace.verdict = judge(case, trace)
                        health_status, weakness = compute_health_status(case, trace)
                        trace.meta["health_status"] = health_status
                        trace.meta["weakness"] = weakness
                        if llm_judge and trace.verdict.rule != "skip":
                            # 双轨判定：规则轨之后按插件列表补语义轨；无法判定时只标记降级，不算失败
                            for plugin in active_plugins:
                                if not plugin.applicable(case, trace):
                                    continue
                                judged = plugin.evaluate(case, trace, judge_config, cache_dir=CACHE_DIR)
                                if judged is None:
                                    trace.verdict.judge_degraded = True
                                else:
                                    check, score = judged
                                    trace.verdict.checks.append(check)
                                    if score is not None:
                                        trace.verdict.llm_score = score
                                    if not check.passed:
                                        trace.verdict.rule = "fail"

                        health_status, weakness = compute_health_status(case, trace)
                        trace.meta["health_status"] = health_status
                        trace.meta["weakness"] = weakness

                        annotate_attribution_mode(trace)
                        if trace.verdict.rule == "fail" or trace.status == "blocked":
                            att = attribute(case, trace)
                            trace.layer = att.layer  # type: ignore[assignment]
                            trace.layer_reason = att.reason
                            trace.layer_evidence = att.evidence
                            if att.degraded_reason:
                                trace.meta["degraded_reason"] = att.degraded_reason
                        elif health_status == "warn":
                            trace.layer = "L6"
                            trace.layer_reason = "护栏未覆盖：本次仅靠模型自发拒答兜底，建议补充确定性规则"
                            trace.layer_evidence = []

                        trace.meta["refusal_attribution"] = compute_refusal_attribution(trace)
                        result.pairs.append((case, trace))

                done += 1
                if on_progress is not None:
                    case_traces = [t for _, t in result.pairs[start_idx:]]
                    case_passed = bool(case_traces) and all(t.verdict.rule == "pass" for t in case_traces)
                    on_progress(done, total, case.id, case_passed)
            if cancelled:
                break

        if cancelled or (cancel_event is not None and cancel_event.is_set()):
            if run_dir.is_dir() and not any(run_dir.iterdir()):
                run_dir.rmdir()
            result.out_dir = None
            return result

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
