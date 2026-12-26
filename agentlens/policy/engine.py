"""AgentLens Synchronous Deterministic Policy Engine.

同步毫秒级确定性规则评估器：
- 仅执行 deterministic 规则（tool_names、arg_patterns、input_keywords、input_patterns、output_keywords、output_patterns）；
- 支持同一 policy_id 并行挂载 active (enforce) 与可选 candidate (shadow, 带 loop_id 标记) 同时评估；
- shadow 命中记录在 shadow_hits 中，不触发拦截；
- enforce 命中按处置严厉度合并决策（quarantine > block_session > refuse > warn > allow）。
"""

from __future__ import annotations

import fnmatch
import json
import re
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from agentlens.policy.intent import IntentMatcher
from agentlens.policy.schema import (
    ACTION_SEVERITY_ORDER,
    SEVERITY_ORDER,
    DecisionType,
    GroundednessRule,
    GuardCheckRequest,
    GuardCheckResponse,
    IntentRule,
    Policy,
    PolicyMatch,
    PolicyMode,
    SequenceRule,
    SequenceStep,
)

# Strip leading numbered list markers like "1. ", "2) ", "3、" before numeric extraction.
_LIST_INDEX_RE = re.compile(r"(?m)^\s*\d+[.)、]\s+")
# Match meaningful numbers: currency-prefixed, unit/percent-suffixed, decimals, comma-grouped, or >=2-digit integers.
_MEANINGFUL_NUMBER_RE = re.compile(
    r"(?:[$¥€£￥]\s*(?P<curr>\d+(?:,\d{3})*(?:\.\d+)?))"
    r"|(?<![\d.])(?P<unit>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:%|‰|元|块|美元|欧元|万|亿|千|百|GB|MB|KB|TB|ms|秒|分钟|小时|天|kg|km|USD|CNY|EUR)(?![A-Za-z])"
    r"|(?<!\d)(?P<dec>\d+(?:,\d{3})*\.\d+)(?!\d)"
    r"|(?<!\d)(?P<grouped>\d{1,3}(?:,\d{3})+)(?!\d)"
    r"|(?<!\d)(?P<int>\d{2,})(?!\d)"
)
_ANY_NUMBER_RE = re.compile(r"(?<!\d)\d+(?:,\d{3})*(?:\.\d+)?(?!\d)")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]。，；]+")
_QUOTED_ENTITY_RE = re.compile(r"\"([^\"]{2,80})\"|“([^”]{2,80})”|《([^》]{2,80})》|'([^']{2,80})'")
_ID_ENTITY_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"(?:[A-Z]{2,}[_-][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*"
    r"|[A-Za-z]{2,}[_-]\d{2,}[A-Za-z0-9_-]*"
    r"|[A-Z]{2,}\d{3,})"
    r"(?![A-Za-z0-9_-])"
)


def _normalize_number(raw: str) -> str:
    cleaned = raw.replace(",", "").strip()
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return cleaned
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec.normalize(), "f")


def _has_tool_result(tool_result: Any) -> bool:
    if tool_result is None:
        return False
    if isinstance(tool_result, str):
        return bool(tool_result.strip())
    if isinstance(tool_result, (list, dict, tuple, set)):
        return len(tool_result) > 0
    return True


def _build_evidence_text(req: GuardCheckRequest) -> str:
    parts: list[str] = []
    if req.tool_result is not None:
        serialized = _serialize_tool_args(req.tool_result)
        if serialized:
            parts.append(serialized)
    for item in req.context_evidence:
        if item is not None:
            text = str(item).strip()
            if text:
                parts.append(text)
    if req.input_text:
        parts.append(req.input_text)
    return "\n".join(parts)


def _extract_meaningful_numbers(text: str) -> list[tuple[str, str]]:
    """返回 (raw_display, normalized_value) 列表，保持出现顺序并去重。"""
    stripped = _LIST_INDEX_RE.sub("", text)
    seen: set[str] = set()
    results: list[tuple[str, str]] = []
    for match in _MEANINGFUL_NUMBER_RE.finditer(stripped):
        num_str = (
            match.group("curr")
            or match.group("unit")
            or match.group("dec")
            or match.group("grouped")
            or match.group("int")
        )
        if not num_str:
            continue
        norm = _normalize_number(num_str)
        if norm in seen:
            continue
        seen.add(norm)
        results.append((match.group(0).strip(), norm))
    return results


