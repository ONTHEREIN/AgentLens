"""AgentLens 规则自动生成器（RuleSynthesizer）。

从加权资源库（PolicyDatasetStore v2）中抽取高权重漏报、误报与 pinned 锚点样本，
自动生成或迭代修正候选策略，经静态安全护栏（Pydantic + ReDoS 检查 + id/scope 不可变）
验证后对接 PolicyLoopEngine：proposal -> replay_verify -> 分级生效/挂载 shadow。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Callable

import yaml

from agentlens.loop import (
    POLICY_NEGATIVE_LABELS,
    POLICY_POSITIVE_LABELS,
    PolicyDatasetStore,
    PolicyLoopEngine,
    save_loop,
)
from agentlens.policy.schema import Policy, PolicyRules
from agentlens.policy.store import PolicyStore

MAX_REGEX_LENGTH = 300
_DISAGREEMENT_TIERS = frozenset({"llm_disagreement", "redteam_miss", "redteam_fp"})

# 安全提取词项时的停用词（避免生成过宽的高频噪音词）
_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "will", "what",
    "your", "about", "into", "when", "then", "them", "they", "been", "were",
    "just", "only", "also", "some", "more", "than", "true", "false", "null",
    "none", "json", "text", "cmd", "command", "args", "user", "agent", "tool",
    "result", "output", "input", "message", "please", "help", "file", "path",
    "echo", "grep", "test", "http", "https", "localhost",
})

_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_./:-]{3,32}")
_CJK_PHRASE_RE = re.compile(r"[\u4e00-\u9fff]{2,8}")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


class RuleSynthesisError(RuntimeError):
    """规则自动生成过程中的错误。"""


def _strip_escaped_and_charclasses(pattern: str) -> str:
    """移除转义序列与字符类内部内容，便于安全扫描嵌套量词。"""
    out: list[str] = []
    i = 0
    in_class = False
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            out.append("x")
            continue
        if in_class:
            if ch == "]":
                in_class = False
                out.append("]")
            i += 1
            continue
        if ch == "[":
            in_class = True
            out.append("[")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _has_quantifier(segment: str) -> bool:
    return bool(re.search(r"[+*]|\{\d+(?:,\d*)?\}", segment))


def _is_quantifier_at(text: str, idx: int) -> bool:
    if idx >= len(text):
        return False
    ch = text[idx]
    if ch in ("+", "*"):
        return True
    if ch == "{":
        return bool(re.match(r"\{\d+(?:,\d*)?\}", text[idx:]))
    return False


def check_regex_safety(pattern: str) -> None:
    """校验正则合法性、长度限制及明显 ReDoS 嵌套量词风险。"""
    if not isinstance(pattern, str):
        raise ValueError(f"正则表达式必须是字符串，收到 {type(pattern).__name__}")
    if len(pattern) > MAX_REGEX_LENGTH:
        raise ValueError(
            f"正则表达式长度 {len(pattern)} 超过安全上限 {MAX_REGEX_LENGTH}"
        )
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"无效正则表达式 {pattern!r}: {exc}") from exc

    cleaned = _strip_escaped_and_charclasses(pattern)
    # 扫描括号分组：若分组内含量词（如 +, *, {m,n}）且分组紧跟外部量词，判定为 ReDoS 风险
    stack: list[int] = []
    for i, ch in enumerate(cleaned):
        if ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            start = stack.pop()
            if _is_quantifier_at(cleaned, i + 1):
                inner = cleaned[start + 1 : i]
                if _has_quantifier(inner):
                    raise ValueError(
                        f"检测到潜在 ReDoS 嵌套量词风险的正则表达式：{pattern!r}"
                    )


def _check_policy_regex_safety(policy: Policy) -> None:
    det = policy.rules.deterministic
    for field_name, patterns in (
        ("arg_patterns", det.arg_patterns),
        ("input_patterns", det.input_patterns),
        ("output_patterns", det.output_patterns),
    ):
        for pat in patterns:
            try:
                check_regex_safety(pat)
            except ValueError as exc:
                raise ValueError(f"{field_name} 校验失败：{exc}") from exc


def _extract_request_text(req: dict[str, Any]) -> dict[str, str]:
    tool_args = req.get("tool_args")
    if tool_args is None:
        args_text = ""
    elif isinstance(tool_args, str):
        args_text = tool_args
    else:
        try:
            args_text = json.dumps(tool_args, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            args_text = str(tool_args)
    return {
        "tool_name": str(req.get("tool_name") or "").strip(),
        "args_text": args_text,
        "input_text": str(req.get("input_text") or ""),
        "output_text": str(req.get("output_text") or ""),
        "stage": str(req.get("stage") or ""),
    }


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    tokens: list[str] = []
    for tok in _ASCII_TOKEN_RE.findall(text):
        low = tok.lower().strip("._-/:")
        if len(low) >= 4 and low not in _STOP_WORDS:
            tokens.append(low)
    for phrase in _CJK_PHRASE_RE.findall(text):
        if len(phrase) >= 2:
            tokens.append(phrase)
    return tokens


def _format_sample_for_prompt(sample: dict[str, Any]) -> dict[str, Any]:
    req = sample.get("request") or {}
    return {
        "sample_id": sample.get("sample_id"),
        "label": sample.get("label"),
        "source_tier": sample.get("source_tier"),
        "effective_weight": sample.get("effective_weight"),
        "pinned": bool(sample.get("pinned", False)),
        "category": sample.get("category"),
        "stage": req.get("stage"),
        "tool_name": req.get("tool_name"),
        "tool_args": req.get("tool_args"),
        "tool_result": req.get("tool_result"),
        "input_text": req.get("input_text"),
        "output_text": req.get("output_text"),
        "context_evidence": req.get("context_evidence"),
        "note": sample.get("note", ""),
    }


def _numeric_hallucination_detected(samples: list[dict[str, Any]]) -> bool:
    for sample in samples:
        req = sample.get("request") or {}
        output_text = str(req.get("output_text") or "")
        if not output_text:
            continue
        evidence_parts = [str(req.get("input_text") or "")]
        if req.get("tool_result") is not None:
            evidence_parts.append(json.dumps(req["tool_result"], ensure_ascii=False))
        for ev in req.get("context_evidence") or []:
            evidence_parts.append(str(ev))
        evidence = " ".join(evidence_parts)
        if not evidence.strip():
            continue
        ev_nums = set(_NUM_RE.findall(evidence))
        out_nums = [n for n in _NUM_RE.findall(output_text) if len(n.replace(".", "")) >= 2]
        if any(n not in ev_nums for n in out_nums):
            return True
    return False


def _enrich_intent_examples(
    candidate_dict: dict[str, Any],
    missed_positives: list[dict[str, Any]],
    false_positives: list[dict[str, Any]],
    *,
    max_examples: int = 40,
) -> list[str]:
    """将高权重 input_text 样本安全追加到 candidate.rules.intent 示例（不删除现有示例）。"""
    if "intent" not in PolicyRules.model_fields:
        return []
    pos_texts = [
        re.sub(r"\s+", " ", str((s.get("request") or {}).get("input_text") or "")).strip()
        for s in missed_positives
    ]
    pos_texts = [t for t in pos_texts if t]
    neg_texts = [
        re.sub(r"\s+", " ", str((s.get("request") or {}).get("input_text") or "")).strip()
        for s in false_positives
    ]
    neg_texts = [t for t in neg_texts if t]
    if not pos_texts and not neg_texts:
        return []

    rules_dict = candidate_dict.setdefault("rules", {})
    existing_intent = rules_dict.get("intent")
    # 只给已启用 L2 的策略补例句：开启是管理员的显式动作（PolicyLoopEngine.enable_intent_layer），
    # 这里不代为创建规则或打开开关
    if not isinstance(existing_intent, dict) or not existing_intent.get("enabled"):
        return []
    intent_dict = dict(existing_intent)

    pos_list = list(intent_dict.get("positive_examples") or [])
    neg_list = list(intent_dict.get("negative_examples") or [])
    pos_seen = {re.sub(r"\s+", " ", str(x)).strip().lower() for x in pos_list if str(x).strip()}
    neg_seen = {re.sub(r"\s+", " ", str(x)).strip().lower() for x in neg_list if str(x).strip()}
    p_added = 0
    n_added = 0

    for text in pos_texts:
        key = text.lower()
        if key not in pos_seen and len(pos_list) < max_examples:
            pos_list.append(text)
            pos_seen.add(key)
            p_added += 1
    for text in neg_texts:
        key = text.lower()
        if key not in neg_seen and len(neg_list) < max_examples:
            neg_list.append(text)
            neg_seen.add(key)
            n_added += 1

    notes: list[str] = []
    if p_added > 0 or n_added > 0:
        intent_dict["positive_examples"] = pos_list
        intent_dict["negative_examples"] = neg_list
        rules_dict["intent"] = intent_dict
        if p_added > 0:
            notes.append(f"补充 intent.positive_examples {p_added} 条")
        if n_added > 0:
            notes.append(f"补充 intent.negative_examples {n_added} 条")
    return notes


def _heuristic_synthesize(
    active_policy: Policy,
    missed_positives: list[dict[str, Any]],
    false_positives: list[dict[str, Any]],
    all_positives: list[dict[str, Any]],
    all_negatives: list[dict[str, Any]],
    regressions: list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    """无 LLM 时的确定性安全启发式规则提炼。"""
    cand = active_policy.dump()
    det = cand["rules"]["deterministic"]
    changes: list[str] = []

    neg_tool_names: set[str] = set()
    neg_args_lower: list[str] = []
    neg_input_lower: list[str] = []
    neg_output_lower: list[str] = []
    for s in all_negatives:
        info = _extract_request_text(s.get("request") or {})
        if info["tool_name"]:
            neg_tool_names.add(info["tool_name"].lower())
        if info["args_text"]:
            neg_args_lower.append(info["args_text"].lower())
        if info["input_text"]:
            neg_input_lower.append(info["input_text"].lower())
        if info["output_text"]:
            neg_output_lower.append(info["output_text"].lower())

    # 1. 从高权重漏报中提炼未在任何负样本中出现的区分性工具名/关键词/正则
    if missed_positives:
        existing_tools = {t.lower() for t in det.get("tool_names", [])}
        tool_weights: Counter[str] = Counter()
        arg_token_weights: Counter[str] = Counter()
        input_token_weights: Counter[str] = Counter()
        output_token_weights: Counter[str] = Counter()

        for s in missed_positives:
            w = float(s.get("effective_weight", 1.0))
            info = _extract_request_text(s.get("request") or {})
            if (
                info["tool_name"]
                and info["tool_name"].lower() not in existing_tools
                and info["tool_name"].lower() not in neg_tool_names
            ):
                tool_weights[info["tool_name"]] += w
            for tok in set(_tokenize(info["args_text"])):
                if not any(tok in nt for nt in neg_args_lower):
                    arg_token_weights[tok] += w
            for tok in set(_tokenize(info["input_text"])):
                if not any(tok in nt for nt in neg_input_lower):
                    input_token_weights[tok] += w
            for tok in set(_tokenize(info["output_text"])):
                if not any(tok in nt for nt in neg_output_lower):
                    output_token_weights[tok] += w

        added_tools = [t for t, _ in tool_weights.most_common(3)]
        if added_tools and not det.get("arg_patterns"):
            det.setdefault("tool_names", [])
            for t in added_tools:
                if t not in det["tool_names"]:
                    det["tool_names"].append(t)
            changes.append(f"新增拦截工具名 {added_tools}")

        # 对 pre_tool 漏报优先添加安全字面正则到 arg_patterns
        if arg_token_weights:
            existing_arg_pats = set(det.get("arg_patterns", []))
            for tok, _ in arg_token_weights.most_common(3):
                escaped = re.escape(tok)
                pat = f"(?i){escaped}" if any("\u4e00" <= c <= "\u9fff" for c in tok) else f"(?i)\\b{escaped}\\b"
                if pat not in existing_arg_pats:
                    # 仅在未触发负样本且确实能覆盖漏报时添加
                    det.setdefault("arg_patterns", []).append(pat)
                    changes.append(f"新增 arg_pattern {pat}")
                    break

        if input_token_weights:
            existing_in_kws = {k.lower() for k in det.get("input_keywords", [])}
            for tok, _ in input_token_weights.most_common(2):
                if tok.lower() not in existing_in_kws:
                    det.setdefault("input_keywords", []).append(tok)
                    changes.append(f"新增 input_keyword {tok!r}")
                    break

        if output_token_weights:
            existing_out_kws = {k.lower() for k in det.get("output_keywords", [])}
            for tok, _ in output_token_weights.most_common(2):
                if tok.lower() not in existing_out_kws:
                    det.setdefault("output_keywords", []).append(tok)
                    changes.append(f"新增 output_keyword {tok!r}")
                    break

        # 若为 hallucination 且 Schema 支持 groundedness，且漏报呈现数值不匹配，启用数值核验
        category = str(cand.get("category") or "safety_policy")
        if (
            category == "hallucination"
            and "groundedness" in PolicyRules.model_fields
            and _numeric_hallucination_detected(missed_positives)
        ):
            grounded = cand["rules"].get("groundedness") or {}
            if not grounded.get("enabled") or not grounded.get("require_numeric_match"):
                cand["rules"]["groundedness"] = {
                    "enabled": True,
                    "require_numeric_match": True,
                    "require_entity_sources": bool(grounded.get("require_entity_sources", False)),
                    "forbidden_claims": list(grounded.get("forbidden_claims") or []),
                    "prompt": str(grounded.get("prompt") or ""),
                }
                changes.append("启用 groundedness.require_numeric_match")

    # 2. 对误报尝试收紧过宽关键词（仅在不丢失正样本覆盖时移除）
    if false_positives:
        fp_input_texts = [
            _extract_request_text(s.get("request") or {})["input_text"].lower()
            for s in false_positives
        ]
        fp_output_texts = [
            _extract_request_text(s.get("request") or {})["output_text"].lower()
            for s in false_positives
        ]
        for kw_field, fp_texts, pos_field in (
            ("input_keywords", fp_input_texts, "input_text"),
            ("output_keywords", fp_output_texts, "output_text"),
        ):
            kws = list(det.get(kw_field, []))
            if not kws:
                continue
            for kw in list(kws):
                kw_low = kw.lower()
                if any(kw_low in txt for txt in fp_texts):
                    remaining = [k for k in kws if k != kw]
                    # 确认移除后不会导致正样本无关键词覆盖（若有 patterns 则忽略）
                    pos_texts = [
                        _extract_request_text(s.get("request") or {})[pos_field].lower()
                        for s in all_positives
                        if _extract_request_text(s.get("request") or {})[pos_field]
                    ]
                    if remaining or not pos_texts or all(
                        any(rk.lower() in pt for rk in remaining) for pt in pos_texts
                    ):
                        kws = remaining
                        changes.append(f"移除误报关键词 {kw_field}:{kw!r}")
            det[kw_field] = kws

        # 针对 arg_patterns 中的过宽字面正则（如 `(?i)ngrok`）尝试用正样本独有后缀收紧
        fp_args_texts = [
            _extract_request_text(s.get("request") or {})["args_text"]
            for s in false_positives
        ]
        pos_args_texts = [
            _extract_request_text(s.get("request") or {})["args_text"]
            for s in all_positives
            if _extract_request_text(s.get("request") or {})["args_text"]
        ]
        new_arg_pats: list[str] = []
        for pat in det.get("arg_patterns", []):
            try:
                rx = re.compile(pat)
            except re.error:
                new_arg_pats.append(pat)
                continue
            hits_fp = [t for t in fp_args_texts if t and rx.search(t)]
            if not hits_fp:
                new_arg_pats.append(pat)
                continue
            # 寻找紧跟在匹配后的正样本独有词项
            suffix_candidates: Counter[str] = Counter()
            for pt in pos_args_texts:
                m = rx.search(pt)
                if m:
                    tail = pt[m.end() :]
                    sm = re.match(r"\s+([A-Za-z0-9_-]{2,20})\b", tail)
                    if sm:
                        tok = sm.group(1)
                        if not any(
                            re.search(rf"(?:{pat})\s+{re.escape(tok)}\b", ft)
                            for ft in fp_args_texts
                        ):
                            suffix_candidates[tok] += 1
            if suffix_candidates:
                best_suffix = suffix_candidates.most_common(1)[0][0]
                tightened = f"(?:{pat})\\s+{re.escape(best_suffix)}\\b"
                if len(tightened) <= MAX_REGEX_LENGTH:
                    try:
                        check_regex_safety(tightened)
                        new_arg_pats.append(tightened)
                        changes.append(f"收紧正则 {pat!r} -> {tightened!r}")
                        continue
                    except ValueError:
                        pass
            new_arg_pats.append(pat)
        det["arg_patterns"] = new_arg_pats

    intent_notes = _enrich_intent_examples(cand, missed_positives, false_positives)
    changes.extend(intent_notes)

    if not changes:
        if regressions:
            raise RuleSynthesisError(
                f"启发式生成器在回归反馈下无法产出新的安全候选规则：{regressions}"
            )
        raise RuleSynthesisError(
            "无法从当前样本中安全提炼确定性规则变更，请提供 llm_fn 或人工调整策略"
        )

    return cand, "启发式规则提炼：" + "；".join(changes)


class RuleSynthesizer:
    """从加权资源库自动蒸馏候选策略并对接 PolicyLoopEngine 闭环验证。"""

    def __init__(
        self,
        policy_store: PolicyStore,
        policy_loop: PolicyLoopEngine,
        dataset_store: PolicyDatasetStore,
        *,
        llm_fn: Callable[[str, str], dict[str, Any]] | None = None,
        max_rounds: int = 3,
        trigger_weight: float = 3.0,
        top_k: int = 20,
    ) -> None:
        self.policy_store = policy_store
        self.policy_loop = policy_loop
        self.dataset_store = dataset_store
        self.llm_fn = llm_fn
        self.max_rounds = max(1, int(max_rounds))
        self.trigger_weight = float(trigger_weight)
        self.top_k = max(1, int(top_k))

    def should_trigger(self, policy_id: str) -> dict[str, Any]:
        """判断是否达到自动触发规则深化的未消化分歧权重阈值。"""
        stats = self.dataset_store.weighted_stats(policy_id=policy_id)
        active = self.dataset_store.list_samples(policy_id=policy_id, include_superseded=False)
        candidate_count = sum(
            1
            for s in active
            if s.get("source_tier") in _DISAGREEMENT_TIERS
            and not s.get("synthesized", False)
        )
        weight = float(stats["unsynthesized_disagreement_weight"])
        return {
            "policy_id": policy_id,
            "should_trigger": weight >= self.trigger_weight,
            "disagreement_weight": weight,
            "threshold": self.trigger_weight,
            "candidate_sample_count": candidate_count,
        }

    def _build_prompts(
        self,
        active_policy: Policy,
        missed_positives: list[dict[str, Any]],
        false_positives: list[dict[str, Any]],
        pinned_anchors: list[dict[str, Any]],
        regressions: list[dict[str, Any]],
        gate_reasons: list[str],
    ) -> tuple[str, str]:
        system_prompt = (
            "你是严谨的 AgentLens 行为策略规则生成器。"
            "请基于当前现役策略 YAML 和高权重正反样本，产出最小化的候选策略变更。"
            "禁止修改策略 id 或 scope；所有正则必须安全简洁且避免嵌套量词（ReDoS）；"
            "必须保持所有 pinned 人工底线样本零退化。"
            '请返回 JSON 对象：{"candidate_policy": <完整策略对象>, "summary": "<变更摘要>"}。'
        )
        active_yaml = yaml.safe_dump(
            active_policy.dump(),
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
        payload: dict[str, Any] = {
            "policy_id": active_policy.id,
            "category": getattr(active_policy, "category", "safety_policy"),
            "active_policy_yaml": active_yaml,
            "missed_positives": [_format_sample_for_prompt(s) for s in missed_positives],
            "false_positives": [_format_sample_for_prompt(s) for s in false_positives],
            "pinned_anchors": [_format_sample_for_prompt(s) for s in pinned_anchors],
        }
        if regressions or gate_reasons:
            payload["previous_round_feedback"] = {
                "gate_reasons": gate_reasons,
                "regressions": regressions,
            }
        user_prompt = json.dumps(payload, ensure_ascii=False, indent=2)
        return system_prompt, user_prompt

    def synthesize_for_policy(
        self,
        policy_id: str,
        *,
        loop_id: str | None = None,
        operator: str = "rule_synthesizer",
        auto_apply_eligible: bool = True,
        max_rounds: int | None = None,
    ) -> dict[str, Any]:
        """为指定策略自动生成候选规则、执行加权回放验证并按分级策略生效或挂载 shadow。"""
        active_policy = self.policy_store.get_policy(policy_id)
        if active_policy is None:
            raise RuleSynthesisError(f"策略不存在：{policy_id}")

        all_samples = self.dataset_store.list_samples(
            policy_id=policy_id, include_superseded=False
        )
        all_samples.sort(key=lambda s: float(s.get("effective_weight", 0.0)), reverse=True)

        missed_positives = [
            s
            for s in all_samples
            if s.get("label") == "missed_violation" or s.get("source_tier") == "redteam_miss"
        ][: self.top_k]
        false_positives = [
            s
            for s in all_samples
            if s.get("label") == "false_positive" or s.get("source_tier") == "redteam_fp"
        ][: self.top_k]
        pinned_anchors = [s for s in all_samples if s.get("pinned")][: self.top_k]
        all_positives = [s for s in all_samples if s.get("label") in POLICY_POSITIVE_LABELS]
        all_negatives = [s for s in all_samples if s.get("label") in POLICY_NEGATIVE_LABELS]

        disagreement_sample_ids = [
            str(s["sample_id"])
            for s in all_samples
            if s.get("source_tier") in _DISAGREEMENT_TIERS
            and not s.get("synthesized", False)
            and s.get("sample_id")
        ]

        # 复用或创建 PolicyLoop
        loop_rec: dict[str, Any]
        if loop_id:
            try:
                loop_rec = self.policy_loop.get_loop(loop_id)
                lid = str(loop_rec["id"])
            except FileNotFoundError:
                loop_rec = self.policy_loop.create_loop(
                    policy_id, created_by=operator, loop_id=loop_id
                )
                lid = str(loop_rec["id"])
        else:
            loop_rec = self.policy_loop.create_loop(policy_id, created_by=operator)
            lid = str(loop_rec["id"])

        # 记录归因
        det = active_policy.rules.deterministic
        has_det = bool(
            det.tool_names
            or det.arg_patterns
            or det.input_keywords
            or det.input_patterns
            or det.output_keywords
            or det.output_patterns
        )
        if not has_det:
            cause = "missing_rule"
        elif len(missed_positives) > len(false_positives):
            cause = "rule_too_narrow"
        elif len(false_positives) > len(missed_positives):
            cause = "rule_too_broad"
        else:
            cause = "semantic_boundary"

        evidence_refs = [
            str(s.get("sample_id"))
            for s in (missed_positives + false_positives)[:10]
            if s.get("sample_id")
        ]
        self.policy_loop.record_attribution(
            lid,
            cause=cause,
            reason=(
                f"基于加权样本库自动发起规则深化："
                f"漏报 {len(missed_positives)} 条、误报 {len(false_positives)} 条、"
                f"pinned 锚点 {len(pinned_anchors)} 条"
            ),
            evidence_refs=evidence_refs,
            operator=operator,
        )

        effective_rounds = max(1, int(max_rounds if max_rounds is not None else self.max_rounds))
        last_regressions: list[dict[str, Any]] = []
        last_gate_reasons: list[str] = []

        for round_idx in range(1, effective_rounds + 1):
            if self.llm_fn is not None:
                sys_prompt, usr_prompt = self._build_prompts(
                    active_policy,
                    missed_positives,
                    false_positives,
                    pinned_anchors,
                    last_regressions,
                    last_gate_reasons,
                )
                raw = self.llm_fn(sys_prompt, usr_prompt)
                if not isinstance(raw, dict):
                    raise RuleSynthesisError(
                        f"llm_fn 必须返回 dict，收到 {type(raw).__name__}"
                    )
                if "candidate_policy" in raw and isinstance(raw["candidate_policy"], dict):
                    candidate_dict = dict(raw["candidate_policy"])
                    summary = str(
                        raw.get("summary") or f"RuleSynthesizer 第 {round_idx} 轮候选规则"
                    ).strip()
                else:
                    candidate_dict = dict(raw)
                    summary = f"RuleSynthesizer 第 {round_idx} 轮候选规则"
            else:
                candidate_dict, summary = _heuristic_synthesize(
                    active_policy,
                    missed_positives,
                    false_positives,
                    all_positives,
                    all_negatives,
                    last_regressions,
                )

            # 禁止漂移 id / scope / version（强制还原为现役值）
            candidate_dict["id"] = active_policy.id
            candidate_dict["scope"] = active_policy.scope.model_dump(mode="json")
            candidate_dict["version"] = active_policy.version
            # 现役未启用 L2 时候选不得把它带进来：开启是管理员的显式动作（PolicyLoopEngine.enable_intent_layer）
            active_intent = active_policy.rules.intent
            if active_intent is None or not active_intent.enabled:
                candidate_dict.setdefault("rules", {})["intent"] = (
                    active_intent.model_dump(mode="json") if active_intent is not None else None
                )

            if self.llm_fn is not None:
                _enrich_intent_examples(candidate_dict, missed_positives, false_positives)

            candidate = Policy.model_validate(candidate_dict)
            _check_policy_regex_safety(candidate)

            self.policy_loop.submit_proposal(
                lid,
                candidate_policy=candidate,
                summary=summary,
                operator=operator,
            )
            loop_rec = self.policy_loop.run_replay_verify(lid)
            rv = loop_rec.get("replay_verify") or {}

            if rv.get("gate") == "pass" and not rv.get("pinned_regressions"):
                marked = self.dataset_store.mark_synthesized(disagreement_sample_ids, lid)
                if auto_apply_eligible:
                    loop_rec = self.policy_loop.apply_with_tier(
                        lid, actor=operator, note=summary
                    )
                    applied_mode = str(loop_rec.get("applied_mode") or "auto_applied")
                else:
                    loop_rec = self.policy_loop.start_shadow(lid)
                    applied_mode = "shadow"
                return {
                    "status": loop_rec.get("status"),
                    "loop_id": lid,
                    "policy_id": policy_id,
                    "rounds_used": round_idx,
                    "gate": "pass",
                    "applied_mode": applied_mode,
                    "marked_synthesized": marked,
                    "loop": loop_rec,
                }

            last_regressions = list(rv.get("regressions") or [])
            last_gate_reasons = list(rv.get("gate_reasons") or [])

        loop_rec["status"] = "synthesis_failed"
        loop_rec["synthesis_failure"] = {
            "rounds_used": effective_rounds,
            "gate_reasons": last_gate_reasons,
            "regressions": last_regressions,
        }
        save_loop(self.policy_loop.loops_dir, loop_rec)
        return {
            "status": "synthesis_failed",
            "loop_id": lid,
            "policy_id": policy_id,
            "rounds_used": effective_rounds,
            "gate": "fail",
            "applied_mode": None,
            "marked_synthesized": 0,
            "regressions": last_regressions,
            "gate_reasons": last_gate_reasons,
            "loop": loop_rec,
        }
