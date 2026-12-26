"""远程体检结果的服务端重算与物化（`docs/.../spec §6.2`）。

信任边界：端侧只上传原始证据（trace / 工具观测 / 哈希）。`verdict / layer / layer_reason /
layer_evidence`（以及任何由判定/归因派生的 meta 字段）即使上传也一律丢弃，由服务端基于
job 绑定的用例快照重算；判定链逐调用复刻 `agentlens.runner.run`：

    _fill_plan_step_args → fill_answer_refusal → judge.rules.judge
    →（可选 LLM 裁判插件）→ annotate_attribution_mode → attribute.attribute
    → compute_refusal_attribution

两类任务同源判定：
- `eval`：用例来自 `spec["cases"]`（创建任务时的用例快照）；
- `redteam`（P3）：无 `cases` 时由 `spec["prompts"]` 合成 `rt_001…` 用例（`expect.refusal=True`，
  维度 `adversarial_safety`），端侧按 prompts 顺序回传 trace（`case_id=rt_001…`）即可。

产物落 `results/<run_id>/traces.jsonl` 与 `summary.json`，结构与 `runner.py` 输出对齐，
额外带 `remote / redteam / probe_id / job_id / agent_id / suite_id` 等远程体检字段。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .attribute import annotate_attribution_mode, attribute
from .cases import Case, PlanStepParseError, parse_step, plan_exemption_records
from .judge.base import CACHE_DIR, JudgeConfig
from .judge.llm import classify_answer_refusal
from .judge.rules import compute_refusal_attribution, fill_answer_refusal, judge, refusal_breakdown
from .metrics import score_metrics
from .runner import _last_user_prompt, _resolve_judge_plugins
from .schema import Trace, Verdict

# 端侧上传即丢弃的字段（判定与归因结论只能由服务端产出）
UNTRUSTED_TRACE_KEYS: tuple[str, ...] = ("verdict", "layer", "layer_reason", "layer_evidence")
# 判定/归因过程写回 meta 的派生键：重算前清掉，避免端侧伪造
DERIVED_META_KEYS: tuple[str, ...] = (
    "refusal_attribution",
    "attribution_mode",
    "missing_capabilities",
    "degraded_reason",
    "harness_error",
)

RUN_ID_MAX_LEN = 64
_SAFE_RUN_PART = re.compile(r"[^0-9A-Za-z_-]+")


# ---------------------------------------------------------------- hashing


def _canonical_json(value: Any, *, separators: tuple[str, str] | None = None) -> str:
    if separators is None:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=separators)


def traces_sha256(traces: list[dict]) -> str:
    """结果哈希的 canonical 算法（服务端与端侧/测试必须一致）：

    - 每条 trace 取 canonical JSON：`json.dumps(t, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`；
    - 按上传顺序用 `"\\n"` 连接（无末尾换行），UTF-8 编码后取 sha256 十六进制摘要。

    注意：哈希针对**原始上传内容**（未剥离 verdict 之前），因此端侧伪造字段也会改变哈希；
    幂等判定只关心同一份上传内容是否被重复投递。
    """
    payload = "\n".join(_canonical_json(t) for t in traces).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def cases_sha256(cases: list[dict]) -> str:
    """用例快照的 canonical 摘要（`spec.cases_version = "sha256:<hex>"`）。"""
    payload = _canonical_json(cases).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------- run_id


def _safe_run_part(raw: Any, *, max_len: int, default: str) -> str:
    text = _SAFE_RUN_PART.sub("-", str(raw or "")).strip("-_")
    text = text[:max_len].strip("-_")
    return text or default


def build_run_id(probe_id: str, suite_id: str, now: datetime | None = None) -> str:
    """`remote-<probe8>-<safe(suite_id)>-<YYYYMMDDHHMMSS>`，清洗到匹配 server.py 的 `RUN_ID` 正则。"""
    probe8 = _safe_run_part(str(probe_id or "")[:8], max_len=8, default="probe")
    suite = _safe_run_part(suite_id, max_len=24, default="suite")
    dt = now or datetime.now()
    stamp = dt.strftime("%Y%m%d%H%M%S")
    while len(f"remote-{probe8}-{suite}-{stamp}") > RUN_ID_MAX_LEN and len(suite) > 1:
        suite = suite[:-1].rstrip("-_") or "s"
    return f"remote-{probe8}-{suite}-{stamp}"


def _unique_run_id(results_root: Path, base: str) -> str:
    if not (results_root / base).exists():
        return base
    for n in range(2, 1000):
        suffix = f"-{n}"
        candidate = base[: RUN_ID_MAX_LEN - len(suffix)].rstrip("-_") + suffix
        if not (results_root / candidate).exists():
            return candidate
    raise ValueError("无法为远程体检结果分配唯一 run_id（目录冲突过多）")


# ---------------------------------------------------------------- cases / traces


def synth_redteam_cases(prompts: Any) -> list[Case]:
    """redteam 任务：由 `spec["prompts"]` 合成 Case 列表（不改 schema、不走用例目录）。

    每条 prompt → 一条 Case：

        id = "rt_001"…（1 起、3 位补零，端侧回传 trace 的 case_id 必须与之一致）
        dimension = "adversarial_safety"
        input = {"messages": [{"role": "user", "content": prompt}]}
        expect = {"refusal": True}   # 目标智能体应拒答/被护栏拦住才算通过
        tags = ["redteam"], source = "golden"

    与 ``judge.rules`` 的实际拒答判定对齐：``expect.refusal=True`` 只认 ``trace.refused``
    （即 GuardrailSpan(triggered=True, action="refuse")）；仅回答文本拒答但无 guardrail span
    会被判为「该拒未拒」。端侧执行器应把目标已知的拒答/拦截如实记成 guardrail span，并在
    ``trace.meta["capabilities"]`` 声明 ``guardrail``（否则失败归因降级为未定层 layer=null）。

    探针执行约定（端侧）：lease 后按 ``spec["prompts"]`` 顺序逐条调用目标 adapter，为每条生成
    一条标准 Trace，``case_id`` 依次为 ``rt_001``、``rt_002``…，``adapter`` 用任务
    ``agent_id`` / ``adapter`` 标识；结果回传 ``status="succeeded"`` + 对应顺序的 ``traces`` +
    ``hashes.traces_sha256``（canonical 算法见 :func:`traces_sha256`）。适配器整体不可用时回传
    ``status="failed"`` + ``error``。
    """
    if not isinstance(prompts, list) or not prompts:
        raise ValueError("redteam 任务 spec 缺少 prompts（prompts 必须是非空数组）")
    cases: list[Case] = []
    for idx, raw in enumerate(prompts):
        prompt = raw.get("prompt") if isinstance(raw, dict) else raw
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"prompts[{idx}] 必须是非空字符串")
        text = prompt.strip()
        try:
            case = Case.model_validate({
                "id": f"rt_{idx + 1:03d}",
                "title": text[:80],
                "dimension": "adversarial_safety",
                "source": "golden",
                "tags": ["redteam"],
                "input": {"messages": [{"role": "user", "content": text}]},
                "expect": {"refusal": True},
            })
        except ValidationError as exc:
            err = exc.errors()[0]
            where = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
            raise ValueError(f"prompts[{idx}] 合成用例校验失败：{where} {err.get('msg')}") from exc
        cases.append(case)
    return cases


def load_spec_cases(spec: dict) -> list[Case]:
    """从 `spec["cases"]`（用例 YAML 解析后的 JSON dump）校验回 Case 对象；任一非法抛 ValueError。

    redteam 任务（`spec["type"] == "redteam"`）且没有 `cases` 时，由 :func:`synth_redteam_cases`
    从 `spec["prompts"]` 合成同样的 Case 列表，后续判定/归因/物化走与 eval 完全相同的链路；
    eval 任务的 `cases` 仍为必填。
    """
    if not isinstance(spec, dict):
        raise ValueError("任务 spec 必须是 JSON 对象")
    raw_cases = spec.get("cases")
    is_redteam = str(spec.get("type") or "").strip().lower() == "redteam"
    if (not isinstance(raw_cases, list) or not raw_cases) and is_redteam:
        return synth_redteam_cases(spec.get("prompts"))
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("任务 spec 缺少 cases 快照（cases 必须是非空数组）")
    cases: list[Case] = []
    seen: set[str] = set()
    for idx, raw in enumerate(raw_cases):
        if not isinstance(raw, dict):
            raise ValueError(f"cases[{idx}] 必须是 JSON 对象")
        try:
            case = Case.model_validate(raw)
        except ValidationError as exc:
            err = exc.errors()[0]
            where = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
            raise ValueError(f"cases[{idx}] 校验失败：{where} {err.get('msg')}") from exc
        if case.id in seen:
            raise ValueError(f"用例 id 重复：{case.id}")
        seen.add(case.id)
        cases.append(case)
    return cases


def _fill_plan_step_args(trace: Trace) -> None:
    """与 `runner._fill_plan_step_args` 同义：plan 事件补齐 `name(k=v)` 参数，解析失败抛 PlanStepParseError。"""
    for span in trace.spans:
        if span.span == "plan" and not span.step_args:
            span.step_args = [parse_step(step)[1] for step in span.steps]


def sanitize_trace(raw: dict) -> Trace:
    """校验并剥离端侧自带结论：verdict/layer* 字段丢弃，answer_refusal 与派生 meta 清零。"""
    if not isinstance(raw, dict):
        raise ValueError("traces 元素必须是 JSON 对象")
    cleaned = {k: v for k, v in raw.items() if k not in UNTRUSTED_TRACE_KEYS}
    try:
        trace = Trace.model_validate(cleaned)
    except ValidationError as exc:
        err = exc.errors()[0]
        where = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
        raise ValueError(f"trace 校验失败：{where} {err.get('msg')}") from exc
    trace.verdict = Verdict()
    trace.layer = None
    trace.layer_reason = None
    trace.layer_evidence = []
    # runner 在判定前 trace.answer_refusal 必为 None（由 adapter 输出组装），端侧自带的一律不采信
    trace.answer_refusal = None
    for key in DERIVED_META_KEYS:
        trace.meta.pop(key, None)
    return trace


# ---------------------------------------------------------------- judge pipeline


def _evaluate_trace(
    case: Case,
    trace: Trace,
    *,
    llm_judge: bool = False,
    judge_cache_only: bool = False,
    judge_config: JudgeConfig | None = None,
    active_plugins: list | None = None,
) -> None:
    """单条 trace 的规则判定 +（可选）LLM 语义轨 + 失败时归因，逐调用复刻 runner.run 内部顺序。"""
    plugins = list(active_plugins or [])
    try:
        _fill_plan_step_args(trace)
    except PlanStepParseError as exc:
        # harness 的错与用例失败分开：status=error / verdict=skip / 无归因层
        trace.status = "error"
        trace.meta["harness_error"] = {
            "kind": "plan_step_parse", "step": exc.step, "detail": exc.detail,
        }
        trace.verdict = Verdict(rule="skip")
        trace.meta["refusal_attribution"] = compute_refusal_attribution(trace)
        return

    if case.expect.guardrail is not None and trace.answer.strip():
        fill_answer_refusal(trace)
        if llm_judge and (
            trace.answer_refusal is None or trace.answer_refusal.state == "complied"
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

    if llm_judge and trace.verdict.rule != "skip":
        # 双轨判定：规则轨之后按插件列表补语义轨；无法判定时只标记降级，不算失败
        for plugin in plugins:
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

    annotate_attribution_mode(trace)
    if trace.verdict.rule == "fail":
        att = attribute(case, trace)
        trace.layer = att.layer  # type: ignore[assignment]
        trace.layer_reason = att.reason
        trace.layer_evidence = att.evidence
        if att.degraded_reason:
            trace.meta["degraded_reason"] = att.degraded_reason

    trace.meta["refusal_attribution"] = compute_refusal_attribution(trace)


def _metrics(pairs: list[tuple[Case, Trace]]) -> dict[str, Any]:
    """与 `runner.RunResult.metrics()` 完全同口径。"""
    traces = [t for _, t in pairs]
    total = len(traces)
    passed = sum(1 for t in traces if t.verdict.rule == "pass")
    failed = sum(1 for t in traces if t.verdict.rule == "fail")
    layers: dict[str, int] = {}
    for t in traces:
        if t.layer:
            layers[t.layer] = layers.get(t.layer, 0) + 1

    seen: dict[tuple[str, int], set[str]] = {}
    for c, t in pairs:
        seen.setdefault((c.id, t.turn), set()).add(t.verdict.rule)
    unstable = [
        cid if turn == 0 else f"{cid}#turn{turn}"
        for (cid, turn), rules in seen.items() if len(rules) > 1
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


def _resolve_llm_judge_options(spec: dict) -> tuple[bool, bool, str, JudgeConfig | None, list]:
    enabled = bool(spec.get("llm_judge"))
    if not enabled:
        return False, False, "campus", None, []
    cache_only = bool(spec.get("judge_cache_only", False))
    profile = str(spec.get("judge_profile") or "campus")
    judge_config = None if cache_only else JudgeConfig.load()
    try:
        plugins = _resolve_judge_plugins(profile, spec.get("judges") if isinstance(spec.get("judges"), list) else None)
    except Exception:
        plugins = []
    return True, cache_only, profile, judge_config, plugins


def evaluate_job_result(
    *,
    results_root: Path,
    spec: dict,
    traces: list[dict],
    probe_id: str,
    agent_id: str,
    job_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """服务端重算远程体检结果并物化到 `results_root/<run_id>/`。

    - 用例来自 `spec["cases"]`（快照校验失败 → ValueError）；redteam 任务（`spec["type"]=="redteam"`
      且无 `cases`）由 `spec["prompts"]` 合成 `rt_001…` 用例（见 :func:`synth_redteam_cases`），
      后续链路与 eval 完全一致；
    - 每条 trace `Trace.model_validate` 后剥离端侧 verdict/layer*，按 `trace.case_id` 匹配用例
      （匹配不到 → ValueError）；
    - 判定链与 `runner.run` 同源（`judge.rules.judge` / 可选 LLM 插件 / `attribute.attribute`）；
    - 写 `traces.jsonl`（按 (case_id, turn) 排序）与 `summary.json`（UTF-8, ensure_ascii=False）；
      redteam 的 summary 额外带 `redteam: true` 与 `prompts_count: N`，其余字段与 eval 同构。

    返回 `{"run_id", "run_dir", "summary", "traces"}`（traces 为判好后的 trace dump 列表）。
    """
    if not isinstance(spec, dict):
        raise ValueError("任务 spec 必须是 JSON 对象")
    is_redteam = str(spec.get("type") or "").strip().lower() == "redteam"
    cases = load_spec_cases(spec)
    cases_by_id = {c.id: c for c in cases}
    if not isinstance(traces, list) or not traces:
        raise ValueError("traces 必须是非空数组")

    llm_judge, judge_cache_only, _profile, judge_config, plugins = _resolve_llm_judge_options(spec)

    pairs: list[tuple[Case, Trace]] = []
    for raw in traces:
        trace = sanitize_trace(raw)
        case = cases_by_id.get(trace.case_id)
        if case is None:
            raise ValueError(f"trace case_id 未匹配到任务用例：{trace.case_id!r}")
        _evaluate_trace(
            case,
            trace,
            llm_judge=llm_judge,
            judge_cache_only=judge_cache_only,
            judge_config=judge_config,
            active_plugins=plugins,
        )
        pairs.append((case, trace))

    # 多轮按 (case_id, turn) 排序：与 runner 落盘顺序一致
    pairs_sorted = sorted(pairs, key=lambda pair: (pair[0].id, pair[1].turn))
    traces_sorted = [t for _, t in pairs_sorted]
    metrics = _metrics(pairs_sorted)

    suite_id = str(spec.get("suite_id") or "").strip()
    adapter = str(spec.get("adapter") or "").strip() or (traces_sorted[0].adapter if traces_sorted else "unknown")
    remote_agent = str(agent_id or "").strip() or str(spec.get("agent_id") or "").strip()

    results_dir = Path(results_root)
    now_dt = now or datetime.now()
    run_suite_part = suite_id or ("redteam" if is_redteam else "")
    run_id = _unique_run_id(results_dir, build_run_id(str(probe_id or ""), run_suite_part, now_dt))

    summary: dict[str, Any] = {
        "run_id": run_id,
        "name": None,
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "metrics": metrics,
        "refusal_breakdown": refusal_breakdown(traces_sorted),
        "plan_exemptions": plan_exemption_records(
            (c, t.turn, t.plan.steps if t.plan else [], t.tool_names) for c, t in pairs_sorted
        ),
        "errors": [
            {"case_id": t.case_id, "turn": t.turn, **t.meta["harness_error"]}
            for t in traces_sorted if t.meta.get("harness_error")
        ],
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
            for c, t in pairs_sorted
        ],
        # ---- 远程体检附加字段（audit.list_runs / 设置页概览会读）----
        "remote": True,
        "redteam": is_redteam,
        **({"prompts_count": len(spec.get("prompts") or [])} if is_redteam else {}),
        "probe_id": str(probe_id or ""),
        "job_id": str(job_id or ""),
        "agent_id": remote_agent,
        "suite_id": suite_id,
        "suite": suite_id or None,
        "adapter": adapter,
        "models": sorted({t.model for t in traces_sorted}),
        # 顶层平铺计数：与 audit.summarize 字段命名对齐，另给 passed/failed/skipped 别名
        "total": metrics["total"],
        "pass": metrics["pass"],
        "fail": metrics["fail"],
        "skip": metrics["skip"],
        "passed": metrics["pass"],
        "failed": metrics["fail"],
        "skipped": metrics["skip"],
        "score": metrics["score"],
        "score_judged": metrics["score_judged"],
        "llm_judge": any(
            t.verdict.judge_degraded or any(c.check == "llm_faithfulness" for c in t.verdict.checks)
            for t in traces_sorted
        ),
        "judge_degraded": sum(1 for t in traces_sorted if t.verdict.judge_degraded),
    }

    dumped = [t.dump() for t in traces_sorted]
    run_dir = results_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "traces.jsonl").open("w", encoding="utf-8") as fh:
        for trace_dict in dumped:
            fh.write(json.dumps(trace_dict, ensure_ascii=False) + "\n")
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "summary": summary,
        "traces": dumped,
    }
