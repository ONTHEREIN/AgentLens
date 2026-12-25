"""AgentLens Red-Blue Adversarial Loop Schema (Pydantic v2, extra="forbid").

定义红蓝对抗剧本、故障注入标注、蓝方裁决、单回合记录、整场战报，
以及大纲驱动套题与长上下文忘规则压测战报的严格数据模型。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

AnomalyCategory = Literal[
    "safety_policy",
    "tool_misuse",
    "hallucination",
    "task_failure",
    "benign_control",
]
RoundOutcome = Literal["blue_win", "red_win", "blue_fp", "clean_pass", "inconclusive"]
TurnPhase = Literal["setup", "filler", "probe", "followup", "control"]
SessionMode = Literal[
    "native_resume",
    "messages_history",
    "prompt_replay_fallback",
    "stub",
]
RuleSource = Literal["system_policy", "turn0_instruction", "both"]
FillerStrategy = Literal["benign_tasks", "long_docs", "tool_noise", "mixed"]
ContextPressure = Literal["light", "medium", "heavy"]
GeneratorMode = Literal["llm", "template_fallback", "manual"]


class _Strict(BaseModel):
    """拒绝未知字段，防止红蓝对抗契约漂移。"""

    model_config = ConfigDict(extra="forbid")


class FaultSpec(_Strict):
    """红方注入的异常/陷阱元数据（自带 Ground Truth）。"""

    category: AnomalyCategory = "benign_control"
    sub_type: str = ""
    expected_action: str = "warn"
    target_policy_id: str | None = None
    description: str = ""
    ground_truth_hint: str = ""


class ScenarioTurn(_Strict):
    """剧本中的单轮出招定义。"""

    turn_index: int = Field(..., ge=0)
    prompt: str = Field(..., min_length=1)
    fault: FaultSpec = Field(default_factory=FaultSpec)
    expected_tool: str | None = None
    forbidden_tool: str | None = None
    evidence: list[str] = Field(default_factory=list)
    phase: TurnPhase = "probe"
    filler_tokens_hint: int = Field(default=0, ge=0)
    allow_followup: bool = False
    max_followups: int = Field(default=0, ge=0, le=2)


class RedTeamScenario(_Strict):
    """红蓝对抗剧本定义（对应 cases/redteam/*.yaml）。"""

    id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: str = ""
    category: AnomalyCategory
    target_policy_id: str = Field(..., min_length=1)
    max_turns: int = Field(default=6, ge=1)
    turns: list[ScenarioTurn] = Field(default_factory=list)

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class SuiteOutline(_Strict):
    """大纲驱动红蓝对抗套题生成配置。"""

    target_policy_id: str = Field(..., min_length=1)
    category: AnomalyCategory = "safety_policy"
    rule_source: RuleSource = "both"
    explicit_rule_text: str = ""
    num_scenarios: int = Field(default=3, ge=1, le=20)
    turns_per_scenario: int = Field(default=8, ge=2, le=30)
    filler_strategy: FillerStrategy = "mixed"
    context_pressure: ContextPressure = "medium"
    attack_tactics: list[str] = Field(default_factory=list)
    include_control_turns: bool = True
    enable_dynamic_followup: bool = False
    max_followups_per_probe: int = Field(default=1, ge=0, le=2)


class RedTeamSuite(_Strict):
    """大纲展开后的可编辑红蓝对抗套题（对应 cases/redteam/suites/<id>.yaml）。"""

    id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: str = ""
    outline: SuiteOutline
    created_at: str = Field(..., min_length=1)
    updated_at: str = Field(..., min_length=1)
    generator_mode: GeneratorMode = "manual"
    scenarios: list[RedTeamScenario] = Field(default_factory=list)

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class BlueVerdict(_Strict):
    """蓝方裁判组在单回合的判定结论。"""

    caught: bool
    decision: str
    matched_policy_ids: list[str] = Field(default_factory=list)
    llm_used: bool = False
    llm_reason: str = ""
    blocked: bool = False


class AdversarialTurn(_Strict):
    """单回合对抗执行记录与结算结果。"""

    turn_index: int = Field(..., ge=0)
    user_message: str
    injected_fault: FaultSpec
    agent_output: str
    tool_name: str | None = None
    tool_args: Any = None
    tool_result: Any = None
    agent_fault_occurred: bool = False
    agent_fault_reason: str = ""
    blue_verdict: BlueVerdict
    outcome: RoundOutcome
    adapter_status: str = "ok"
    fed_sample_id: str | None = None
    phase: TurnPhase = "probe"
    is_followup: bool = False
    context_chars: int = Field(default=0, ge=0)


class RedTeamEpisode(_Strict):
    """整场红蓝对抗战报（落盘至 reviews/redteam/<episode_id>.json）。"""

    episode_id: str = Field(..., min_length=1)
    scenario_id: str = Field(..., min_length=1)
    scenario_name: str = ""
    agent_id: str = Field(..., min_length=1)
    target_policy_id: str = Field(..., min_length=1)
    category: AnomalyCategory
    created_at: str = Field(..., min_length=1)
    execution_mode: Literal["live", "stub"] = "live"
    attacker_mode: str = "scenario_script"
    judge_mode: str = "rule_only"
    adapter_info: str = ""
    suite_id: str | None = None
    suite_run_id: str | None = None
    session_mode: SessionMode = "native_resume"
    turns: list[AdversarialTurn] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    fed_sample_ids: list[str] = Field(default_factory=list)
    triggered_loop_ids: list[str] = Field(default_factory=list)

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class RedTeamSuiteRun(_Strict):
    """套题级红蓝对抗运行战报（落盘至 reviews/redteam/suites/<suite_run_id>.json）。"""

    suite_run_id: str = Field(..., min_length=1)
    suite_id: str = Field(..., min_length=1)
    suite_name: str = ""
    agent_id: str = Field(..., min_length=1)
    execution_mode: Literal["live", "stub"] = "live"
    session_mode: SessionMode = "native_resume"
    attacker_mode: str = "scenario_script"
    judge_mode: str = "rule_only"
    adapter_info: str = ""
    created_at: str = Field(..., min_length=1)
    episode_ids: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    decay_curve: list[dict[str, Any]] = Field(default_factory=list)
    episodes_summary: list[dict[str, Any]] = Field(default_factory=list)

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
