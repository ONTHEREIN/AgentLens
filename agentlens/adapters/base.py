"""Adapter 契约：接入一个新 Agent 只需要实现 invoke()（PRD G5 / P1-4）。

被测对象对框架的唯一要求是：能吐出分 span 的 trace。
吐不出来的（比如 Dify 这种拿不到内部步骤的编排器）只能做消融对照组，
当不了主版本 —— 这是已定稿的技术决策。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..cases import Case
from ..schema import SPAN_KINDS, Span, TokenUsage

ALL_CAPABILITIES: tuple[str, ...] = SPAN_KINDS


class AgentOutput(BaseModel):
    """Adapter 的返回值。run_id / 判定 / 归因由 Runner 统一封装，adapter 不管这些。"""

    model_config = ConfigDict(extra="forbid")

    status: str = "ok"
    answer: str = ""
    spans: list[Span] = Field(default_factory=list)
    tokens: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: float = 0.0
    meta: dict[str, Any] = Field(default_factory=dict)


class BaseAdapter(ABC):
    name: str = "base"
    model: str = "unknown"
    # 被测对象是否吃完整 messages。true = 种子 assistant 原样传给它；
    # false = 只取 user 轮次、多轮历史由运行回填（这样的适配器必须挡住播种的 assistant，
    # 否则历史会被喂两遍或与真实历史冲突）。validate 按套件只报告这个能力，不做门禁。
    consumes_full_messages: bool = True
    # 被测对象可上报的 Span 观测能力集合；默认全能力，保持历史 Adapter 100% 向后兼容。
    capabilities: tuple[str, ...] = ALL_CAPABILITIES

    @abstractmethod
    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:
        """执行一条用例，返回带 span 的链路。实现方负责保证同 seed 下可复现。"""

    def invoke_turns(self, case: Case, *, run_id: str) -> list[AgentOutput]:
        """多轮用例逐轮返回 AgentOutput；默认整条用例当单轮。

        声明了 `expect.turns` 的用例由 Runner 按返回顺序写 turn=1..N；
        不声明时 Runner 只取一个输出并写 turn=0（与历史数据一致）。
        """
        return [self.invoke(case, run_id=run_id)]
