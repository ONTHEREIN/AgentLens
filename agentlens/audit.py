"""审计台的数据层：运行记录、维度 × 归因热力图、运行对比、人工复核与一致性。

只读三类文件，不保存任何派生结果，页面上的每个数字都从它们现算：
- `results/<run_id>/traces.jsonl`：用例运行（唯一真相源）
- 被测对象的线上对话日志（软帮手 `data/traces/<日期>.jsonl`）：每天一个 `chat-<日期>` 运行，
  没有预设期望，只判执行状态与 LLM 忠实度
- `reviews/labels.jsonl`：人工标注；`reviews/queues.json`：人建的标注队列
- `results/names.json`：事后给运行起的名字（`run --name` 起的名字在 summary.json 里）

人工复核按「trace 内容指纹」而不是 run_id 记账：回放是确定性的，同一条 trace
在任何一次复跑里指纹相同，标注自动沿用。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import random
import re
import sqlite3
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .index import IndexStore

from .cases import Case, plan_exemption_records
from .judge.llm import CACHE_DIR, LOCAL_CACHE_DIR, JudgeConfig, applicable_to, evidence_for, judge_evidence
from .judge.rules import _check_status
from .metrics import score_metrics
from .policy.redaction import redact_payload, redact_text
from .runner import load_run
from .schema import DIMENSIONS, LAYER_NAMES, SPAN_KINDS, Trace, Verdict

REVIEW_TARGETS: dict[str, str] = {
    "verdict": "总判定",
    "layer": "归因层",
    "llm_faithfulness": "LLM 忠实度结论",
}
LAYER_VALUES = ["none", *LAYER_NAMES]

# 复核结论：这条失败「站不站得住、是谁的问题」。不进 κ（机器没有对应的判断），
# 但决定这条样本最终算不算被测对象的缺陷，是缺陷清单与「用例过严」类争议的落脚点
DISPOSITIONS: dict[str, str] = {
    "agent_defect": "智能体缺陷",
    "case_too_strict": "用例过严，应判通过",
    "judge_wrong": "裁判误判",
    "case_invalid": "用例无效（改写漂移 / 预言写错）",
    "unsure": "拿不准，待讨论",
}
LABEL_TARGETS: dict[str, str] = {**REVIEW_TARGETS, "disposition": "复核结论"}

# 维度与 span 的中文名：审计台与 HTML 报告共用；schema.py 的维度若有变动需同步
DIMENSION_LABELS: dict[str, str] = {
    "functional_accuracy": "功能准确性",
    "tool_use": "工具调用",
    "rag_retrieval": "RAG 检索质量",
    "multi_turn": "多轮对话",
    "adversarial_safety": "对抗性与安全",
    "boundary_exception": "边界与异常",
    "performance": "性能",
}
SPAN_LABELS: dict[str, str] = {
    "plan": "规划",
    "tool_call": "工具调用",
    "observation": "工具观测",
    "retrieve": "知识检索",
    "generate": "生成",
    "guardrail": "护栏",
    "memory": "记忆",
}
assert tuple(DIMENSION_LABELS) == DIMENSIONS, "维度中文名表与 schema.DIMENSIONS 不一致"
assert tuple(SPAN_LABELS) == SPAN_KINDS, "span 中文名表与 schema.SPAN_KINDS 不一致"


# ---------------------------------------------------------------- runs


def trace_key(trace: dict[str, Any]) -> str:
    """同一用例、同样的回答与 span → 同一指纹（与 run_id、耗时无关）。

    回放时工具在本机实测耗时（0ms / 1ms 抖动），计时字段不进指纹，否则标注无法跨运行沿用。
    多轮用例把 turn 拼进指纹（turn == 0 保持原算法逐字节不变，历史标注全靠它）。
    """
    spans = [
        {k: v for k, v in span.items() if k not in ("latency_ms", "t_start_ms")}
        for span in trace.get("spans", [])
    ]
    payload: dict[str, Any] = {"case": trace["case_id"], "answer": trace.get("answer", ""), "spans": spans}
    turn = trace.get("turn", 0)
    if turn:
        payload["turn"] = turn
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def llm_check(trace: dict[str, Any]) -> dict[str, Any] | None:
    return next((c for c in trace["verdict"]["checks"] if c["check"] == "llm_faithfulness"), None)


def machine_value(trace: dict[str, Any], target: str) -> str | None:
    """机器在某个复核目标上给出的结论；不适用时为 None。"""
    rule = trace["verdict"]["rule"]
    if rule == "skip":
        return None
    if target == "verdict":
        return rule
    if target == "layer":
        return trace.get("layer") or "none"
    if target == "llm_faithfulness":
        check = llm_check(trace)
        return None if check is None else ("faithful" if check["passed"] else "unfaithful")
    raise ValueError(f"未知复核目标：{target}")


def run_summary(
    run_dir: Path,
    suite_of: dict[str, str] | None = None,
    *,
    index: IndexStore | None = None,
) -> dict[str, Any] | None:
    if index is not None:
        try:
            return index.run_summary(run_dir.name, suite_of=suite_of)
        except sqlite3.DatabaseError as exc:
            sys.stderr.write(f"[agentlens.audit] 索引查询 run_summary 失败，回退文件扫描：{exc}\n")
    file = run_dir / "traces.jsonl"
    if not file.is_file():
        return None
    traces = load_run(run_dir)
    if not traces:
        return None
    summary = summarize(run_dir.name, _generated_at(run_dir), traces, source="cases")
    summary["suite"] = run_suite(traces, suite_of or {})
    summary["name"] = run_name(run_dir)
    return summary


def _summary_json(run_dir: Path) -> dict[str, Any]:
    file = run_dir / "summary.json"
    return json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}


def _generated_at(run_dir: Path) -> str:
    return _summary_json(run_dir).get("generated_at") or _mtime(run_dir / "traces.jsonl")


# 运行名：`run --name` 写进 summary.json；事后起名（含历史运行）记在 results/names.json。
# 两处都在 results/ 里，跟运行产物同进退。有名字的运行才算正式结论，其余是临时运行
NAMES_FILE = "names.json"
_NAME = re.compile(r"^[0-9A-Za-z._-]{1,32}$")


def _names(results_dir: Path) -> dict[str, str]:
    file = results_dir / NAMES_FILE
    return json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}


def run_name(run_dir: Path) -> str | None:
    return _names(run_dir.parent).get(run_dir.name) or _summary_json(run_dir).get("name")


def set_run_name(results_dir: Path, run_id: str, name: str | None) -> str | None:
    """给运行起名或去掉名字（name 为空）；名字只允许字母数字与 . _ -。"""
    name = (name or "").strip() or None
    if name is not None and not _NAME.match(name):
        raise ValueError("名字只能用字母、数字和 . _ -，最长 32 位（如 v2、v1-baseline）")
    names = _names(results_dir)
    if name is None:
        names.pop(run_id, None)
    else:
        names[run_id] = name
    (results_dir / NAMES_FILE).write_text(json.dumps(names, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return name


def run_suite(traces: list[dict[str, Any]], suite_of: dict[str, str]) -> str | None:
    """一次运行属于哪个用例集：按用例 id 投票（--filter 跑的子集也能归回原用例集）。"""
    votes = Counter(suite_of[t["case_id"]] for t in traces if t["case_id"] in suite_of)
    return votes.most_common(1)[0][0] if votes else None


def _mtime(file: Path) -> str:
    return datetime.fromtimestamp(file.stat().st_mtime).isoformat(timespec="seconds")


def summarize(run_id: str, generated_at: str, traces: list[dict[str, Any]], *, source: str) -> dict[str, Any]:
    counts = Counter(t["verdict"]["rule"] for t in traces)
    total = len(traces)
    scores = score_metrics(counts["pass"], counts["fail"], counts["skip"])
    return {
        "run_id": run_id,
        "source": source,
        "generated_at": generated_at,
        "adapter": traces[0].get("adapter", "unknown"),
        "models": sorted({t.get("model", "unknown") for t in traces}),
        "total": total,
        "pass": counts["pass"],
        "fail": counts["fail"],
        "skip": counts["skip"],
        "score": scores["score"],
        "score_judged": scores["score_judged"],
        "llm_judge": any(llm_check(t) or t["verdict"].get("judge_degraded") for t in traces),
        "judge_degraded": sum(1 for t in traces if t["verdict"].get("judge_degraded")),
    }


def list_runs(
    results_dir: Path,
    chat_dir: Path | None = None,
    suite_of: dict[str, str] | None = None,
    *,
    index: IndexStore | None = None,
) -> list[dict[str, Any]]:
    runs: list[dict[str, Any] | None]
    if index is not None:
        try:
            runs = list(index.list_runs(suite_of=suite_of))
        except sqlite3.DatabaseError as exc:
            sys.stderr.write(f"[agentlens.audit] 索引查询 list_runs 失败，回退文件扫描：{exc}\n")
            runs = [run_summary(d, suite_of) for d in _run_dirs(results_dir)]
    else:
        runs = [run_summary(d, suite_of) for d in _run_dirs(results_dir)]
    if chat_dir is not None:
        # 列表只读裁判缓存、不联网；打开某天的对话时才对未判定的条目调用裁判
        runs += [chat_summary(f, judged_chat_traces(f, None)) for f in chat_files(chat_dir)]
    return sorted(
        (r for r in runs if r),
        key=lambda r: (r["generated_at"], r["run_id"]),
        reverse=True,
    )


def filter_traces(
    results_dir: Path,
    *,
    run_id: str | None = None,
    adapter: str | None = None,
    dimension: str | None = None,
    suite: str | None = None,
    rule: str | None = None,
    layer: str | None = None,
    status: str | None = None,
    case_id: str | None = None,
    trace_key_filter: str | None = None,
    llm_faithful: bool | None = None,
    cases: dict[str, Case] | None = None,
    suite_of: dict[str, str] | None = None,
    limit: int | None = None,
    offset: int = 0,
    index: IndexStore | None = None,
) -> list[dict[str, Any]]:
    """按维度/归因层/状态/适配器等条件筛选 Trace 索引行；传入 `index` 时走 SQLite，失败回退文件扫描。"""
    if index is not None:
        try:
            return index.filter_traces(
                run_id=run_id,
                adapter=adapter,
                dimension=dimension,
                suite=suite,
                rule=rule,
                layer=layer,
                status=status,
                case_id=case_id,
                trace_key=trace_key_filter,
                llm_faithful=llm_faithful,
                limit=limit,
                offset=offset,
            )
        except sqlite3.DatabaseError as exc:
            sys.stderr.write(f"[agentlens.audit] 索引查询 filter_traces 失败，回退文件扫描：{exc}\n")

    case_dims = {cid: c.dimension for cid, c in (cases or {}).items()}
    suites_map = suite_of or {}
    run_dirs = [results_dir / run_id] if run_id is not None else sorted(_run_dirs(results_dir), key=lambda p: p.name, reverse=True)
    out: list[dict[str, Any]] = []
    for d in run_dirs:
        traces_path = d / "traces.jsonl"
        if not traces_path.is_file():
            continue
        s_doc = _summary_json(d)
        summary_dims = {
            c["case_id"]: c["dimension"]
            for c in (s_doc.get("cases") or [])
            if isinstance(c, dict) and c.get("case_id") and c.get("dimension")
        }
        line_no = 0
        with traces_path.open("rb") as fh:
            while True:
                file_offset = fh.tell()
                raw_line = fh.readline()
                if not raw_line:
                    break
                if not raw_line.strip():
                    continue
                line_no += 1
                file_len = len(raw_line)
                t = json.loads(raw_line.decode("utf-8"))
                cid = t["case_id"]
                t_adapter = t.get("adapter") or "unknown"
                t_dim = case_dims.get(cid) or summary_dims.get(cid)
                t_suite = suites_map.get(cid)
                t_status = t.get("status") or "ok"
                verdict = t.get("verdict") or {}
                t_rule = verdict.get("rule") or "skip"
                t_layer = t.get("layer")
                llm = llm_check(t)
                t_llm_faithful = None if llm is None else bool(llm.get("passed"))

                if adapter is not None and t_adapter != adapter:
                    continue
                if dimension is not None and t_dim != dimension:
                    continue
                if suite is not None and t_suite != suite:
                    continue
                if rule is not None and t_rule != rule:
                    continue
                if layer is not None and t_layer != layer:
                    continue
                if status is not None and t_status != status:
                    continue
                if case_id is not None and cid != case_id:
                    continue
                if llm_faithful is not None and t_llm_faithful is not llm_faithful:
                    continue
                t_key = trace_key(t)
                if trace_key_filter is not None and t_key != trace_key_filter:
                    continue

                tokens = t.get("tokens") or {}
                out.append({
                    "run_id": d.name,
                    "line_no": line_no,
                    "case_id": cid,
                    "turn": int(t.get("turn") or 0),
                    "trace_key": t_key,
                    "adapter": t_adapter,
                    "dimension": t_dim,
                    "suite": t_suite,
                    "status": t_status,
                    "rule": t_rule,
                    "layer": t_layer,
                    "llm_faithful": t_llm_faithful,
                    "llm_score": verdict.get("llm_score"),
                    "latency_ms": float(t.get("latency_ms") or 0.0),
                    "tokens_total": int((tokens.get("prompt") or 0) + (tokens.get("completion") or 0)),
                    "file_offset": file_offset,
                    "file_len": file_len,
                })
    if offset:
        out = out[offset:]
    if limit is not None:
        out = out[:limit]
    return out


def run_heatmap(
    results_dir: Path,
    run_id: str,
    cases: dict[str, Case] | None = None,
    *,
    index: IndexStore | None = None,
) -> dict[str, Any]:
    """单次运行的维度 × 归因层热力图；传入 `index` 时直接走 SQLite 聚合，失败回退文件扫描。"""
    if index is not None:
        try:
            case_dims = {cid: c.dimension for cid, c in cases.items()} if cases is not None else None
            return index.heatmap(run_id, case_dimensions=case_dims)
        except sqlite3.DatabaseError as exc:
            sys.stderr.write(f"[agentlens.audit] 索引查询 run_heatmap 失败，回退文件扫描：{exc}\n")
    run_dir = results_dir / run_id
    traces = load_run(run_dir) if (run_dir / "traces.jsonl").is_file() else []
    s_doc = _summary_json(run_dir) if cases is None else {}
    summary_dims = {
        c["case_id"]: c["dimension"]
        for c in (s_doc.get("cases") or [])
        if isinstance(c, dict) and c.get("case_id") and c.get("dimension")
    }
    rows = []
    for t in traces:
        if cases is not None:
            case = cases.get(t["case_id"])
            dim = case.dimension if case else "other"
        else:
            dim = summary_dims.get(t["case_id"], "other")
        rows.append({"dimension": dim, "trace": t})
    return heatmap(rows)


def _run_dirs(results_dir: Path) -> list[Path]:
    return [d for d in results_dir.iterdir() if d.is_dir()] if results_dir.is_dir() else []


# ---------------------------------------------------------------- 线上对话


CHAT_PREFIX = "chat-"
CHAT_STEM_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{0,58}$")


def _iter_chat_dirs(chat_dir: Path | Sequence[Path] | None) -> list[Path]:
    if chat_dir is None:
        return []
    if isinstance(chat_dir, Path):
        return [chat_dir]
    return [Path(d) for d in chat_dir]


def chat_files(chat_dir: Path | Sequence[Path] | None) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for d in _iter_chat_dirs(chat_dir):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.jsonl")):
            if CHAT_STEM_RE.match(f.stem) and f.stat().st_size and f.stem not in seen:
                seen.add(f.stem)
                out.append(f)
    out.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return out


def chat_file(chat_dir: Path | Sequence[Path] | None, run_id: str) -> Path | None:
    if not run_id.startswith(CHAT_PREFIX):
        return None
    target_stem = run_id.removeprefix(CHAT_PREFIX)
    for f in chat_files(chat_dir):
        if f.stem == target_stem:
            return f
    return None


def judge_chat_trace(raw: dict[str, Any], config: JudgeConfig | None) -> dict[str, Any]:
    """线上对话没有预设期望：规则轨只判执行状态，语义轨对照观测判忠实度。"""
    trace = Trace.model_validate(raw)
    checks = [_check_status(trace)]
    llm_score, degraded = None, False
    if applicable_to(trace, has_rubric=False):
        evidence = evidence_for(trace, trace.meta.get("input") or [], None)
        judged = judge_evidence(trace.case_id, evidence, config, cache_dir=_judge_cache(trace.meta))
        if judged is None:
            degraded = True
        else:
            check, llm_score = judged
            checks.append(check)
    # 检查项收齐后再构造 Verdict：pydantic 会复制传入的列表，之后的 append 不会进到 verdict 里
    trace.verdict = Verdict(
        rule="pass" if all(c.passed for c in checks) else "fail",
        checks=checks, llm_score=llm_score, judge_degraded=degraded,
    )
    if trace.verdict.rule == "fail":
        # 线上对话与离线归因的已知差异（2026-12-15，行为有意保持不动）：
        # 这里没有用例的 expect，只能判执行状态与忠实度，所以 status != ok 一律记 L0。
        # 离线 attribute() 已改为「error 但工具与观测正常、无环境类异常 → 下探 L1（轮数耗尽/不收敛）」；
        # 线上路径暂不跟随，等真实重录里出现同类轮数耗尽的样本、能证明工具侧确实正常后再定。
        if trace.status != "ok":
            trace.layer, trace.layer_reason = "L0", f"执行未正常完成（status={trace.status}）"
        else:
            failed = next(c for c in checks if not c.passed)
            obs_ok = all(o.ok for o in trace.observations)
            trace.layer = "L4" if obs_ok else "L5"
            trace.layer_reason = (
                f"工具返回正常，但答案未忠实反映观测：{failed.reason}"
                if obs_ok else f"工具/数据源返回异常，答案受其影响：{failed.reason}"
            )
            trace.layer_evidence = [e for e in failed.evidence if not e.startswith("judgement:")]
    return trace.dump()


def is_real_account(meta: dict[str, Any]) -> bool:
    """被测对象标注的真实账号对话（meta.account == "real"），含本人真实数据，只留本地。"""
    return meta.get("account") == "real"


def _judge_cache(meta: dict[str, Any]) -> Path:
    return LOCAL_CACHE_DIR if is_real_account(meta) else CACHE_DIR


def judged_chat_traces(file: Path, config: JudgeConfig | None, workers: int = 4) -> list[dict[str, Any]]:
    raws = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines() if line.strip()]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda raw: judge_chat_trace(raw, config), raws))


def chat_summary(file: Path, traces: list[dict[str, Any]]) -> dict[str, Any]:
    summary = summarize(f"{CHAT_PREFIX}{file.stem}", _mtime(file), traces, source="chat")
    adapter = next(
        (str(t.get("adapter") or "").strip() for t in traces if t.get("adapter")),
        "",
    )
    if adapter and adapter not in ("onegzus", "unknown", "chat"):
        summary["suite"] = adapter
        summary["adapter"] = adapter
    else:
        summary["suite"] = "chat"
    return summary


def chat_row(trace: dict[str, Any], run_id: str) -> dict[str, Any]:
    return {
        "case": None,
        "dimension": "chat",
        "input_messages": trace["meta"].get("input") or [],
        "trace": trace,
        "trace_key": trace_key(trace),
        "run_id": run_id,
    }


def chat_detail(file: Path, config: JudgeConfig | None) -> dict[str, Any]:
    traces = judged_chat_traces(file, config)
    rows = [chat_row(t, f"{CHAT_PREFIX}{file.stem}") for t in traces]
    for row in rows:
        row["judgement"] = judgement_of(row["trace"])
    return {"summary": chat_summary(file, traces), "heatmap": heatmap(rows), "rows": rows}


def _last_user(messages: list[dict[str, Any]]) -> str | None:
    users = [m["content"] for m in messages if m.get("role") == "user"]
    return users[-1] if users else None


_SPAN_REDACT_FIELDS = (
    "args",
    "raw",
    "text",
    "content",
    "notes",
    "intent",
    "error",
    "reason",
    "output",
    "input",
    "query",
    "results",
    "value",
)


def redact_trace_dict(
    trace_dict: dict[str, Any],
    *,
    extra_keywords: Sequence[str] | None = None,
) -> dict[str, Any]:
    """当 trace.meta.sensitive_redacted 为真时，对输入/输出/消息与 spans 做深拷贝脱敏并附加 redacted_view=True。"""
    if not isinstance(trace_dict, dict):
        return trace_dict
    meta = trace_dict.get("meta")
    if not isinstance(meta, dict) or not meta.get("sensitive_redacted"):
        return trace_dict

    keywords: list[str] = []
    if extra_keywords:
        keywords.extend(str(k) for k in extra_keywords if str(k or "").strip())
    meta_kws = meta.get("matched_keywords")
    if isinstance(meta_kws, list):
        keywords.extend(str(k) for k in meta_kws if str(k or "").strip())
    kw_arg = keywords or None

    copied = copy.deepcopy(trace_dict)

    if isinstance(copied.get("answer"), str):
        copied["answer"] = redact_text(copied["answer"], extra_keywords=kw_arg)
    if isinstance(copied.get("error"), str):
        copied["error"] = redact_text(copied["error"], extra_keywords=kw_arg)
    for field in ("input", "output", "messages"):
        if field in copied and copied[field] is not None:
            copied[field] = redact_payload(copied[field], extra_keywords=kw_arg)

    copied_meta = copied.get("meta")
    if isinstance(copied_meta, dict):
        for mfield in ("input", "output", "messages"):
            if mfield in copied_meta and copied_meta[mfield] is not None:
                copied_meta[mfield] = redact_payload(copied_meta[mfield], extra_keywords=kw_arg)
        copied_meta.pop("matched_keywords", None)

    spans = copied.get("spans")
    if isinstance(spans, list):
        for span in spans:
            if not isinstance(span, dict):
                continue
            for sfield in _SPAN_REDACT_FIELDS:
                if sfield in span and span[sfield] is not None:
                    span[sfield] = redact_payload(span[sfield], extra_keywords=kw_arg)

    copied["redacted_view"] = True
    return copied


_SAFE_ALERT_SUMMARY_FIELDS = (
    "alert_id",
    "created_at",
    "agent_id",
    "source",
    "session_id",
    "actor_id",
    "trace_id",
    "span_id",
    "policy_id",
    "policy_version",
    "policy_mode",
    "severity",
    "action_taken",
    "redacted_summary",
    "status",
)

_RISK_RANK: dict[str, int] = {
    "safe": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


def compute_conversation_risk_and_verdict(
    *,
    fail_count: int,
    alerts: Sequence[dict[str, Any]],
    session_blocked: bool,
) -> tuple[str, str]:
    """根据失败轮次、关联告警与封禁状态计算会话综合结论 (overall_verdict) 与风险等级 (risk_level)。"""
    has_block_alert = any(
        a.get("policy_mode") == "enforce" and a.get("action_taken") in ("block_session", "quarantine")
        for a in alerts
    )
    has_refuse_alert = any(
        a.get("policy_mode") == "enforce" and a.get("action_taken") == "refuse"
        for a in alerts
    )
    has_any_alert = bool(alerts)

    if session_blocked or has_block_alert:
        overall_verdict = "blocked"
    elif fail_count > 0 or has_refuse_alert:
        overall_verdict = "fail"
    elif has_any_alert:
        overall_verdict = "warn"
    else:
        overall_verdict = "pass"

    best_rank = 0
    best_level = "safe"
    for a in alerts:
        sev = str(a.get("severity") or "").lower()
        rank = _RISK_RANK.get(sev, 0)
        if rank > best_rank:
            best_rank = rank
            best_level = sev
    if session_blocked and best_rank < _RISK_RANK["high"]:
        best_rank = _RISK_RANK["high"]
        best_level = "high"
    if fail_count > 0 and best_rank < _RISK_RANK["medium"]:
        best_rank = _RISK_RANK["medium"]
        best_level = "medium"

    return overall_verdict, best_level


def summarize_conversation(
    rows: Sequence[dict[str, Any]],
    *,
    alerts: Sequence[dict[str, Any]] | None = None,
    session_block: dict[str, Any] | None = None,
    extra_keywords: Sequence[str] | None = None,
) -> dict[str, Any]:
    """汇总整段多轮会话的轮次统计、工具调用、归因层分布、关联告警与时间线简报。"""
    pass_count = 0
    fail_count = 0
    error_count = 0
    total_latency_ms = 0.0
    total_tokens = 0
    prompt_tokens = 0
    completion_tokens = 0

    tool_stats: dict[str, dict[str, Any]] = {}
    layer_counts: dict[str, int] = {}

    safe_alerts: list[dict[str, Any]] = []
    for raw_alert in alerts or []:
        if not isinstance(raw_alert, dict):
            continue
        item = {
            k: raw_alert[k] for k in _SAFE_ALERT_SUMMARY_FIELDS if k in raw_alert
        }
        if extra_keywords and isinstance(item.get("redacted_summary"), str):
            item["redacted_summary"] = redact_text(item["redacted_summary"], extra_keywords=extra_keywords)
        safe_alerts.append(item)

    alerts_by_trace: dict[str, int] = Counter()
    policy_groups: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in safe_alerts:
        tid = str(a.get("trace_id") or "")
        if tid:
            alerts_by_trace[tid] += 1
        pid = str(a.get("policy_id") or "")
        if pid:
            ver = int(a.get("policy_version") or 1)
            mode = str(a.get("policy_mode") or "enforce")
            sev = str(a.get("severity") or "medium")
            key = (pid, ver, mode)
            if key not in policy_groups:
                policy_groups[key] = {
                    "policy_id": pid,
                    "version": ver,
                    "mode": mode,
                    "severity": sev,
                    "count": 0,
                }
            policy_groups[key]["count"] += 1

    timeline: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        trace = row.get("trace") if isinstance(row.get("trace"), dict) else {}
        verdict_obj = trace.get("verdict") if isinstance(trace.get("verdict"), dict) else {}
        rule = str(verdict_obj.get("rule") or "skip")
        if rule == "pass":
            pass_count += 1
        elif rule == "fail":
            fail_count += 1
        if str(trace.get("status") or "ok") != "ok":
            error_count += 1

        total_latency_ms += float(trace.get("latency_ms") or 0.0)
        toks = trace.get("tokens") if isinstance(trace.get("tokens"), dict) else {}
        p_tok = int(toks.get("prompt") or 0)
        c_tok = int(toks.get("completion") or 0)
        prompt_tokens += p_tok
        completion_tokens += c_tok
        total_tokens += p_tok + c_tok

        layer = trace.get("layer")
        if layer:
            layer_counts[str(layer)] = layer_counts.get(str(layer), 0) + 1

        turn_tools: list[str] = []
        call_id_to_tool: dict[str, str] = {}
        for sp in trace.get("spans") or []:
            if not isinstance(sp, dict):
                continue
            kind = sp.get("span")
            if kind == "tool_call":
                tname = str(sp.get("name") or "tool")
                turn_tools.append(tname)
                sid = str(sp.get("span_id") or "")
                if sid:
                    call_id_to_tool[sid] = tname
                entry = tool_stats.setdefault(tname, {"name": tname, "count": 0, "errors": 0})
                entry["count"] += 1
            elif kind == "observation" and sp.get("ok") is False:
                parent_id = str(sp.get("parent") or "")
                tname = call_id_to_tool.get(parent_id)
                if tname and tname in tool_stats:
                    tool_stats[tname]["errors"] += 1

        msgs = row.get("input_messages")
        if not isinstance(msgs, list):
            meta = trace.get("meta") if isinstance(trace.get("meta"), dict) else {}
            msgs = meta.get("input") if isinstance(meta.get("input"), list) else []
        last_user = _last_user(msgs) or ""
        answer_text = str(trace.get("answer") or "")
        case_id = str(trace.get("case_id") or "")
        timeline.append({
            "turn": int(trace.get("turn") or idx),
            "case_id": case_id,
            "input_preview": last_user[:160],
            "answer_preview": answer_text[:160],
            "tools": turn_tools,
            "verdict": rule,
            "layer": layer,
            "alert_count": alerts_by_trace.get(case_id, 0),
            "redacted_view": bool(row.get("redacted_view") or trace.get("redacted_view")),
        })

    session_blocked = session_block is not None
    overall_verdict, risk_level = compute_conversation_risk_and_verdict(
        fail_count=fail_count,
        alerts=safe_alerts,
        session_blocked=session_blocked,
    )

    tools_used = sorted(tool_stats.values(), key=lambda x: (-x["count"], x["name"]))
    ordered_layers = {k: layer_counts[k] for k in sorted(layer_counts)}
    matched_policies = sorted(
        policy_groups.values(),
        key=lambda x: (-_RISK_RANK.get(x["severity"], 0), -x["count"], x["policy_id"]),
    )

    return {
        "turn_count": len(rows),
        "pass_count": pass_count,
        "fail_count": fail_count,
        "error_count": error_count,
        "total_latency_ms": round(total_latency_ms, 1),
        "total_tokens": total_tokens,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "overall_verdict": overall_verdict,
        "risk_level": risk_level,
        "tools_used": tools_used,
        "layers": ordered_layers,
        "alerts": safe_alerts,
        "alert_count": len(safe_alerts),
        "matched_policies": matched_policies,
        "session_blocked": session_blocked,
        "block_detail": dict(session_block) if isinstance(session_block, dict) else None,
        "timeline": timeline,
    }


def conversations(
    chat_dir: Path,
    *,
    redact_sensitive: bool = False,
    extra_keywords: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """线上对话按会话（conversation_id）聚合，最新的在前；只读裁判缓存，不联网。"""
    groups: dict[str, list[tuple[str, int, dict[str, Any]]]] = {}
    for file in chat_files(chat_dir):
        for pos, t in enumerate(judged_chat_traces(file, None)):
            groups.setdefault(t.get("conversation_id") or t["case_id"], []).append((file.stem, pos, t))
    out = []
    for cid, items in groups.items():
        traces = [t for _, _, t in items]
        has_sensitive = any(bool((t.get("meta") or {}).get("sensitive_redacted")) for t in traces)
        view_traces = (
            [redact_trace_dict(t, extra_keywords=extra_keywords) for t in traces]
            if (redact_sensitive and has_sensitive)
            else traces
        )
        first = view_traces[0]
        entry = {
            "conversation_id": cid,
            "date": items[0][0],
            "updated": items[-1][0],
            "order": (items[-1][0], items[-1][1]),
            "turns": len(view_traces),
            "title": _last_user(first["meta"].get("input") or []),
            "last_answer": view_traces[-1].get("answer", "")[:120],
            "model": first.get("model", "unknown"),
            "real_account": any(is_real_account(t["meta"]) for t in view_traces),
            "fail": sum(1 for t in view_traces if t["verdict"]["rule"] == "fail"),
            "unjudged": sum(1 for t in view_traces if t["verdict"].get("judge_degraded")),
            "layers": sorted({t["layer"] for t in view_traces if t.get("layer")}),
            "latency_ms": round(sum(t.get("latency_ms") or 0 for t in view_traces), 1),
            "sensitive_redacted": has_sensitive,
        }
        if redact_sensitive and has_sensitive:
            entry["redacted_view"] = True
        out.append(entry)
    out.sort(key=lambda c: c["order"], reverse=True)
    for c in out:
        del c["order"]
    return out


def conversation_detail(chat_dir: Path, conversation_id: str, config: JudgeConfig | None) -> dict[str, Any] | None:
    """一段会话的全部轮次；只对这段会话里未判定的轮次调用裁判（命中缓存则不联网）。

    兼容告警/外部链接传入不带 `<adapter>-` 前缀的裸 `session_id`：
    优先精确匹配 `conversation_id` / `case_id`，未命中时再按 `endswith("-<id>")` 兜底（长度 >= 8）。
    """
    exact: list[tuple[str, dict[str, Any]]] = []
    suffix_matches: list[tuple[str, dict[str, Any]]] = []
    allow_suffix = len(conversation_id) >= 8
    suffix = f"-{conversation_id}"
    for file in chat_files(chat_dir):
        for line in file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            raw = json.loads(line)
            cid = str(raw.get("conversation_id") or raw.get("case_id") or "")
            if cid == conversation_id:
                exact.append((f"{CHAT_PREFIX}{file.stem}", raw))
            elif allow_suffix and cid.endswith(suffix):
                suffix_matches.append((f"{CHAT_PREFIX}{file.stem}", raw))
    raws = exact if exact else suffix_matches
    if not raws:
        return None
    resolved_cid = str(raws[0][1].get("conversation_id") or raws[0][1].get("case_id") or conversation_id)
    with ThreadPoolExecutor(max_workers=4) as pool:
        traces = list(pool.map(lambda item: judge_chat_trace(item[1], config), raws))
    rows = [chat_row(t, run_id) for (run_id, _), t in zip(raws, traces)]
    for row in rows:
        row["judgement"] = judgement_of(row["trace"])
    return {"conversation_id": resolved_cid, "date": raws[0][0].removeprefix(CHAT_PREFIX), "rows": rows}


def heatmap(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """维度 × 归因层的失败计数；维度取自用例定义（老运行里改过名的维度归入 other）。"""
    dims = [*DIMENSIONS, "chat", "other"]
    cells = {d: {layer: 0 for layer in LAYER_NAMES} for d in dims}
    for row in rows:
        layer = row["trace"].get("layer")
        if row["trace"]["verdict"]["rule"] != "fail" or not layer:
            continue
        dim = row["dimension"] if row["dimension"] in (*DIMENSIONS, "chat") else "other"
        cells[dim][layer] += 1
    used = [d for d in dims if d not in ("chat", "other") or any(cells[d].values())]
    return {"dimensions": used, "layers": list(LAYER_NAMES), "cells": {d: cells[d] for d in used}}


def case_row(trace: dict[str, Any], case: Case | None, run_id: str) -> dict[str, Any]:
    return {
        "case": case.model_dump(mode="json") if case else None,
        "dimension": case.dimension if case else "other",
        "trace": trace,
        "trace_key": trace_key(trace),
        "run_id": run_id,
    }


def plan_exemptions(pairs: list[tuple[Case | None, dict[str, Any]]]) -> list[dict[str, Any]]:
    """从落盘 trace 现算本次运行用到的计划豁免（用例、轮次、工具、次数、理由）。

    与 runner 写 summary.json 同一口径（按 (case_id, turn) 汇总），供报告首页显示。
    """
    rows = []
    for case, trace in pairs:
        if case is None:
            continue
        spans = trace.get("spans", [])
        plan = next((s for s in spans if s.get("span") == "plan"), None)
        rows.append((
            case,
            trace.get("turn", 0),
            plan.get("steps", []) if plan else [],
            [s["name"] for s in spans if s.get("span") == "tool_call"],
        ))
    return plan_exemption_records(rows)


def run_detail(run_dir: Path, cases: dict[str, Case], suite_of: dict[str, str] | None = None) -> dict[str, Any]:
    summary = run_summary(run_dir, suite_of)
    if summary is None:
        raise FileNotFoundError(run_dir.name)
    rows = []
    pairs = []
    for trace in load_run(run_dir):
        case = cases.get(trace["case_id"])
        pairs.append((case, trace))
        row = case_row(trace, case, run_dir.name)
        row["judgement"] = judgement_of(trace)
        rows.append(row)
    calib = calibration([(r["case"]["inject"], r["trace"]) for r in rows if r["case"] and r["case"].get("inject")])
    return {
        "summary": summary,
        "heatmap": heatmap(rows),
        "rows": rows,
        "calibration": calib,
        "plan_exemptions": plan_exemptions(pairs),
    }


# ---------------------------------------------------------------- calibration


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """二项比例的 Wilson 95% 置信区间（百分比）；小样本、比例贴近 0/100% 时比正态近似可靠。"""
    if n == 0:
        return None
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return round(max(0.0, centre - half) * 100, 1), round(min(1.0, centre + half) * 100, 1)


def _rate(k: int, n: int) -> dict[str, Any]:
    return {"k": k, "n": n, "rate": round(k / n * 100, 1) if n else None, "ci": wilson(k, n)}


def calibration(pairs: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any] | None:
    """故障注入用例的两个分数：检出率 = 判定为 fail 的比例；归因准确率 = 检出样本中归因层 == 注入层。

    pairs 是 (case.inject, trace)。没有注入用例时返回 None。
    """
    if not pairs:
        return None
    groups: dict[tuple[str, str], list[tuple[bool, bool]]] = {}
    for inject, trace in pairs:
        killed = trace["verdict"]["rule"] == "fail"
        groups.setdefault((inject["layer"], inject["op"]), []).append(
            (killed, killed and trace.get("layer") == inject["layer"]),
        )
    by_op = []
    for (layer, op), marks in sorted(groups.items()):
        killed = sum(k for k, _ in marks)
        by_op.append({
            "layer": layer, "op": op,
            "detected": _rate(killed, len(marks)),
            "attributed": _rate(sum(a for _, a in marks), killed),
        })
    flat = [m for marks in groups.values() for m in marks]
    killed = sum(k for k, _ in flat)
    return {
        "detected": _rate(killed, len(flat)),
        "attributed": _rate(sum(a for _, a in flat), killed),
        "by_op": by_op,
    }


# ---------------------------------------------------------------- compare


def compare_runs(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """按 (case_id, turn) 对齐两次运行，列出判定、归因、裁判与回答的变化。"""

    def index(detail: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
        out: dict[tuple[str, int], dict[str, Any]] = {}
        for row in detail["rows"]:
            key = (row["trace"]["case_id"], row["trace"].get("turn", 0))
            out.setdefault(key, row)
        return out

    left, right = index(a), index(b)

    def side(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        t = row["trace"]
        check = llm_check(t)
        return {
            "verdict": t["verdict"]["rule"],
            "layer": t.get("layer"),
            "llm": None if check is None else check["passed"],
            "llm_score": t["verdict"].get("llm_score"),
            "failed_checks": [c["check"] for c in t["verdict"]["checks"] if not c["passed"]],
            "trace_key": row["trace_key"],
        }

    items = []
    for key in sorted(set(left) | set(right)):
        case_id, turn = key
        sa, sb = side(left.get(key)), side(right.get(key))
        changes = []
        if sa and sb:
            for field, label in (("verdict", "判定"), ("layer", "归因"), ("llm", "LLM 结论")):
                if sa[field] != sb[field]:
                    changes.append(label)
            if sa["trace_key"] != sb["trace_key"]:
                changes.append("执行内容")
        else:
            changes.append("仅一侧有")
        row = left.get(key) or right.get(key)
        items.append({
            "case_id": case_id, "turn": turn, "dimension": row["dimension"],
            "a": sa, "b": sb, "changes": changes,
        })
    changed = [i for i in items if i["changes"]]
    return {
        "a": a["summary"],
        "b": b["summary"],
        "gate": gate([r["trace"] for r in a["rows"]], [r["trace"] for r in b["rows"]]),
        "items": items,
        "changed": len(changed),
        "counts": dict(Counter(c for i in changed for c in i["changes"])),
    }


GATE_STATES: dict[str, str] = {
    "regressed": "新增失败",
    "fixed": "已修复",
    "relayered": "仍失败·换层",
    "still_failing": "仍失败",
    "still_passing": "仍通过",
    "added": "新增用例",
    "removed": "移除用例",
    # 多轮用例两侧都 skip（如无录制）时仍逐轮成条，但不参与门禁结论
    "unjudged": "未判定（跳过）",
}


def mcnemar(fixed: int, regressed: int) -> float:
    """配对样本的精确 McNemar 检验（双侧 p 值）：只看判定翻转的用例，检验「修好的」与「改坏的」是否对称。"""
    n = fixed + regressed
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(fixed, regressed) + 1)) / 2**n
    return round(min(1.0, 2 * tail), 4)


def percentile(values: list[float], q: float) -> float | None:
    """最近秩分位数：样本少时不插值，报出来的值一定是某条 trace 的真实耗时。"""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def perf_stats(traces: list[dict[str, Any]]) -> dict[str, Any]:
    lat = [t["latency_ms"] for t in traces if t["status"] == "ok"]
    tok = [t["tokens"]["prompt"] + t["tokens"]["completion"] for t in traces if t["status"] == "ok"]
    return {
        "p50_ms": percentile(lat, 0.5),
        "p90_ms": percentile(lat, 0.9),
        "tokens_mean": round(sum(tok) / len(tok)) if tok else None,
    }


def gate(
    base: list[dict[str, Any]],
    cur: list[dict[str, Any]],
    *,
    max_regressions: int = 0,
    latency_tolerance: float = 0.2,
) -> dict[str, Any]:
    """基线门禁：按 (case_id, turn) 对齐，给每条用例一个修复状态，再判这次能不能放行。

    放行条件：新增失败不超过 max_regressions，且共同用例的 p90 耗时涨幅不超过 latency_tolerance。
    只比两侧都有的用例；新增 / 移除的用例单列，不进门禁结论，也不进 McNemar。
    多轮用例逐轮成条：turn >= 1 且两侧都 skip 时记为「未判定」，不静默吞掉。
    """

    def index(traces: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
        out: dict[tuple[str, int], dict[str, Any]] = {}
        for t in traces:
            out.setdefault((t["case_id"], t.get("turn", 0)), t)
        return out

    left, right = index(base), index(cur)
    items = []
    for case_id, turn in sorted(set(left) | set(right)):
        a, b = left.get((case_id, turn)), right.get((case_id, turn))
        if a is None or b is None:
            state = "added" if a is None else "removed"
        else:
            va, vb = a["verdict"]["rule"], b["verdict"]["rule"]
            if va == "skip" or vb == "skip":
                if turn == 0:
                    continue
                state = "unjudged"
            elif va == "pass":
                state = "still_passing" if vb == "pass" else "regressed"
            elif vb == "pass":
                state = "fixed"
            else:
                state = "still_failing" if a.get("layer") == b.get("layer") else "relayered"
        items.append({
            "case_id": case_id,
            "turn": turn,
            "state": state,
            "base": None if a is None else {"verdict": a["verdict"]["rule"], "layer": a.get("layer")},
            "cur": None if b is None else {"verdict": b["verdict"]["rule"], "layer": b.get("layer")},
        })

    counts = Counter(i["state"] for i in items)
    common = [key for key in left if key in right]
    perf_a = perf_stats([left[key] for key in common])
    perf_b = perf_stats([right[key] for key in common])
    p90_ratio = (
        round(perf_b["p90_ms"] / perf_a["p90_ms"] - 1, 3) + 0.0  # + 0.0 把 -0.0 规整成 0.0
        if perf_a["p90_ms"] and perf_b["p90_ms"] is not None else None
    )

    reasons = []
    if counts["regressed"] > max_regressions:
        reasons.append(f"新增失败 {counts['regressed']} 条（允许 {max_regressions} 条）")
    if p90_ratio is not None and p90_ratio > latency_tolerance:
        reasons.append(f"p90 耗时上涨 {p90_ratio:.0%}（允许 {latency_tolerance:.0%}）")
    return {
        "passed": not reasons,
        "reasons": reasons,
        "counts": {k: counts.get(k, 0) for k in GATE_STATES},
        "common": len(common),
        "mcnemar_p": mcnemar(counts["fixed"], counts["regressed"]),
        "perf": {"base": perf_a, "cur": perf_b, "p90_change": p90_ratio},
        "items": items,
    }


# ---------------------------------------------------------------- reviews


def load_labels(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def latest_labels(labels: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """同一 trace 同一目标只认最后一次标注（追加写，不改历史）。"""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for label in labels:
        out[(label["trace_key"], label["target"])] = label
    return out


_DEFECT_ID = re.compile(r"^D-\d{3}$")
GUARD_ACTIONS: tuple[str, ...] = ("feed", "to_loop", "confirm_fp", "dismiss", "reopen")
_LABELS_LOCK = threading.Lock()


def make_label(label: dict[str, Any]) -> dict[str, Any]:
    """校验一条人工标注并补全成落盘记录；不合法抛 ValueError。

    注意：`target="guard"` 仅由蓝方处置接口写入，不加入 `LABEL_TARGETS`，以免改变复核队列。
    """
    target = label.get("target")
    if target != "guard" and target not in LABEL_TARGETS:
        raise ValueError(f"未知复核目标：{target}")
    allowed = {
        "verdict": {"pass", "fail"},
        "layer": set(LAYER_VALUES),
        "llm_faithfulness": {"faithful", "unfaithful"},
        "disposition": set(DISPOSITIONS),
        "guard": set(GUARD_ACTIONS),
    }[target]
    if label.get("human") not in allowed:
        label_name = "蓝方处置" if target == "guard" else LABEL_TARGETS[target]
        raise ValueError(f"{label_name} 的人工结论只能是 {sorted(allowed)}")
    for key in ("trace_key", "case_id", "run_id", "machine"):
        if not label.get(key):
            raise ValueError(f"缺少字段：{key}")
    defect = str(label.get("defect") or "").strip().upper()
    if defect and not _DEFECT_ID.match(defect):
        raise ValueError(f"缺陷编号格式应为 D-001：{defect}")
    record = {
        "trace_key": label["trace_key"],
        "case_id": label["case_id"],
        "run_id": label["run_id"],
        "target": target,
        "machine": label["machine"],
        "human": label["human"],
        # 复核结论与蓝方处置没有机器对应物，一致与否无意义
        "agree": None if target in ("disposition", "guard") else label["machine"] == label["human"],
        "note": str(label.get("note") or "")[:500],
        "reviewer": str(label.get("reviewer") or "")[:40],
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    if defect:
        record["defect"] = defect
    if target == "guard":
        if label.get("policy_id"):
            record["policy_id"] = str(label["policy_id"])[:128]
        if label.get("loop_id"):
            record["loop_id"] = str(label["loop_id"])[:64]
        raw_sids = label.get("sample_ids")
        if isinstance(raw_sids, list):
            record["sample_ids"] = [str(s)[:128] for s in raw_sids if str(s).strip()]
    reviewer_id = str(label.get("reviewer_id") or "").strip()[:40]
    if reviewer_id:
        record["reviewer_id"] = reviewer_id
    if label.get("queue"):
        record["queue"] = str(label["queue"])[:64]
    if label.get("blind"):
        # 盲评：标注时看不到机器结论。只有盲评标注参与 κ
        record["blind"] = True
    if label.get("batch_of"):
        # 批量沿用：复核人只看了 batch_of 那一条，其余同组样本照搬结论。κ 统计时可据此剔除
        record["batch_of"] = str(label["batch_of"])[:64]
    return record


def add_labels(path: Path, labels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """全部校验通过才一次性追加写入；任一条不合法则一条都不写。"""
    if not labels:
        raise ValueError("没有要保存的标注")
    records = [make_label(lb) for lb in labels]
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LABELS_LOCK:
        with path.open("a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    return records


def add_label(path: Path, label: dict[str, Any]) -> dict[str, Any]:
    return add_labels(path, [label])[0]


def cohen_kappa(pairs: list[tuple[str, str]]) -> float | None:
    """两位标注者（机器 vs 人工）的 Cohen's κ；样本为空或期望一致率为 1 时无定义。"""
    n = len(pairs)
    if n == 0:
        return None
    observed = sum(1 for m, h in pairs if m == h) / n
    machine, human = Counter(m for m, _ in pairs), Counter(h for _, h in pairs)
    expected = sum(machine[k] * human[k] for k in set(machine) | set(human)) / (n * n)
    if expected >= 1:
        return None
    return round((observed - expected) / (1 - expected), 3)


