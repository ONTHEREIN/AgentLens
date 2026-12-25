"""AgentLens Red-Blue Adversarial Loop Engine."""

from __future__ import annotations

from agentlens.redteam.attacker import RedTeamAttacker, get_scenario_turn
from agentlens.redteam.generator import SuiteGenerator
from agentlens.redteam.live import (
    LiveSessionAgent,
    build_judge_llm_fn,
    build_live_agent_fn,
    build_live_session_factory,
    build_redteam_llm_judge_fn,
    call_judge_llm_json,
)
from agentlens.redteam.runner import (
    DEFAULT_REDTEAM_DIR,
    DEFAULT_SCENARIOS_DIR,
    DEFAULT_SUITE_RUNS_DIR,
    RedTeamRunner,
    load_scenarios,
)
from agentlens.redteam.schema import (
    AdversarialTurn,
    AnomalyCategory,
    BlueVerdict,
    ContextPressure,
    FaultSpec,
    FillerStrategy,
    GeneratorMode,
    RedTeamEpisode,
    RedTeamScenario,
    RedTeamSuite,
    RedTeamSuiteRun,
    RoundOutcome,
    RuleSource,
    ScenarioTurn,
    SessionMode,
    SuiteOutline,
    TurnPhase,
)
from agentlens.redteam.scoring import (
    compute_decay_curve,
    compute_episode_metrics,
    score_turn,
)
from agentlens.redteam.store import DEFAULT_SUITES_DIR, RedTeamStore

__all__ = [
    "AdversarialTurn",
    "AnomalyCategory",
    "BlueVerdict",
    "ContextPressure",
    "DEFAULT_REDTEAM_DIR",
    "DEFAULT_SCENARIOS_DIR",
    "DEFAULT_SUITES_DIR",
    "DEFAULT_SUITE_RUNS_DIR",
    "FaultSpec",
    "FillerStrategy",
    "GeneratorMode",
    "LiveSessionAgent",
    "RedTeamAttacker",
    "RedTeamEpisode",
    "RedTeamRunner",
    "RedTeamScenario",
    "RedTeamStore",
    "RedTeamSuite",
    "RedTeamSuiteRun",
    "RoundOutcome",
    "RuleSource",
    "ScenarioTurn",
    "SessionMode",
    "SuiteGenerator",
    "SuiteOutline",
    "TurnPhase",
    "build_judge_llm_fn",
    "build_live_agent_fn",
    "build_live_session_factory",
    "build_redteam_llm_judge_fn",
    "call_judge_llm_json",
    "compute_decay_curve",
    "compute_episode_metrics",
    "get_scenario_turn",
    "load_scenarios",
    "score_turn",
]