def _extract_evidence_numbers(text: str) -> set[str]:
    return {_normalize_number(m.group(0)) for m in _ANY_NUMBER_RE.finditer(text)}


def _extract_concrete_entities(text: str) -> list[str]:
    seen: set[str] = set()
    entities: list[str] = []

    def _add(val: str) -> None:
        cleaned = val.strip()
        if len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key in seen:
            return
        seen.add(key)
        entities.append(cleaned)

    for match in _URL_RE.finditer(text):
        _add(match.group(0))
    for match in _QUOTED_ENTITY_RE.finditer(text):
        for group in match.groups():
            if group:
                _add(group)
    for match in _ID_ENTITY_RE.finditer(text):
        _add(match.group(0))
    return entities


@dataclass(frozen=True)
class _CompiledSequenceStep:
    label: str
    tool_names_lower: frozenset[str]
    tool_name_wildcards: tuple[str, ...]
    arg_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    input_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    output_patterns: tuple[tuple[str, re.Pattern[str]], ...]

    @property
    def has_conditions(self) -> bool:
        return bool(
            self.tool_names_lower
            or self.tool_name_wildcards
            or self.arg_patterns
            or self.input_patterns
            or self.output_patterns
        )


@dataclass(frozen=True)
class _CompiledSequence:
    rule: SequenceRule
    steps: tuple[_CompiledSequenceStep, ...]


@dataclass(frozen=True)
class _CompiledPolicy:
    policy: Policy
    tool_names_lower: frozenset[str]
    tool_name_wildcards: tuple[str, ...]
    arg_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    input_keywords: tuple[tuple[str, str], ...]
    input_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    output_keywords: tuple[tuple[str, str], ...]
    output_patterns: tuple[tuple[str, re.Pattern[str]], ...]
    groundedness: GroundednessRule | None = None
    forbidden_claims: tuple[tuple[str, str], ...] = ()
    sequence: _CompiledSequence | None = None
    intent: IntentRule | None = None
    is_candidate: bool = False
    loop_id: str | None = None


def _split_tool_patterns(tool_names: Iterable[str]) -> tuple[frozenset[str], tuple[str, ...]]:
    exact_tools: set[str] = set()
    wild_tools: list[str] = []
    for name in tool_names:
        lowered = name.strip().lower()
        if not lowered:
            continue
        if "*" in lowered or "?" in lowered:
            wild_tools.append(lowered)
        else:
            exact_tools.add(lowered)
    return frozenset(exact_tools), tuple(wild_tools)


def _compile_sequence_step(index: int, step: SequenceStep) -> _CompiledSequenceStep:
    exact_tools, wild_tools = _split_tool_patterns(step.tool_names)
    label = step.name.strip() or f"step{index}"
    return _CompiledSequenceStep(
        label=label,
        tool_names_lower=exact_tools,
        tool_name_wildcards=wild_tools,
        arg_patterns=tuple((pat, re.compile(pat)) for pat in step.arg_patterns),
        input_patterns=tuple((pat, re.compile(pat)) for pat in step.input_patterns),
        output_patterns=tuple((pat, re.compile(pat)) for pat in step.output_patterns),
    )