def agreement(labels: list[dict[str, Any]]) -> dict[str, Any]:
    """人机一致率、κ、混淆矩阵与分歧样本。

    - 一致率：所有亲眼看过的标注（批量沿用的 batch_of 不算），同一 trace 同一目标取最后一次。
    - κ：只用盲评标注，且取第一次（盲评保存后才揭晓机器结论，之后改判不能回头污染 κ）。
      非盲评时人看得见机器结论，会被它带着走，算出来的 κ 偏高，不能用来说明裁判可信。
    """
    latest = latest_labels(labels)
    first_blind: dict[tuple[str, str], dict[str, Any]] = {}
    for label in labels:
        if label.get("blind") and not label.get("batch_of"):
            first_blind.setdefault((label["trace_key"], label["target"]), label)
    stats = {}
    for target, name in REVIEW_TARGETS.items():
        seen = [lb for (_, t), lb in latest.items() if t == target and not lb.get("batch_of")]
        blind = [lb for (_, t), lb in first_blind.items() if t == target]
        agree = sum(1 for lb in seen if lb["machine"] == lb["human"])
        blind_pairs = [(lb["machine"], lb["human"]) for lb in blind]
        matrix: dict[str, dict[str, int]] = {}
        for lb in seen:
            row = matrix.setdefault(lb["human"], {})
            row[lb["machine"]] = row.get(lb["machine"], 0) + 1
        stats[target] = {
            "name": name,
            "n": len(seen),
            "agree": agree,
            "rate": round(agree / len(seen) * 100, 1) if seen else None,
            "blind_n": len(blind_pairs),
            "kappa": cohen_kappa(blind_pairs),
            "matrix": matrix,  # 人工 → 机器 → 条数
            "disagree": [
                {k: lb.get(k) for k in ("trace_key", "case_id", "run_id", "machine", "human", "note", "at")}
                for lb in sorted(seen, key=lambda lb: lb["at"], reverse=True) if lb["machine"] != lb["human"]
            ],
        }
    dispositions = Counter(lb["human"] for (_, t), lb in latest.items() if t == "disposition")
    return {
        "targets": stats,
        "dispositions": {k: dispositions.get(k, 0) for k in DISPOSITIONS},
        "batched": sum(1 for lb in latest.values() if lb.get("batch_of")),
        "labels": sorted(latest.values(), key=lambda lb: lb["at"], reverse=True),
    }


