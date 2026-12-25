"""AgentLens 内置 AI 助手核心包（零新增第三方依赖）。"""

from .config import (
    ASSISTANT_ENV_FILE,
    JUDGE_ENV_FILE,
    AssistantConfig,
    load_assistant_config,
)
from .engine import (
    MAX_HISTORY_MESSAGES,
    MAX_TOOL_STEPS,
    TURN_TIMEOUT_SECONDS,
    build_system_prompt,
    derive_session_title,
    run_assistant_turn,
)
from .llm_client import (
    AssistantLLMError,
    AssistantTurn,
    ToolCall,
    call_assistant_llm,
)
from .store import (
    ACTION_STATUSES,
    ACTION_TTL_SECONDS,
    DEFAULT_ASSISTANT_DB_PATH,
    AssistantStore,
    AssistantStoreError,
)
from .tools import (
    MAX_TOOL_RESULT_BYTES,
    TOOLS,
    AssistantHost,
    ToolActionError,
    ToolSpec,
    execute_action,
    execute_tool_call,
    get_tools_for_role,
    summarize_tool_result,
    tool_label,
    truncate_tool_result,
)

__all__ = [
    "ACTION_STATUSES",
    "ACTION_TTL_SECONDS",
    "ASSISTANT_ENV_FILE",
    "AssistantConfig",
    "AssistantHost",
    "AssistantLLMError",
    "AssistantStore",
    "AssistantStoreError",
    "AssistantTurn",
    "DEFAULT_ASSISTANT_DB_PATH",
    "JUDGE_ENV_FILE",
    "MAX_HISTORY_MESSAGES",
    "MAX_TOOL_RESULT_BYTES",
    "MAX_TOOL_STEPS",
    "TOOLS",
    "TURN_TIMEOUT_SECONDS",
    "ToolActionError",
    "ToolCall",
    "ToolSpec",
    "build_system_prompt",
    "call_assistant_llm",
    "derive_session_title",
    "execute_action",
    "execute_tool_call",
    "get_tools_for_role",
    "load_assistant_config",
    "run_assistant_turn",
    "summarize_tool_result",
    "tool_label",
    "truncate_tool_result",
]