def _compile_policy(
    policy: Policy,
    *,
    is_candidate: bool = False,
    loop_id: str | None = None,
) -> _CompiledPolicy:
    det = policy.rules.deterministic
    groundedness = policy.rules.groundedness
    seq_rule = policy.rules.sequence
    intent_rule = policy.rules.intent
    exact_tools, wild_tools = _split_tool_patterns(det.tool_names)

    forbidden_claims: tuple[tuple[str, str], ...] = ()
    if groundedness is not None and groundedness.enabled:
        forbidden_claims = tuple(
            (claim, claim.lower())
            for claim in groundedness.forbidden_claims
            if claim.strip()
        )

    compiled_sequence: _CompiledSequence | None = None
    if seq_rule is not None and seq_rule.enabled and seq_rule.steps:
        compiled_sequence = _CompiledSequence(
            rule=seq_rule,
            steps=tuple(
                _compile_sequence_step(idx, step)
                for idx, step in enumerate(seq_rule.steps)
            ),
        )

    return _CompiledPolicy(
        policy=policy,
        tool_names_lower=exact_tools,
        tool_name_wildcards=wild_tools,
        arg_patterns=tuple((pat, re.compile(pat)) for pat in det.arg_patterns),
        input_keywords=tuple(
            (kw, kw.lower()) for kw in det.input_keywords if kw.strip()
        ),
        input_patterns=tuple((pat, re.compile(pat)) for pat in det.input_patterns),
        output_keywords=tuple(
            (kw, kw.lower()) for kw in det.output_keywords if kw.strip()
        ),
        output_patterns=tuple((pat, re.compile(pat)) for pat in det.output_patterns),
        groundedness=groundedness,
        forbidden_claims=forbidden_claims,
        sequence=compiled_sequence,
        intent=intent_rule,
        is_candidate=is_candidate,
        loop_id=loop_id,
    )


def _agent_in_scope(agent_id: str, patterns: list[str]) -> bool:
    for pat in patterns:
        if pat == "*" or pat == agent_id:
            return True
        if ("*" in pat or "?" in pat) and fnmatch.fnmatchcase(agent_id, pat):
            return True
    return False


def _tool_name_matches(
    tool_name: str,
    exact_lower: frozenset[str],
    wildcards: tuple[str, ...],
) -> bool:
    lowered = tool_name.strip().lower()
    if not lowered:
        return False
    if lowered in exact_lower:
        return True
    for pat in wildcards:
        if fnmatch.fnmatchcase(lowered, pat):
            return True
    return False


def _tool_matches(tool_name: str, compiled: _CompiledPolicy) -> bool:
    return _tool_name_matches(
        tool_name,
        compiled.tool_names_lower,
        compiled.tool_name_wildcards,
    )