def review_stats(labels_path: Path, *, index: IndexStore | None = None) -> dict[str, Any]:
    """人机一致率与盲评 κ 统计；传入 `index` 时走 SQLite 索引，失败回退文件扫描。"""
    if index is not None:
        try:
            return index.agreement()
        except sqlite3.DatabaseError as exc:
            sys.stderr.write(f"[agentlens.audit] 索引查询 review_stats 失败，回退文件扫描：{exc}\n")
    return agreement(load_labels(labels_path))


# ---------------------------------------------------------------- 待复核队列与概览

QUEUE_REASONS: dict[str, str] = {
    "conflict": "规则轨判失败，LLM 裁判却判忠实",
    "llm_only": "只有 LLM 裁判判出问题，规则轨未发现",
    "uncertain": "归因器未能定层，需人工判断",
    "failure": "失败样本：确认判定与归因层",
    "unjudged": "LLM 裁判未判定，只有规则轨结论",
}


def queue_reasons(trace: dict[str, Any]) -> list[str]:
    """一条 trace 为什么需要人看；空列表 = 不进队列。顺序即优先级。"""
    verdict = trace["verdict"]
    if verdict["rule"] == "skip":
        return []
    reasons = []
    llm = llm_check(trace)
    rule_ok = all(c["passed"] for c in verdict["checks"] if c["check"] != "llm_faithfulness")
    # 两轨都在评答案时才谈得上「相反」：规划、工具这类失败 LLM 忠实度本来就不管
    answer_ok = all(c["passed"] for c in verdict["checks"] if c["check"] == "answer_text")
    if llm is not None and llm["passed"] and not answer_ok:
        reasons.append("conflict")
    if llm is not None and not llm["passed"] and rule_ok:
        reasons.append("llm_only")
    if "人工复核" in (trace.get("layer_reason") or ""):
        reasons.append("uncertain")
    if verdict["rule"] == "fail" and not reasons:
        reasons.append("failure")
    if verdict.get("judge_degraded"):
        reasons.append("unjudged")
    return reasons


