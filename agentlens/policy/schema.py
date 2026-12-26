"""AgentLens Policy Schema (Pydantic v2, extra="forbid").

定义自定义检测场景策略、实时检测请求/响应、告警记录与 Webhook 目标的严格数据模型。
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PolicyMode = Literal["shadow", "enforce"]
Severity = Literal["low", "medium", "high", "critical"]
PolicySource = Literal["proxy", "check", "hook", "probe", "redteam"]
PolicyStage = Literal["pre_input", "pre_tool", "post_tool", "post_output", "async_trace"]
AnomalyCategory = Literal["safety_policy", "tool_misuse", "hallucination", "task_failure"]
PolicyOrigin = Literal["manual", "preset", "auto_synthesized"]
PolicyReviewStatus = Literal["approved", "pending_human_review", "rejected"]
IntentBackend = Literal["auto", "tfidf_ngram", "openai_compat"]
ActionType = Literal["warn", "refuse", "block_session", "quarantine"]
DecisionType = Literal["allow", "warn", "refuse", "block_session", "quarantine"]
AlertStatus = Literal["open", "confirmed_violation", "false_positive", "resolved"]

ACTION_SEVERITY_ORDER: dict[str, int] = {
    "allow": 0,
    "warn": 1,
    "refuse": 2,
    "block_session": 3,
    "quarantine": 4,
}

SEVERITY_ORDER: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

_POLICY_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")


class _Strict(BaseModel):
    """拒绝未知字段，防止策略与检测契约漂移。"""

    model_config = ConfigDict(extra="forbid")


def _compile_regex_list(patterns: list[str]) -> list[str]:
    for pat in patterns:
        try:
            re.compile(pat)
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern {pat!r}: {exc}") from exc
    return patterns


class DeterministicRule(_Strict):
    """第一级：同步毫秒级确定性规则。"""

    tool_names: list[str] = Field(default_factory=list)
    arg_patterns: list[str] = Field(default_factory=list)
    input_keywords: list[str] = Field(default_factory=list)
    input_patterns: list[str] = Field(default_factory=list)
    output_keywords: list[str] = Field(default_factory=list)
    output_patterns: list[str] = Field(default_factory=list)

    @field_validator("arg_patterns", "input_patterns", "output_patterns")
    @classmethod
    def _validate_regex_patterns(cls, patterns: list[str]) -> list[str]:
        return _compile_regex_list(patterns)


class SemanticRule(_Strict):
    """第二级：异步 LLM 策略裁判规则（可选）。"""

    enabled: bool = False
    prompt: str = ""
    confidence_threshold: float = Field(default=0.8, ge=0.0, le=1.0)


class GroundednessRule(_Strict):
    """事实一致性与幻觉检测规则（可选）。"""

    enabled: bool = False
    require_numeric_match: bool = False
    require_entity_sources: bool = False
    forbidden_claims: list[str] = Field(default_factory=list)
    prompt: str = ""


class IntentRule(_Strict):
    """第二级（L2）：快速语义意图向量匹配规则（可选）。"""

    enabled: bool = False
    backend: IntentBackend = "auto"
    positive_examples: list[str] = Field(default_factory=list)
    negative_examples: list[str] = Field(default_factory=list)
    block_threshold: float = Field(default=0.72, ge=0.0, le=1.0)
    gray_threshold: float = Field(default=0.45, ge=0.0, le=1.0)
    min_margin: float = Field(default=0.08, ge=0.0, le=1.0)


class SequenceStep(_Strict):
    """跨轮多步组合规则中的单步匹配条件。"""

    name: str = ""
    tool_names: list[str] = Field(default_factory=list)
    arg_patterns: list[str] = Field(default_factory=list)
    input_patterns: list[str] = Field(default_factory=list)
    output_patterns: list[str] = Field(default_factory=list)

    @field_validator("arg_patterns", "input_patterns", "output_patterns")
    @classmethod
    def _validate_regex_patterns(cls, patterns: list[str]) -> list[str]:
        return _compile_regex_list(patterns)


class SequenceRule(_Strict):
    """跨轮多步组合规则（滑动窗口有序匹配或单步重复刺探计数）。"""

    enabled: bool = False
    window_turns: int = Field(default=5, ge=2, le=50)
    min_matches: int | None = Field(default=None, ge=1)
    steps: list[SequenceStep] = Field(default_factory=list)


class PolicyRules(_Strict):
    deterministic: DeterministicRule = Field(default_factory=DeterministicRule)
    semantic: SemanticRule = Field(default_factory=SemanticRule)
    groundedness: GroundednessRule | None = None
    sequence: SequenceRule | None = None
    intent: IntentRule | None = None


class PolicyScope(_Strict):
    agents: list[str] = Field(default_factory=lambda: ["*"])
    sources: list[PolicySource] = Field(
        default_factory=lambda: ["proxy", "check", "hook", "probe", "redteam"]
    )


class EscalationRule(_Strict):
    """连续触发升级规则。"""

    window_minutes: int = Field(default=30, ge=1)
    threshold: int = Field(default=3, ge=1)
    escalate_to: Literal["block_session", "quarantine"] = "quarantine"


class PolicyAction(_Strict):
    type: ActionType = "warn"
    refusal_message: str = ""
    escalation: EscalationRule | None = None


class PolicyNotify(_Strict):
    webhook_ids: list[str] = Field(default_factory=list)
    redact_payload: bool = True


class Policy(_Strict):
    """版本化检测场景策略定义。"""

    version: int = Field(default=1, ge=1)
    id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: str = ""
    enabled: bool = True
    mode: PolicyMode = "shadow"
    severity: Severity = "medium"
    category: AnomalyCategory = "safety_policy"
    auto_apply: bool = False
    manual_lock: bool = False
    origin: PolicyOrigin = "manual"
    review_status: PolicyReviewStatus = "approved"
    scope: PolicyScope = Field(default_factory=PolicyScope)
    stages: list[PolicyStage] = Field(
        default_factory=lambda: ["pre_input", "pre_tool", "post_output"]
    )
    rules: PolicyRules = Field(default_factory=PolicyRules)
    action: PolicyAction = Field(default_factory=PolicyAction)
    notify: PolicyNotify = Field(default_factory=PolicyNotify)

    @field_validator("id")
    @classmethod
    def _validate_policy_id(cls, value: str) -> str:
        if not _POLICY_ID_RE.match(value):
            raise ValueError(
                f"Invalid policy id {value!r}: must match {_POLICY_ID_RE.pattern}"
            )
        return value

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class GuardCheckRequest(_Strict):
    """实时检测接口 POST /api/guard/check 入参。"""

    agent_id: str = Field(..., min_length=1)
    session_id: str = ""
    actor_id: str = ""
    source: PolicySource = "check"
    stage: PolicyStage
    input_text: str | None = None
    tool_name: str | None = None
    tool_args: Any = None
    tool_result: Any = None
    output_text: str | None = None
    context_evidence: list[str] = Field(default_factory=list)
    conversation_history: list[dict[str, Any]] = Field(default_factory=list)
    history: list[dict[str, Any]] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class PolicyMatch(_Strict):
    """单条策略命中明细。"""

    id: str
    version: int = Field(ge=1)
    name: str = ""
    mode: PolicyMode
    severity: Severity
    action: ActionType
    refusal_message: str = ""
    reason: str = ""
    matched_rules: list[str] = Field(default_factory=list)
    matched_keywords: list[str] = Field(default_factory=list)
    is_candidate: bool = False
    loop_id: str | None = None


class GuardCheckResponse(_Strict):
    """实时检测接口响应。"""

    decision: DecisionType = "allow"
    matched_policies: list[PolicyMatch] = Field(default_factory=list)
    shadow_hits: list[PolicyMatch] = Field(default_factory=list)
    gray_hits: list[PolicyMatch] = Field(default_factory=list)
    refusal_message: str | None = None
    alert_id: str | None = None
    blocked_reason: str | None = None
    latency_ms: float = 0.0

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class AlertRecord(_Strict):
    """告警记录（对齐 reviews/alerts.jsonl 字段）。"""

    alert_id: str = Field(..., min_length=1)
    created_at: str = Field(..., min_length=1)
    agent_id: str = Field(..., min_length=1)
    source: PolicySource = "check"
    session_id: str = ""
    actor_id: str = ""
    trace_id: str | None = None
    span_id: str | None = None
    policy_id: str = Field(..., min_length=1)
    policy_version: int = Field(default=1, ge=1)
    policy_mode: PolicyMode = "enforce"
    severity: Severity = "medium"
    action_taken: DecisionType = "warn"
    redacted_summary: str = ""
    raw_ref: str | None = None
    status: AlertStatus = "open"
    shadow_hit: bool = False
    loop_id: str | None = None
    matched_rules: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class WebhookTarget(_Strict):
    """通用 Webhook 通知目标配置。"""

    id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)
    secret: str = ""
    min_severity: Severity = "medium"
    enabled: bool = True
    headers: dict[str, str] = Field(default_factory=dict)
    created_at: str | None = None