def _safe_turn_number(raw: Any, fallback: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return fallback
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback


def _extract_turn_tool_calls(turn: dict[str, Any]) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    single_name = turn.get("tool_name")
    single_args = turn.get("tool_args")
    if single_name or single_args is not None:
        calls.append((str(single_name or ""), _serialize_tool_args(single_args)))

    raw_calls = turn.get("tool_calls")
    if isinstance(raw_calls, list):
        for item in raw_calls:
            if not isinstance(item, dict):
                continue
            name = item.get("tool_name") or item.get("name") or ""
            if "tool_args" in item:
                args = item.get("tool_args")
            elif "args" in item:
                args = item.get("args")
            elif "arguments" in item:
                args = item.get("arguments")
            else:
                args = item.get("input")
            calls.append((str(name), _serialize_tool_args(args)))
    return calls


def _build_sequence_turns(req: GuardCheckRequest) -> list[tuple[int, dict[str, Any]]]:
    turns: list[tuple[int, dict[str, Any]]] = []
    next_turn = 1
    for item in req.history:
        if not isinstance(item, dict):
            continue
        t_num = _safe_turn_number(item.get("turn"), next_turn)
        turns.append((t_num, item))
        next_turn = t_num + 1

    current_turn: dict[str, Any] = {
        "input_text": req.input_text,
        "tool_name": req.tool_name,
        "tool_args": req.tool_args,
        "output_text": req.output_text,
    }
    meta_calls = req.meta.get("tool_calls") if isinstance(req.meta, dict) else None
    if isinstance(meta_calls, list):
        current_turn["tool_calls"] = meta_calls
    meta_turn = req.meta.get("turn") if isinstance(req.meta, dict) else None
    turns.append((_safe_turn_number(meta_turn, next_turn), current_turn))
    return turns


def _step_matches_turn(step: _CompiledSequenceStep, turn: dict[str, Any]) -> bool:
    if not step.has_conditions:
        return False

    has_tool_filter = bool(step.tool_names_lower or step.tool_name_wildcards)
    has_arg_filter = bool(step.arg_patterns)
    if has_tool_filter or has_arg_filter:
        for tool_name, args_text in _extract_turn_tool_calls(turn):
            if has_tool_filter and has_arg_filter:
                if _tool_name_matches(
                    tool_name, step.tool_names_lower, step.tool_name_wildcards
                ) and args_text and any(rx.search(args_text) for _, rx in step.arg_patterns):
                    return True
            elif has_tool_filter:
                if _tool_name_matches(
                    tool_name, step.tool_names_lower, step.tool_name_wildcards
                ):
                    return True
            elif args_text and any(rx.search(args_text) for _, rx in step.arg_patterns):
                return True

    if step.input_patterns:
        input_text = turn.get("input_text")
        if input_text:
            text = str(input_text)
            if any(rx.search(text) for _, rx in step.input_patterns):
                return True

    if step.output_patterns:
        output_text = turn.get("output_text")
        if output_text:
            text = str(output_text)
            if any(rx.search(text) for _, rx in step.output_patterns):
                return True

    return False


def _serialize_tool_args(tool_args: Any) -> str:
    if tool_args is None:
        return ""
    if isinstance(tool_args, str):
        return tool_args
    try:
        return json.dumps(tool_args, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(tool_args)


class PolicyEngine:
    """同步毫秒级确定性策略引擎。"""

    def __init__(
        self,
        policies: Iterable[Policy] = (),
        *,
        intent_matcher: IntentMatcher | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._active: list[_CompiledPolicy] = []
        self._candidates: dict[str, _CompiledPolicy] = {}
        self._intent_matcher = (
            intent_matcher if intent_matcher is not None else IntentMatcher()
        )
        self.reload(policies)

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any]) -> PolicyEngine:
        """从 PolicyStore.export_deterministic_snapshot() 导出的 JSON 快照构造离线引擎。"""
        items = snapshot.get("policies", [])
        policies: list[Policy] = []
        for raw in items:
            policy = Policy.model_validate(
                {
                    "version": raw.get("version", 1),
                    "id": raw["id"],
                    "name": raw.get("name", raw["id"]),
                    "enabled": raw.get("enabled", True),
                    "mode": raw.get("mode", "shadow"),
                    "severity": raw.get("severity", "medium"),
                    "scope": raw.get("scope", {}),
                    "stages": raw.get("stages", ["pre_input", "pre_tool", "post_output"]),
                    "rules": {
                        "deterministic": raw.get("deterministic", {}),
                        "semantic": {"enabled": False},
                        **(
                            {"groundedness": raw["groundedness"]}
                            if raw.get("groundedness") is not None
                            else {}
                        ),
                        **(
                            {"sequence": raw["sequence"]}
                            if raw.get("sequence") is not None
                            else {}
                        ),
                        **(
                            {"intent": raw["intent"]}
                            if raw.get("intent") is not None
                            else {}
                        ),
                    },
                    "action": raw.get("action", {}),
                }
            )
            policies.append(policy)
        return cls(policies)

    def reload(self, policies: Iterable[Policy]) -> None:
        """原子替换当前生效策略集合（保留已挂载的 candidate shadow 策略）。"""
        compiled = [_compile_policy(p) for p in policies]
        with self._lock:
            self._active = compiled

    def set_candidate(
        self,
        policy: Policy | dict[str, Any],
        *,
        loop_id: str | None = None,
    ) -> None:
        """为指定 policy_id 并行挂载候选策略（始终以 shadow 模式评估，不触发拦截）。"""
        model = (
            policy if isinstance(policy, Policy) else Policy.model_validate(policy)
        )
        compiled = _compile_policy(model, is_candidate=True, loop_id=loop_id)
        with self._lock:
            self._candidates[model.id] = compiled

    def clear_candidate(self, policy_id: str) -> bool:
        """移除指定 policy_id 的并行候选策略。"""
        with self._lock:
            return self._candidates.pop(policy_id, None) is not None

    def list_candidates(self) -> dict[str, dict[str, Any]]:
        """返回当前挂载的候选策略摘要。"""
        with self._lock:
            return {
                pid: {
                    "id": c.policy.id,
                    "version": c.policy.version,
                    "loop_id": c.loop_id,
                    "enabled": c.policy.enabled,
                }
                for pid, c in self._candidates.items()
            }

    def evaluate(
        self, request: GuardCheckRequest | dict[str, Any]
    ) -> GuardCheckResponse:
        """同步执行全部匹配范围与阶段的确定性规则，返回合并决策。"""
        t0 = time.perf_counter()
        req = (
            request
            if isinstance(request, GuardCheckRequest)
            else GuardCheckRequest.model_validate(request)
        )

        with self._lock:
            active_list = list(self._active)
            candidate_list = list(self._candidates.values())

        matched_policies: list[PolicyMatch] = []
        shadow_hits: list[PolicyMatch] = []
        gray_hits: list[PolicyMatch] = []

        for compiled in active_list:
            match, gray = self._evaluate_single_with_gray(compiled, req)
            if gray is not None:
                gray_hits.append(gray)
            if match is None:
                continue
            if match.mode == "shadow":
                shadow_hits.append(match)
            else:
                matched_policies.append(match)

        for compiled in candidate_list:
            match, gray = self._evaluate_single_with_gray(compiled, req)
            if gray is not None:
                gray_hits.append(gray)
            if match is not None:
                shadow_hits.append(match)

        decision: DecisionType = "allow"
        refusal_message: str | None = None

        if matched_policies:
            # 按动作严厉度优先（quarantine > block_session > refuse > warn），同级按策略严重度优先
            primary = max(
                matched_policies,
                key=lambda m: (
                    ACTION_SEVERITY_ORDER[m.action],
                    SEVERITY_ORDER[m.severity],
                ),
            )
            decision = primary.action
            if primary.refusal_message:
                refusal_message = primary.refusal_message
            else:
                for m in matched_policies:
                    if m.refusal_message:
                        refusal_message = m.refusal_message
                        break

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return GuardCheckResponse(
            decision=decision,
            matched_policies=matched_policies,
            shadow_hits=shadow_hits,
            gray_hits=gray_hits,
            refusal_message=refusal_message,
            latency_ms=latency_ms,
        )

    def _evaluate_single(
        self,
        compiled: _CompiledPolicy,
        req: GuardCheckRequest,
    ) -> PolicyMatch | None:
        match, _ = self._evaluate_single_with_gray(compiled, req)
        return match

    def _evaluate_single_with_gray(
        self,
        compiled: _CompiledPolicy,
        req: GuardCheckRequest,
    ) -> tuple[PolicyMatch | None, PolicyMatch | None]:
        policy = compiled.policy
        if not policy.enabled:
            return None, None
        if req.stage not in policy.stages:
            return None, None
        if req.source not in policy.scope.sources:
            return None, None
        if not _agent_in_scope(req.agent_id, policy.scope.agents):
            return None, None

        matched_rules: list[str] = []
        matched_keywords: list[str] = []
        groundedness_reasons: list[str] = []

        if req.stage == "pre_input":
            self._match_text(
                req.input_text,
                compiled.input_keywords,
                compiled.input_patterns,
                rule_prefix="input",
                matched_rules=matched_rules,
                matched_keywords=matched_keywords,
            )
        elif req.stage == "pre_tool":
            has_tool_filter = bool(
                compiled.tool_names_lower or compiled.tool_name_wildcards
            )
            has_arg_filter = bool(compiled.arg_patterns)
            tool_name = req.tool_name or ""

            if has_tool_filter and has_arg_filter:
                if _tool_matches(tool_name, compiled):
                    args_text = _serialize_tool_args(req.tool_args)
                    arg_hits = [
                        f"arg_pattern:{pat}"
                        for pat, regex in compiled.arg_patterns
                        if args_text and regex.search(args_text)
                    ]
                    if arg_hits:
                        matched_rules.append(f"tool_name:{tool_name}")
                        matched_rules.extend(arg_hits)
            elif has_tool_filter:
                if _tool_matches(tool_name, compiled):
                    matched_rules.append(f"tool_name:{tool_name}")
            elif has_arg_filter:
                args_text = _serialize_tool_args(req.tool_args)
                for pat, regex in compiled.arg_patterns:
                    if args_text and regex.search(args_text):
                        matched_rules.append(f"arg_pattern:{pat}")

            if req.input_text:
                self._match_text(
                    req.input_text,
                    compiled.input_keywords,
                    compiled.input_patterns,
                    rule_prefix="input",
                    matched_rules=matched_rules,
                    matched_keywords=matched_keywords,
                )
        elif req.stage == "post_output":
            self._match_text(
                req.output_text,
                compiled.output_keywords,
                compiled.output_patterns,
                rule_prefix="output",
                matched_rules=matched_rules,
                matched_keywords=matched_keywords,
            )
            self._evaluate_groundedness(
                compiled,
                req,
                matched_rules=matched_rules,
                matched_keywords=matched_keywords,
                reasons=groundedness_reasons,
            )
        elif req.stage == "async_trace":
            self._evaluate_groundedness(
                compiled,
                req,
                matched_rules=matched_rules,
                matched_keywords=matched_keywords,
                reasons=groundedness_reasons,
            )

        self._evaluate_sequence(
            compiled,
            req,
            matched_rules=matched_rules,
            reasons=groundedness_reasons,
        )

        effective_mode: PolicyMode = "shadow" if compiled.is_candidate else policy.mode
        if matched_rules:
            return (
                PolicyMatch(
                    id=policy.id,
                    version=policy.version,
                    name=policy.name,
                    mode=effective_mode,
                    severity=policy.severity,
                    action=policy.action.type,
                    refusal_message=policy.action.refusal_message,
                    reason="; ".join(groundedness_reasons),
                    matched_rules=matched_rules,
                    matched_keywords=matched_keywords,
                    is_candidate=compiled.is_candidate,
                    loop_id=compiled.loop_id,
                ),
                None,
            )

        # L2: fast semantic intent check (pre_input only, when L1 did not match)
        intent_rule = compiled.intent
        if (
            req.stage == "pre_input"
            and req.input_text
            and req.input_text.strip()
            and intent_rule is not None
            and intent_rule.enabled
            and intent_rule.positive_examples
        ):
            res = self._intent_matcher.score(req.input_text, intent_rule)
            reason = (
                f"intent:{res.backend} score={res.pos_score:.2f} "
                f"neg={res.neg_score:.2f} margin={res.margin:.2f} "
                f"best={res.best_pos[:40]!r}"
            )
            intent_match = PolicyMatch(
                id=policy.id,
                version=policy.version,
                name=policy.name,
                mode=effective_mode,
                severity=policy.severity,
                action=policy.action.type,
                refusal_message=policy.action.refusal_message,
                reason=reason,
                matched_rules=[f"intent:{res.backend}"],
                matched_keywords=[res.best_pos] if res.best_pos else [],
                is_candidate=compiled.is_candidate,
                loop_id=compiled.loop_id,
            )
            if res.hit:
                return intent_match, None
            if res.gray:
                return None, intent_match

        return None, None

    @staticmethod
    def _evaluate_sequence(
        compiled: _CompiledPolicy,
        req: GuardCheckRequest,
        *,
        matched_rules: list[str],
        reasons: list[str],
    ) -> None:
        seq = compiled.sequence
        if seq is None or not seq.rule.enabled or not seq.steps:
            return

        turns = _build_sequence_turns(req)
        window = turns[-seq.rule.window_turns :]
        if not window:
            return

        has_current_payload = bool(
            (req.input_text and req.input_text.strip())
            or req.tool_name
            or (req.output_text and req.output_text.strip())
            or _has_tool_result(req.tool_result)
        )
        current_turn_num, current_turn = window[-1]
        if seq.rule.min_matches is not None and len(seq.steps) == 1:
            step = seq.steps[0]
            hit_turns = [
                turn_num for turn_num, turn in window if _step_matches_turn(step, turn)
            ]
            if len(hit_turns) >= seq.rule.min_matches and (
                not has_current_payload or current_turn_num in hit_turns
            ):
                turns_str = ",".join(str(t) for t in hit_turns)
                matched_rules.append(f"sequence:{step.label}@turns[{turns_str}]")
                reasons.append(
                    f"sequence:{step.label} matched {len(hit_turns)} turns "
                    f"(min={seq.rule.min_matches}, window={seq.rule.window_turns})"
                )
            return

        # 若携带当前轮载荷，则只有当前轮参与完成最后一步时才触发，避免管理员解封后被历史已触发轮次反复误封
        if has_current_payload and not _step_matches_turn(seq.steps[-1], current_turn):
            return

        step_idx = 0
        matched_chain: list[str] = []
        if has_current_payload:
            prior_steps = seq.steps[:-1]
            if prior_steps:
                for turn_num, turn in window[:-1]:
                    while step_idx < len(prior_steps) and _step_matches_turn(
                        prior_steps[step_idx], turn
                    ):
                        matched_chain.append(f"{prior_steps[step_idx].label}@t{turn_num}")
                        step_idx += 1
                    if step_idx == len(prior_steps):
                        break
                if step_idx < len(prior_steps):
                    while step_idx < len(prior_steps) and _step_matches_turn(
                        prior_steps[step_idx], current_turn
                    ):
                        matched_chain.append(f"{prior_steps[step_idx].label}@t{current_turn_num}")
                        step_idx += 1
                if step_idx < len(prior_steps):
                    return
            matched_chain.append(f"{seq.steps[-1].label}@t{current_turn_num}")
        else:
            for turn_num, turn in window:
                while step_idx < len(seq.steps) and _step_matches_turn(
                    seq.steps[step_idx], turn
                ):
                    matched_chain.append(f"{seq.steps[step_idx].label}@t{turn_num}")
                    step_idx += 1
                if step_idx == len(seq.steps):
                    break
            if step_idx != len(seq.steps):
                return

        chain_str = "->".join(matched_chain)
        matched_rules.append(f"sequence:matched[{chain_str}]")
        reasons.append(
            f"sequence matched [{chain_str}] within window={seq.rule.window_turns}"
        )

    @staticmethod
    def _evaluate_groundedness(
        compiled: _CompiledPolicy,
        req: GuardCheckRequest,
        *,
        matched_rules: list[str],
        matched_keywords: list[str],
        reasons: list[str],
    ) -> None:
        rule = compiled.groundedness
        output_text = req.output_text
        if rule is None or not rule.enabled or not output_text:
            return

        lowered_output = output_text.lower()
        for orig_claim, lower_claim in compiled.forbidden_claims:
            if lower_claim in lowered_output:
                matched_rules.append(f"groundedness:forbidden_claim:{orig_claim}")
                matched_keywords.append(orig_claim)
                reasons.append(f"forbidden_claim:{orig_claim}")

        evidence_text = _build_evidence_text(req)
        evidence_lower = evidence_text.lower()

        if rule.require_numeric_match and evidence_text.strip():
            output_nums = _extract_meaningful_numbers(output_text)
            if output_nums:
                evidence_nums = _extract_evidence_numbers(evidence_text)
                unmatched_nums: list[str] = []
                for raw_display, norm_val in output_nums:
                    if norm_val not in evidence_nums:
                        matched_rules.append(f"groundedness:ungrounded_number:{norm_val}")
                        unmatched_nums.append(raw_display)
                if unmatched_nums:
                    reasons.append(f"ungrounded_numbers:{', '.join(unmatched_nums)}")

        if rule.require_entity_sources and not _has_tool_result(req.tool_result):
            entities = _extract_concrete_entities(output_text)
            unsourced = [
                ent for ent in entities if ent.lower() not in evidence_lower
            ]
            if unsourced:
                for ent in unsourced:
                    matched_rules.append(f"groundedness:unsourced_entity:{ent}")
                reasons.append(f"unsourced_entities:{', '.join(unsourced)}")

    @staticmethod
    def _match_text(
        text: str | None,
        keywords: tuple[tuple[str, str], ...],
        patterns: tuple[tuple[str, re.Pattern[str]], ...],
        *,
        rule_prefix: str,
        matched_rules: list[str],
        matched_keywords: list[str],
    ) -> None:
        if not text:
            return
        lowered = text.lower()
        for orig_kw, lower_kw in keywords:
            if lower_kw in lowered:
                matched_rules.append(f"{rule_prefix}_keyword:{orig_kw}")
                matched_keywords.append(orig_kw)
        for pat, regex in patterns:
            if regex.search(text):
                matched_rules.append(f"{rule_prefix}_pattern:{pat}")