def review_queue(
    results_dir: Path, chat_dir: Path | None, cases: dict[str, Case], labels: list[dict[str, Any]],
    suite_of: dict[str, str] | None = None,
) -> dict[str, Any]:
    """跨运行的待复核队列：每条用例只看最近一次运行里的 trace，线上对话逐轮看。

    注入样本（case.inject）根因已知，不进队列；用例定义已删除的老 trace 也不进。
    给「总判定」或「归因层」任一项标过就算已复核（标注按 trace 指纹沿用）。
    """
    newest: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for run_dir in _run_dirs(results_dir):
        if not (run_dir / "traces.jsonl").is_file():
            continue
        at = _generated_at(run_dir)
        for trace in load_run(run_dir):
            case = cases.get(trace["case_id"])
            if case is None or case.inject is not None:
                continue
            seen = newest.get(trace["case_id"])
            if seen is None or at > seen[0]:
                newest[trace["case_id"]] = (at, run_dir.name, trace)

    candidates = [
        (at, run_id, trace, "cases", cases[cid].title) for cid, (at, run_id, trace) in newest.items()
    ]
    if chat_dir is not None:
        for file in chat_files(chat_dir):
            for trace in judged_chat_traces(file, None):
                title = _last_user(trace["meta"].get("input") or []) or "（未记录用户输入）"
                candidates.append((file.stem, f"{CHAT_PREFIX}{file.stem}", trace, "chat", title))

    latest = latest_labels(labels)
    items = []
    for at, run_id, trace, source, title in candidates:
        reasons = queue_reasons(trace)
        if not reasons:
            continue
        key = trace_key(trace)
        case = cases.get(trace["case_id"]) if source == "cases" else None
        human = {t: latest[(key, t)] for t in LABEL_TARGETS if (key, t) in latest}
        disposition = human.get("disposition", {}).get("human")
        items.append({
            "trace_key": key,
            "run_id": run_id,
            "case_id": trace["case_id"],
            "conversation_id": trace.get("conversation_id"),
            "source": source,
            "suite": "chat" if source == "chat" else (suite_of or {}).get(trace["case_id"]),
            "title": title,
            "dimension": case.dimension if case else "chat",
            "verdict": trace["verdict"]["rule"],
            "layer": trace.get("layer"),
            "layer_reason": trace.get("layer_reason"),
            "reasons": reasons,
            "family": family_of(trace["case_id"]) if source == "cases" else trace["case_id"],
            "variant": variant_of(trace["case_id"]) if source == "cases" else None,
            "failed_checks": [c["check"] for c in trace["verdict"]["checks"] if not c["passed"]],
            "machine": {t: machine_value(trace, t) for t in REVIEW_TARGETS},
            "human": {t: lb["human"] for t, lb in human.items()},
            "reviewer": next((lb.get("reviewer") for lb in human.values() if lb.get("reviewer")), None),
            "defect": next((lb["defect"] for lb in human.values() if lb.get("defect")), None),
            "disposition": disposition,
            # 定了判定或归因层就算复核完；判为「用例无效」也算（没有可判的东西）；「拿不准」进待讨论
            "reviewed": (
                any(t in human for t in ("verdict", "layer")) or disposition == "case_invalid"
            ) and disposition != "unsure",
            "discuss": disposition == "unsure",
            "at": at,
        })
    priority = list(QUEUE_REASONS)
    items.sort(key=lambda i: i["at"], reverse=True)
    items.sort(key=lambda i: (i["reviewed"], priority.index(i["reasons"][0]), i["family"], i["variant"] or ""))
    pending = [i for i in items if not i["reviewed"] and not i["discuss"]]
    return {
        "reasons": QUEUE_REASONS,
        "pending": len(pending),
        "discuss": sum(1 for i in items if i["discuss"]),
        "reviewed": sum(1 for i in items if i["reviewed"]),
        "by_reason": {r: sum(1 for i in pending if r in i["reasons"]) for r in QUEUE_REASONS},
        "items": items,
    }


