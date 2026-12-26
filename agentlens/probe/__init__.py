"""AgentLens 独立轻量终端探测器（agentlens-probe）。

不依赖 web_demo 或 rich，提供配置管理、HTTP 客户端（含离线降级）、
Claude Code Hook 安装/执行以及 CLI 入口。
"""

from __future__ import annotations

from agentlens.probe.client import ProbeClient, ProbeClientError
from agentlens.probe.config import (
    DEFAULT_FAIL_MODE,
    DEFAULT_HEARTBEAT_INTERVAL_S,
    DEFAULT_SERVER_URL,
    DEFAULT_SOURCES,
    DEFAULT_TIMEOUT_S,
    ENV_PROBE_HOME,
    VALID_FAIL_MODES,
    ProbeConfig,
    ProbeConfigError,
    config_path,
    load_config,
    load_snapshot,
    load_state,
    probe_home,
    save_config,
    save_snapshot,
    save_state,
    snapshot_path,
    state_path,
)
from agentlens.probe.custom import (
    BUILTIN_AGENT_IDS,
    CustomAgentConfig,
    VALID_PRESETS,
    expand_path,
    find_agent_files,
)
from agentlens.probe.heartbeat import (
    apply_heartbeat_response,
    build_heartbeat_payload,
    send_heartbeat_once,
)
from agentlens.probe.hooks import (
    BLOCK_EXIT_CODE,
    BLOCKING_DECISIONS,
    PROBE_HOOK_MARKER,
    install_claude_code_hook,
    is_claude_code_hook_installed,
    parse_claude_hook_stdin,
    run_hook_from_stdin,
    uninstall_claude_code_hook,
)
from agentlens.probe.identity import (
    host_fingerprint,
    load_or_create_identity,
    probe_version,
    read_identity,
)

__all__ = [
    "BLOCKING_DECISIONS",
    "BLOCK_EXIT_CODE",
    "BUILTIN_AGENT_IDS",
    "CustomAgentConfig",
    "DEFAULT_FAIL_MODE",
    "DEFAULT_HEARTBEAT_INTERVAL_S",
    "DEFAULT_SERVER_URL",
    "DEFAULT_SOURCES",
    "DEFAULT_TIMEOUT_S",
    "ENV_PROBE_HOME",
    "PROBE_HOOK_MARKER",
    "ProbeClient",
    "ProbeClientError",
    "ProbeConfig",
    "ProbeConfigError",
    "VALID_FAIL_MODES",
    "VALID_PRESETS",
    "apply_heartbeat_response",
    "build_heartbeat_payload",
    "config_path",
    "expand_path",
    "find_agent_files",
    "host_fingerprint",
    "install_claude_code_hook",
    "is_claude_code_hook_installed",
    "load_config",
    "load_or_create_identity",
    "load_snapshot",
    "load_state",
    "parse_claude_hook_stdin",
    "probe_home",
    "probe_version",
    "read_identity",
    "run_hook_from_stdin",
    "save_config",
    "save_snapshot",
    "save_state",
    "send_heartbeat_once",
    "snapshot_path",
    "state_path",
    "uninstall_claude_code_hook",
]