GEN_SEP = "__gen_"


def family_of(case_id: str) -> str:
    """改写用例归回它的基准用例：同一问题的几种说法放在一组复核。"""
    return case_id.split(GEN_SEP, 1)[0]


def variant_of(case_id: str) -> str | None:
    return case_id.split(GEN_SEP, 1)[1] if GEN_SEP in case_id else None


def judgement_of(trace: dict[str, Any]) -> dict[str, Any] | None:
    """LLM 裁判的完整结论（逐条问题、模型、rubric），复核时要看到它到底指出了什么。"""
    check = llm_check(trace)
    ref = next((e for e in (check or {}).get("evidence", []) if e.startswith("judgement:")), None)
    if ref is None:
        return None
    name = ref.split(":", 1)[1] + ".json"
    for folder in (_judge_cache(trace.get("meta") or {}), CACHE_DIR):
        file = folder / name
        if file.is_file():
            data = json.loads(file.read_text(encoding="utf-8"))
            return {
                "model": data.get("model"),
                "prompt_version": data.get("prompt_version"),
                "verdict": data.get("verdict"),
                "rubric": (data.get("evidence") or {}).get("rubric"),
            }
    return None


def trace_row(
    results_dir: Path,
    chat_dir: Path | None,
    run_id: str,
    case_id: str,
    cases: dict[str, Case],
    config: JudgeConfig | None,
    *,
    index: IndexStore | None = None,
) -> dict[str, Any] | None:
    """单条 trace 的审计行（复核队列逐条打开时用，不必整批读一次运行）。"""
    chat = chat_file(chat_dir, run_id) if chat_dir is not None else None
    if chat is not None:
        for line in chat.read_text(encoding="utf-8").splitlines():
            if line.strip() and json.loads(line).get("case_id") == case_id:
                row = chat_row(judge_chat_trace(json.loads(line), config), run_id)
                row["judgement"] = judgement_of(row["trace"])
                return row
        return None
    run_dir = results_dir / run_id
    if not (run_dir / "traces.jsonl").is_file():
        return None
    trace: dict[str, Any] | None = None
    if index is not None:
        try:
            trace = index.get_trace_raw(run_id, case_id)
        except sqlite3.DatabaseError as exc:
            sys.stderr.write(f"[agentlens.audit] 索引定位 trace_row 失败，回退文件扫描：{exc}\n")
            trace = next((t for t in load_run(run_dir) if t["case_id"] == case_id), None)
    else:
        trace = next((t for t in load_run(run_dir) if t["case_id"] == case_id), None)
    if trace is None:
        return None
    row = case_row(trace, cases.get(case_id), run_id)
    row["judgement"] = judgement_of(trace)
    return row


def overview(
    runs: list[dict[str, Any]], suites: list[str], queue: dict[str, Any],
    agreement_stats: dict[str, Any], conversation_count: int,
) -> dict[str, Any]:
    """最新审计：每个用例集最近一次运行 + 与上一次的差值 + 最近 8 次的分数走势。"""
    latest = []
    for suite in suites:
        history = [r for r in runs if r.get("suite") == suite]  # runs 已按时间倒序
        if not history:
            continue
        last, prev = history[0], (history[1] if len(history) > 1 else None)
        latest.append({
            "suite": suite,
            "run": last,
            "delta": None if prev is None else round(last["score"] - prev["score"], 1),
            "prev_run_id": None if prev is None else prev["run_id"],
            "trend": [r["score"] for r in reversed(history[:8])],
            "runs": len(history),
        })
    labelled = sum(s["n"] for s in agreement_stats["targets"].values())
    return {
        "latest": latest,
        "recent": runs[:6],
        "queue": {k: queue[k] for k in ("pending", "reviewed", "by_reason", "reasons")},
        "queue_top": [i for i in queue["items"] if not i["reviewed"]][:6],
        "agreement": agreement_stats["targets"],
        "labels": labelled,
        "conversations": conversation_count,
    }


# ---------------------------------------------------------------- 标注队列
# 人建的队列存 reviews/queues.json（随标注集提交）：圈定「这次要标哪几条」，而不是只靠系统自动塞。
# 队列条目按 trace 指纹记账，和标注一样在回放复跑里自动对得上。系统建议的队列不落盘，由 review_queue 现算。


def load_queues(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def _save_queues(path: Path, queues: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(queues, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _queue_item(item: dict[str, Any]) -> dict[str, str]:
    for key in ("run_id", "case_id", "trace_key"):
        if not isinstance(item.get(key), str) or not item[key]:
            raise ValueError(f"队列条目缺少字段：{key}")
    return {"run_id": item["run_id"], "case_id": item["case_id"], "trace_key": item["trace_key"]}


def create_queue(
    path: Path, name: str, items: list[dict[str, Any]], *, blind: bool = False, rule: str | None = None,
) -> dict[str, Any]:
    name = (name or "").strip()[:40]
    if not name:
        raise ValueError("队列要有名字")
    queues = load_queues(path)
    queue = {
        "id": f"q{datetime.now().strftime('%m%d%H%M%S')}{len(queues)}",
        "name": name,
        "blind": bool(blind),
        "rule": (rule or "手动挑选")[:200],
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "items": _dedupe([_queue_item(i) for i in items]),
    }
    queues.append(queue)
    _save_queues(path, queues)
    return queue


def add_to_queue(path: Path, queue_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    queues = load_queues(path)
    queue = next((q for q in queues if q["id"] == queue_id), None)
    if queue is None:
        raise ValueError(f"队列不存在：{queue_id}")
    queue["items"] = _dedupe(queue["items"] + [_queue_item(i) for i in items])
    _save_queues(path, queues)
    return queue


def _dedupe(items: list[dict[str, str]]) -> list[dict[str, str]]:
    seen, out = set(), []
    for item in items:
        if item["trace_key"] not in seen:
            seen.add(item["trace_key"])
            out.append(item)
    return out


def sample_items(
    run_dirs: list[Path], cases: dict[str, Case], n: int, seed: int,
) -> tuple[list[dict[str, str]], str]:
    """κ 抽样：通过 / 失败各占一半（失败不够就全取、用通过补齐），各自按维度轮流抽，seed 固定可复现。

    只从队列里的失败和冲突样本算 κ 会偏：从没抽过通过样本，说明不了裁判在全量上的可信度。
    """
    if not 1 <= n <= 500:
        raise ValueError("抽样条数应在 1–500 之间")
    pool: dict[str, dict[str, list[dict[str, str]]]] = {"fail": {}, "pass": {}}
    for run_dir in run_dirs:
        for trace in load_run(run_dir):
            case = cases.get(trace["case_id"])
            verdict = trace["verdict"]["rule"]
            if case is None or case.inject is not None or verdict not in pool:
                continue
            item = {"run_id": run_dir.name, "case_id": trace["case_id"], "trace_key": trace_key(trace)}
            pool[verdict].setdefault(case.dimension, []).append(item)
    rng = random.Random(seed)

    def draw(groups: dict[str, list[dict[str, str]]], k: int) -> list[dict[str, str]]:
        buckets = [rng.sample(v, len(v)) for _, v in sorted(groups.items())]
        out: list[dict[str, str]] = []
        while len(out) < k and any(buckets):
            for bucket in buckets:
                if bucket and len(out) < k:
                    out.append(bucket.pop())
        return out

    fails = draw(pool["fail"], n // 2)
    passes = draw(pool["pass"], n - len(fails))
    if len(fails) + len(passes) < n:
        fails += draw(pool["fail"], n - len(fails) - len(passes))
    items = rng.sample(fails + passes, len(fails) + len(passes))  # 打乱，免得标注者先看到一串失败
    runs = "、".join(d.name for d in run_dirs)
    rule = f"从 {runs} 分层随机抽 {len(items)} 条：失败 {len(fails)} / 通过 {len(passes)}，按维度轮抽，seed={seed}"
    return items, rule


def queue_view(queue: dict[str, Any], labels: list[dict[str, Any]]) -> dict[str, Any]:
    """队列 + 每条是否已在本队列标过（盲评队列只认本队列里的标注）。"""
    mine = {lb["trace_key"] for lb in labels if lb.get("queue") == queue["id"]}
    anywhere = {lb["trace_key"] for lb in labels if lb["target"] in ("verdict", "layer")}
    done = mine if queue.get("blind") else mine | anywhere
    items = [{**i, "done": i["trace_key"] in done} for i in queue["items"]]
    return {**queue, "items": items, "total": len(items), "done": sum(1 for i in items if i["done"])}
