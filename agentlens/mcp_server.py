"""AgentLens 标准 MCP Server（Model Context Protocol, stdio JSON-RPC 2.0）。

零新增第三方依赖（仅使用 Python 标准库及现有 pydantic / PyYAML / rich），
将 AgentLens 的核心评测、门禁、三臂配对验证、OTel 导入、故障注入、毫秒级索引查询、
被测智能体注册表管理，以及运行时安全告警查询、策略查看与策略调优闭环启动暴露为 14 个标准 MCP Tools，
供 Claude Code / Cursor / Antigravity 等客户端直接调用。

协议约束：
- 仅通过 `stdout` 逐行输出 JSON-RPC 2.0 响应（每行一条 JSON，立即 flush）；
- 所有日志、诊断信息与工具内部可能的 print 输出一律重定向至 `stderr`，绝不污染 `stdout`；
- 兼容 MCP 协议版本 `2024-11-05` 与 `2025-03-26`；
- 工具执行异常统一转换为符合 MCP 规范的 `isError: true` 结果，不让服务进程崩溃退出。

启动方式：
    python -m agentlens mcp
    python -m agentlens mcp --root /path/to/AgentLens --index-db /path/to/index.db
    agentlens-mcp
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hmac
import json
import os
import sys
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, TextIO
from urllib.parse import urlparse

import yaml

from . import __version__
from .adapters.campus_copilot import CampusCopilotAdapter
from .adapters.dsh import DshAdapter
from .adapters.library import LibraryAdapter
from .adapters.onegzus import RECORDINGS as DEFAULT_ONEGZUS_RECORDINGS, OneGzusAdapter
from .adapters.otel import OtelAdapter
from .audit import case_row, gate, heatmap, run_detail
from .cases import Case, CaseError, load_cases
from .index import IndexStore, check_parity
from .ingest.otel import import_otel_file
from .inject import mutant_case, mutate
from .loop import LoopError, PolicyDatasetStore, PolicyLoopEngine
from .paired import adjudicate, to_defect_verification
from .paths import DATA_DIR
from .policy.alerts import ALERT_SEVERITIES, ALERT_STATUSES, AlertStore
from .policy.engine import PolicyEngine
from .policy.store import PolicyStore
from .registry import AgentRegistry, RegistryError
from .report import load_case_index, write_report
from .runner import load_run, run as run_eval_engine
from .tool_catalog import discover_tool_catalog, load_tool_catalog

ROOT = DATA_DIR
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

ADAPTERS: dict[str, type] = {
    "campus_copilot": CampusCopilotAdapter,
    "onegzus": OneGzusAdapter,
    "library": LibraryAdapter,
    "dsh": DshAdapter,
    "otel": OtelAdapter,
}

# JSON-RPC 2.0 标准错误码
JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603


def _tool_definitions() -> list[dict[str, Any]]:
    """返回 14 个核心 MCP Tool 的元数据与 JSON Schema 定义。"""
    adapter_names = sorted(ADAPTERS)
    return [
        {
            "name": "agentlens_validate_cases",
            "description": (
                "校验 AgentLens 测试用例 YAML 文件或目录（fail-fast）。"
                "Validate AgentLens YAML test cases (file or directory) without executing them."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "用例 YAML 文件或目录路径（相对仓库根目录或绝对路径）。Path to a YAML file or case directory.",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_run_eval",
            "description": (
                "执行 AgentLens 离线回放评测并落盘到 results/<run_id>/，返回摘要、可靠性分、热力图与失败列表。"
                "Run offline replay evaluation, persist traces/summary, and return metrics, reliability score, heatmap, and failures."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "用例 YAML 文件或目录路径（省略时自动使用注册表智能体的 cases_dir）。Path to YAML case file or directory.",
                    },
                    "adapter": {
                        "type": "string",
                        "default": "campus_copilot",
                        "description": (
                            f"被测适配器名（内置：{', '.join(adapter_names)}）或注册表中已启用的自定义 agent_id。"
                            "Built-in adapter name or registered agent_id."
                        ),
                    },
                    "filters": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "default": None,
                        "description": "过滤器列表，格式 key:value（支持 tag / dimension / source / id）。Optional filter specs.",
                    },
                    "repeat": {
                        "type": "integer",
                        "minimum": 1,
                        "default": 1,
                        "description": "同用例重跑次数（默认 1）。Number of repetitions per case.",
                    },
                    "name": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "正式运行名称（如 v2）；命名后审计台视为正式结论。Optional official run name.",
                    },
                    "llm_judge": {
                        "type": "boolean",
                        "default": False,
                        "description": "是否启用 LLM 忠实度裁判（默认 false，优先命中缓存）。Enable LLM faithfulness judge.",
                    },
                    "judge_profile": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "LLM 裁判 Domain Profile 名称或 YAML 路径（省略时优先使用注册表配置，回退 campus）。LLM judge profile.",
                    },
                    "judge_cache_only": {
                        "type": "boolean",
                        "default": False,
                        "description": "LLM 裁判只命中 judgements/ 缓存，未命中不联网、只标记降级（配合 llm_judge，离线 / CI 用）。Judge from cache only; never call the API.",
                    },
                    "record_dir": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "录制目录路径（library / otel / http 适配器回放时可选指定）。Optional recordings directory.",
                    },
                    "html": {
                        "type": "boolean",
                        "default": False,
                        "description": "是否生成自包含 HTML 报告（results/<run_id>/report.html）。Generate self-contained HTML report.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_compare_runs",
            "description": (
                "基线门禁对比（audit.gate）：按用例逐条比对基线与当前运行的新增回归、修复数、McNemar p 值与 p90 耗时变化。"
                "Compare baseline and current runs with regression and p90 latency gating."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "baseline_run": {
                        "type": "string",
                        "description": "基线 run_id 或运行目录路径。Baseline run_id or directory path.",
                    },
                    "current_run": {
                        "type": "string",
                        "description": "本次 run_id 或运行目录路径。Current run_id or directory path.",
                    },
                    "max_regressions": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": "允许的新增失败条数（默认 0）。Maximum allowed regressions.",
                    },
                    "latency_tolerance": {
                        "type": "number",
                        "minimum": 0,
                        "default": 0.2,
                        "description": "允许的 p90 耗时涨幅比例（默认 0.2 即 20%）。Allowed p90 latency increase ratio.",
                    },
                },
                "required": ["baseline_run", "current_run"],
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_paired_verify",
            "description": (
                "三臂配对验证（paired.adjudicate + to_defect_verification）：对比基线 / 候选 / 无改动对照三臂，"
                "区分真实修复（fixed）、自然波动（fluctuated）、回归（regressed）与证据不足（insufficient）。"
                "Run 3-arm paired verification across baseline, candidate, and control runs."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "baseline_run": {
                        "type": ["string", "null"],
                        "description": "基线臂 run_id 或路径。Baseline arm run_id or path.",
                    },
                    "candidate_run": {
                        "type": ["string", "null"],
                        "description": "候选修复臂 run_id 或路径。Candidate arm run_id or path.",
                    },
                    "control_run": {
                        "type": ["string", "null"],
                        "description": "无改动对照臂 run_id 或路径（传 null 表示缺臂，强制判 insufficient）。Control arm run_id or path.",
                    },
                    "threshold": {
                        "type": ["integer", "null"],
                        "minimum": 1,
                        "default": None,
                        "description": "样本量门槛（可选，未达门槛时总裁决为 inconclusive）。Optional minimum sample threshold.",
                    },
                },
                "required": ["baseline_run", "candidate_run", "control_run"],
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_import_otel",
            "description": (
                "导入外部 Agent 的标准 OTLP / OpenInference JSON 录制为 AgentLens 离线录制格式。"
                "Import external OTLP/OpenInference JSON traces into AgentLens offline recordings."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "OTLP JSON 文件或目录路径。Path to an OTLP JSON file or directory.",
                    },
                    "case_id": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "单文件导入时指定的目标 case_id（可选）。Optional target case_id for single-file import.",
                    },
                    "suite": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "可选套件子目录名。Optional suite subdirectory name.",
                    },
                    "out_dir": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "输出录制目录（默认 <root>/recordings/otel）。Output recordings directory.",
                    },
                    "plan_tool": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "显式规划工具名（可选）。Optional explicit planning tool name.",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_inject_faults",
            "description": (
                "基于 tools.yaml 与真实录制生成已知根因层的故障注入校准变异集（用于裁判与归因校准）。"
                "Generate fault-injection calibration mutants from recordings and tools.yaml."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cases_path": {
                        "type": "string",
                        "description": "基准用例目录或文件路径。Path to baseline cases directory or file.",
                    },
                    "tools_path": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "tools.yaml 路径（可选，默认自动发现套件目录下 tools.yaml）。Optional path to tools.yaml.",
                    },
                    "recordings_dir": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "录制目录路径（可选，默认按套件名自动定位）。Optional recordings directory.",
                    },
                    "out_dir": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "变异用例输出目录（默认 <root>/cases/calibration）。Output directory for mutant cases.",
                    },
                },
                "required": ["cases_path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_query_runs",
            "description": (
                "通过 SQLite 派生索引（IndexStore）毫秒级查询历史评测运行列表。"
                "Query historical evaluation runs via IndexStore."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "adapter": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "按适配器名称筛选（可选）。Filter by adapter name.",
                    },
                    "official_only": {
                        "type": "boolean",
                        "default": False,
                        "description": "是否仅返回已命名的正式运行（默认 false）。Only return named official runs.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 20,
                        "description": "最大返回条数（默认 20）。Maximum number of runs to return.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_query_traces",
            "description": (
                "通过 SQLite 派生索引（IndexStore）按运行、适配器、维度、归因层、规则结论或用例 ID 筛选 Trace 索引行。"
                "Filter indexed trace rows via IndexStore without scanning JSONL files."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "按 run_id 筛选。Filter by run_id.",
                    },
                    "adapter": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "按适配器筛选。Filter by adapter.",
                    },
                    "dimension": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "按评测维度筛选。Filter by dimension.",
                    },
                    "layer": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "按归因层筛选（如 L1 / L2 / L3 / L4 / L5 / L6 / L0）。Filter by attribution layer.",
                    },
                    "rule": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "按规则判定筛选（pass / fail / skip）。Filter by rule verdict.",
                    },
                    "case_id": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "按用例 ID 筛选。Filter by case_id.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50,
                        "description": "最大返回条数（默认 50）。Maximum number of trace rows to return.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_get_trace",
            "description": (
                "通过 IndexStore 字节偏移精确定位并回读单条完整原始 Trace（含全部 Span 证据链、判定与分层归因）。"
                "Fetch a single complete Trace (including all spans and attribution) via IndexStore."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {
                        "type": "string",
                        "description": "运行 ID。Target run_id.",
                    },
                    "case_id": {
                        "type": "string",
                        "description": "用例 ID。Target case_id.",
                    },
                    "turn": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": "多轮对话轮次（单轮用例为 0，默认 0）。Turn index (default 0).",
                    },
                },
                "required": ["run_id", "case_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_reindex",
            "description": (
                "增量同步或全量重建 SQLite 派生索引，并可选执行与原始文件的一致性校验（check_parity）。"
                "Sync or rebuild the SQLite IndexStore and optionally run parity checks."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "rebuild": {
                        "type": "boolean",
                        "default": False,
                        "description": "是否强制删库全量重建（默认 false，增量同步）。Force full rebuild.",
                    },
                    "check": {
                        "type": "boolean",
                        "default": False,
                        "description": "同步后是否执行与原始文件的一致性校验（默认 false）。Run parity check after sync.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "agentlens_manage_agent",
            "description": (
                "管理被测智能体注册表（AgentRegistry）：支持 list / get / add / update / enable / disable / remove / test；"
                "永不回传明文 api_key；删除磁盘关联文件时必须传入与 agent_id 一致的 confirm_id。"
                "Manage registered agents in AgentRegistry (CRUD, enable/disable, connectivity test)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "get", "add", "update", "enable", "disable", "remove", "test"],
                        "description": "管理动作：list / get / add / update / enable / disable / remove / test。",
                    },
                    "agent_id": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "目标智能体 ID（get / update / enable / disable / remove / test 必填，add 可选）。",
                    },
                    "spec": {
                        "type": ["object", "null"],
                        "default": None,
                        "description": "智能体配置对象（add 时为完整 spec，update 时为局部 patch）。",
                    },
                    "api_key": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "可选 HTTP API Key（仅写入 .local/agent_secrets.json，绝不写 YAML 或回传明文）。",
                    },
                    "init_scaffold": {
                        "type": "boolean",
                        "default": False,
                        "description": "add 时是否自动生成 smoke_001.yaml 与 tools.yaml（默认 false）。",
                    },
                    "confirm_id": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "remove 勾选磁盘清理时必须提供与 agent_id 一致的确认 ID。",
                    },
                    "delete_cases": {
                        "type": "boolean",
                        "default": False,
                        "description": "remove 时是否同时删除用例目录（需 confirm_id == agent_id）。",
                    },
                    "delete_recordings": {
                        "type": "boolean",
                        "default": False,
                        "description": "remove 时是否同时删除录制目录（需 confirm_id == agent_id）。",
                    },
                    "delete_results": {
                        "type": "boolean",
                        "default": False,
                        "description": "remove 时是否同时删除历史运行结果（需 confirm_id == agent_id）。",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
        {
            "name": "list_alerts",
            "description": (
                "查询运行时安全告警脱敏摘要列表（按 severity / policy_id / status / limit 筛选）。"
                "绝不返回敏感原文或 raw_ref 内容，供 IDE 中的开发者/管理员安全排障。"
                "List redacted runtime security alerts filtered by severity, policy_id, status, and limit (never exposes raw_ref content)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "severity": {
                        "type": ["string", "null"],
                        "enum": ["low", "medium", "high", "critical", None],
                        "default": None,
                        "description": "按严重度筛选（low / medium / high / critical）。Filter by severity.",
                    },
                    "policy_id": {
                        "type": ["string", "null"],
                        "default": None,
                        "description": "按策略 ID 筛选。Filter by policy_id.",
                    },
                    "status": {
                        "type": ["string", "null"],
                        "enum": ["open", "confirmed_violation", "false_positive", "resolved", None],
                        "default": None,
                        "description": "按告警状态筛选（open / confirmed_violation / false_positive / resolved）。Filter by alert status.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50,
                        "description": "最大返回条数（默认 50）。Maximum number of alerts to return.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "list_policies",
            "description": (
                "列出当前所有运行时行为检测策略摘要（含内置 4 套内网场景模板，首次读取自动初始化）。"
                "List all runtime behavior audit policies with summary fields (auto-seeding built-in presets if empty)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "enabled_only": {
                        "type": "boolean",
                        "default": False,
                        "description": "是否仅返回已启用的策略（默认 false）。Only return enabled policies.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "start_policy_loop",
            "description": (
                "为指定策略创建一条通用策略调优闭环（kind=policy_tuning，进入 triage 阶段），"
                "返回 loop_id 与初始状态。"
                "Start a policy_tuning optimization loop for a target policy_id with optional alert_ids."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "policy_id": {
                        "type": "string",
                        "description": "目标策略 ID（如 intranet-reverse-proxy）。Target policy_id.",
                    },
                    "alert_ids": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "default": None,
                        "description": "可选的关联告警 ID 列表。Optional list of related alert_ids.",
                    },
                    "created_by": {
                        "type": ["string", "null"],
                        "default": "mcp",
                        "description": "可选创建人标识（默认 mcp）。Optional creator identifier.",
                    },
                },
                "required": ["policy_id"],
                "additionalProperties": False,
            },
        },
    ]


def _filter_cases(cases: list[Case], specs: list[str] | None) -> list[Case]:
    """按 CLI 相同的 key:value 语法过滤用例，非法过滤直接抛出 ValueError。"""
    if not specs:
        return cases
    out = list(cases)
    for spec in specs:
        if not isinstance(spec, str) or ":" not in spec:
            raise ValueError(f"过滤器格式应为 key:value，收到 {spec!r}")
        key, value = spec.split(":", 1)
        if key == "tag":
            out = [c for c in out if value in c.tags]
        elif key == "dimension":
            out = [c for c in out if c.dimension == value]
        elif key == "source":
            out = [c for c in out if c.source == value]
        elif key == "id":
            out = [c for c in out if fnmatch.fnmatch(c.id, value)]
        else:
            raise ValueError(f"未知过滤器键：{key!r}（仅支持 tag / dimension / source / id）")
    return out


class AgentLensMCPServer:
    """AgentLens MCP JSON-RPC 2.0 服务端实现（同时支持 stdio 与 Streamable HTTP）。"""

    def __init__(
        self,
        *,
        root: Path | None = None,
        index_db: Path | None = None,
        redirect_stdout: bool = True,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else ROOT
        self.results_dir = self.root / "results"
        self.cases_dir = self.root / "cases"
        self.labels_file = self.root / "reviews" / "labels.jsonl"
        self.alerts_file = self.root / "reviews" / "alerts.jsonl"
        self.policies_dir = self.root / "policies"
        self.loops_dir = self.root / "reviews" / "loops"
        self.policy_dataset_file = self.root / "reviews" / "policy_dataset.jsonl"
        if index_db is not None:
            self.index_db = Path(index_db).resolve()
        else:
            env_db = os.environ.get("AGENTLENS_INDEX_DB", "").strip()
            if env_db and self.root == ROOT:
                self.index_db = Path(env_db).resolve()
            else:
                self.index_db = self.root / ".local" / "index.db"

        self._redirect_stdout = bool(redirect_stdout)
        self._call_lock = threading.Lock()
        self._store: IndexStore | None = None
        self.registry = AgentRegistry(self.root)
        self._tools = _tool_definitions()
        self._tools_by_name = {t["name"]: t for t in self._tools}
        self._handlers: dict[str, Callable[..., dict[str, Any]]] = {
            "agentlens_validate_cases": self.tool_validate_cases,
            "agentlens_run_eval": self.tool_run_eval,
            "agentlens_compare_runs": self.tool_compare_runs,
            "agentlens_paired_verify": self.tool_paired_verify,
            "agentlens_import_otel": self.tool_import_otel,
            "agentlens_inject_faults": self.tool_inject_faults,
            "agentlens_query_runs": self.tool_query_runs,
            "agentlens_query_traces": self.tool_query_traces,
            "agentlens_get_trace": self.tool_get_trace,
            "agentlens_reindex": self.tool_reindex,
            "agentlens_manage_agent": self.tool_manage_agent,
            "list_alerts": self.tool_list_alerts,
            "list_policies": self.tool_list_policies,
            "start_policy_loop": self.tool_start_policy_loop,
        }

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
            self._store = None

    def _get_store(self) -> IndexStore:
        if self._store is None:
            self._store = IndexStore(
                self.results_dir,
                self.labels_file,
                db_path=self.index_db,
            )
        return self._store

    def _resolve_path(self, raw: str) -> Path:
        p = Path(raw)
        if p.is_absolute():
            return p
        candidate = self.root / p
        if candidate.exists():
            return candidate
        return candidate

    def _resolve_run_dir(self, spec: str) -> Path:
        raw = Path(spec)
        if raw.is_dir() and (raw / "traces.jsonl").is_file():
            return raw
        under_results = self.results_dir / spec
        if under_results.is_dir() and (under_results / "traces.jsonl").is_file():
            return under_results
        if raw.is_absolute() and raw.exists():
            return raw
        if under_results.exists():
            return under_results
        raise FileNotFoundError(f"找不到运行目录：{spec}（已查找 {self.results_dir}）")

    def _load_cases_map(self) -> dict[str, Case]:
        if not self.cases_dir.is_dir():
            return {}
        try:
            return load_case_index(self.cases_dir)
        except CaseError:
            return {}

    # ------------------------------------------------------------------ tools

    def tool_validate_cases(self, *, path: str) -> dict[str, Any]:
        target = self._resolve_path(path)
        cases = load_cases(target)
        seeded = sum(1 for c in cases for m in c.input.messages if m.role != "user")
        with_seed = sum(1 for c in cases if any(m.role != "user" for m in c.input.messages))
        return {
            "ok": True,
            "path": str(target),
            "count": len(cases),
            "seed_messages": seeded,
            "cases_with_seed_messages": with_seed,
            "cases": [
                {
                    "id": c.id,
                    "title": c.title,
                    "dimension": c.dimension,
                    "source": c.source,
                    "expected_tools": c.expected_tools,
                    "tags": c.tags,
                    "user_turns": sum(1 for m in c.input.messages if m.role == "user"),
                }
                for c in cases
            ],
        }

    def tool_run_eval(
        self,
        *,
        path: str | None = None,
        adapter: str = "campus_copilot",
        filters: list[str] | None = None,
        repeat: int = 1,
        name: str | None = None,
        llm_judge: bool = False,
        judge_profile: str | None = None,
        judge_cache_only: bool = False,
        record_dir: str | None = None,
        html: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(repeat, int) or isinstance(repeat, bool) or repeat < 1:
            raise ValueError(f"repeat 必须是 >= 1 的整数，收到 {repeat!r}")

        spec = self.registry.get_agent(adapter)
        if spec is not None and not spec.enabled:
            raise ValueError(f"智能体已停用：{spec.id}")
        if spec is None and adapter not in ADAPTERS:
            raise ValueError(f"未知适配器或未注册智能体：{adapter!r}（内置：{', '.join(sorted(ADAPTERS))}）")

        if path:
            target = self._resolve_path(path)
        elif spec is not None:
            target = self._resolve_path(spec.cases_dir)
        else:
            raise ValueError("未注册的适配器调用 agentlens_run_eval 时必须提供 path")

        resolved_profile = judge_profile or (spec.judge_profile if spec is not None else "campus")

        cases = load_cases(target)
        cases = _filter_cases(cases, filters)
        if not cases:
            raise ValueError("过滤器筛完为空：拒绝产出 100% 通过的假报告")

        if spec is not None:
            overrides: dict[str, Any] = {}
            if record_dir:
                overrides["recordings_dir"] = self._resolve_path(record_dir)
            if spec.adapter_type == "builtin" and spec.builtin_adapter == "library":
                overrides["record_repeat"] = repeat
            adapter_inst = self.registry.build_adapter(spec.id, **overrides)
        else:
            adapter_cls = ADAPTERS[adapter]
            adapter_kwargs: dict[str, Any] = {}
            if adapter == "library":
                adapter_kwargs = {
                    "recordings_dir": str(self._resolve_path(record_dir)) if record_dir else None,
                    "record_repeat": repeat,
                }
            elif adapter == "otel" and record_dir:
                adapter_kwargs = {"recordings_dir": self._resolve_path(record_dir)}
            adapter_inst = adapter_cls(**adapter_kwargs)

        self.results_dir.mkdir(parents=True, exist_ok=True)
        result = run_eval_engine(
            cases,
            adapter_inst,
            out_dir=self.results_dir,
            repeat=repeat,
            llm_judge=llm_judge,
            judge_profile=resolved_profile,
            judge_cache_only=bool(judge_cache_only),
            name=name,
        )

        rows = [case_row(t.dump(), c, result.run_id) for c, t in result.pairs]
        hm = heatmap(rows)
        summary = result.summary()
        metrics = summary["metrics"]
        failures = [
            {
                "case_id": c.id,
                "turn": t.turn,
                "dimension": c.dimension,
                "layer": t.layer,
                "layer_reason": t.layer_reason,
                "latency_ms": t.latency_ms,
                "failed_checks": [ck.check for ck in t.verdict.failed],
            }
            for c, t in result.pairs
            if t.verdict.rule == "fail"
        ]

        html_report: str | None = None
        if html and result.out_dir is not None:
            case_map = self._load_cases_map()
            for c in cases:
                case_map.setdefault(c.id, c)
            html_report = str(write_report(result.out_dir, case_map))

        return {
            "run_id": result.run_id,
            "name": result.name,
            "adapter": adapter,
            "out_dir": str(result.out_dir) if result.out_dir else None,
            "reliability_score": metrics["score"],
            "score_judged": metrics["score_judged"],
            "summary": summary,
            "heatmap": hm,
            "failures": failures,
            "html_report": html_report,
        }

    def tool_compare_runs(
        self,
        *,
        baseline_run: str,
        current_run: str,
        max_regressions: int = 0,
        latency_tolerance: float = 0.2,
    ) -> dict[str, Any]:
        if max_regressions < 0:
            raise ValueError(f"max_regressions 必须 >= 0，收到 {max_regressions!r}")
        if latency_tolerance < 0:
            raise ValueError(f"latency_tolerance 必须 >= 0，收到 {latency_tolerance!r}")

        base_dir = self._resolve_run_dir(baseline_run)
        cur_dir = self._resolve_run_dir(current_run)
        result = gate(
            load_run(base_dir),
            load_run(cur_dir),
            max_regressions=max_regressions,
            latency_tolerance=latency_tolerance,
        )
        return {
            "baseline_run": base_dir.name,
            "current_run": cur_dir.name,
            **result,
        }

    def tool_paired_verify(
        self,
        *,
        baseline_run: str | None,
        candidate_run: str | None,
        control_run: str | None,
        threshold: int | None = None,
    ) -> dict[str, Any]:
        if threshold is not None and (isinstance(threshold, bool) or threshold < 1):
            raise ValueError(f"threshold 必须是 >= 1 的整数或 null，收到 {threshold!r}")

        cases = self._load_cases_map()

        def _load_arm(spec: str | None) -> tuple[str | None, dict[str, Any] | None]:
            if spec is None or not str(spec).strip():
                return None, None
            run_dir = self._resolve_run_dir(spec)
            return run_dir.name, run_detail(run_dir, cases)

        base_id, base_arm = _load_arm(baseline_run)
        cand_id, cand_arm = _load_arm(candidate_run)
        ctrl_id, ctrl_arm = _load_arm(control_run)

        paired_result = adjudicate(base_arm, cand_arm, ctrl_arm)
        verification = to_defect_verification(
            paired_result,
            baseline_run=base_id,
            candidate_run=cand_id,
            control_run=ctrl_id,
            threshold=threshold,
        )
        return {
            "paired": paired_result,
            "verification": verification,
        }

    def tool_import_otel(
        self,
        *,
        path: str,
        case_id: str | None = None,
        suite: str | None = None,
        out_dir: str | None = None,
        plan_tool: str | None = None,
    ) -> dict[str, Any]:
        src = self._resolve_path(path)
        target_out = self._resolve_path(out_dir) if out_dir else (self.root / "recordings" / "otel")
        written = import_otel_file(
            src,
            out_dir=target_out,
            case_id=case_id,
            suite=suite,
            plan_tool=plan_tool,
        )
        return {
            "count": len(written),
            "out_dir": str(target_out),
            "files": [str(p) for p in written],
        }

    def tool_inject_faults(
        self,
        *,
        cases_path: str,
        tools_path: str | None = None,
        recordings_dir: str | None = None,
        out_dir: str | None = None,
    ) -> dict[str, Any]:
        suite_path = self._resolve_path(cases_path)
        cases = load_cases(suite_path)
        catalog = (
            load_tool_catalog(self._resolve_path(tools_path))
            if tools_path
            else discover_tool_catalog(suite_path)
        )

        if recordings_dir:
            rec_dir = self._resolve_path(recordings_dir)
        else:
            suite_name = suite_path.name if suite_path.is_dir() else suite_path.parent.name
            candidate = self.root / "recordings" / suite_name
            if candidate.is_dir():
                rec_dir = candidate
            elif (self.root / "recordings" / "onegzus").is_dir():
                rec_dir = self.root / "recordings" / "onegzus"
            else:
                rec_dir = DEFAULT_ONEGZUS_RECORDINGS

        target_out = self._resolve_path(out_dir) if out_dir else (self.root / "cases" / "calibration")
        mutant_rec_dir = self.root / "recordings" / "mutants"
        target_out.mkdir(parents=True, exist_ok=True)
        mutant_rec_dir.mkdir(parents=True, exist_ok=True)

        counts: dict[str, int] = {}
        skipped: list[str] = []
        written_cases: list[str] = []
        for case in cases:
            rec_file = rec_dir / f"{case.id}.json"
            if not rec_file.exists():
                skipped.append(case.id)
                continue
            raw_rec = json.loads(rec_file.read_text(encoding="utf-8"))
            for mutant in mutate(case, raw_rec, catalog=catalog):
                doc = mutant_case(case, mutant)
                case_file = target_out / f"{doc['id']}.yaml"
                case_file.write_text(
                    yaml.safe_dump(doc, allow_unicode=True, sort_keys=False),
                    encoding="utf-8",
                )
                (mutant_rec_dir / f"{doc['id']}.json").write_text(
                    json.dumps(mutant.recording, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                written_cases.append(doc["id"])
                key = f"{mutant.layer} {mutant.op}"
                counts[key] = counts.get(key, 0) + 1

        if counts:
            load_cases(target_out)

        return {
            "generated": sum(counts.values()),
            "out_dir": str(target_out),
            "mutant_recordings_dir": str(mutant_rec_dir),
            "by_operator": dict(sorted(counts.items())),
            "skipped": skipped,
            "case_ids": written_cases,
        }

    def tool_query_runs(
        self,
        *,
        adapter: str | None = None,
        official_only: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit 必须是 >= 1 的整数，收到 {limit!r}")
        store = self._get_store()
        runs = store.list_runs()
        if adapter is not None:
            runs = [r for r in runs if r.get("adapter") == adapter]
        if official_only:
            runs = [r for r in runs if r.get("name")]
        total_matched = len(runs)
        sliced = runs[:limit]
        return {
            "total_matched": total_matched,
            "returned": len(sliced),
            "runs": sliced,
        }

    def tool_query_traces(
        self,
        *,
        run_id: str | None = None,
        adapter: str | None = None,
        dimension: str | None = None,
        layer: str | None = None,
        rule: str | None = None,
        case_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit 必须是 >= 1 的整数，收到 {limit!r}")
        store = self._get_store()
        rows = store.filter_traces(
            run_id=run_id,
            adapter=adapter,
            dimension=dimension,
            layer=layer,
            rule=rule,
            case_id=case_id,
            limit=limit,
        )
        return {
            "count": len(rows),
            "traces": rows,
        }

    def tool_get_trace(
        self,
        *,
        run_id: str,
        case_id: str,
        turn: int = 0,
    ) -> dict[str, Any]:
        if isinstance(turn, bool) or not isinstance(turn, int) or turn < 0:
            raise ValueError(f"turn 必须是 >= 0 的整数，收到 {turn!r}")
        store = self._get_store()
        raw = store.get_trace_raw(run_id, case_id, turn=turn)
        if raw is None:
            raise FileNotFoundError(
                f"未找到 Trace：run_id={run_id!r}, case_id={case_id!r}, turn={turn}"
            )
        return raw

    def tool_reindex(
        self,
        *,
        rebuild: bool = False,
        check: bool = False,
    ) -> dict[str, Any]:
        store = self._get_store()
        report = store.rebuild() if rebuild else store.sync()
        parity: dict[str, Any] | None = None
        if check:
            parity = check_parity(self.results_dir, self.labels_file, index=store)
        return {
            "db_path": str(store.db_path),
            "sync": report.to_dict(),
            "parity": parity,
        }

    def tool_manage_agent(
        self,
        *,
        action: str,
        agent_id: str | None = None,
        spec: dict[str, Any] | None = None,
        api_key: str | None = None,
        init_scaffold: bool = False,
        confirm_id: str | None = None,
        delete_cases: bool = False,
        delete_recordings: bool = False,
        delete_results: bool = False,
    ) -> dict[str, Any]:
        if action == "list":
            specs, errors = self.registry.scan(include_disabled=True)
            return {
                "count": len(specs),
                "agents": [self.registry.serialize_agent(s) for s in specs],
                "errors": errors,
            }

        if action == "get":
            if not agent_id:
                raise ValueError("action='get' 必须提供 agent_id")
            found = self.registry.get_agent(agent_id)
            if found is None:
                raise FileNotFoundError(f"未找到智能体：{agent_id}")
            return self.registry.serialize_agent(found)

        if action == "add":
            if not isinstance(spec, dict):
                raise ValueError("action='add' 必须提供 spec 对象")
            payload = dict(spec)
            if agent_id and "id" not in payload:
                payload["id"] = agent_id
            created = self.registry.create_agent(
                payload,
                api_key=api_key,
                init_scaffold=bool(init_scaffold),
            )
            return {
                "created": True,
                "agent": self.registry.serialize_agent(created),
            }

        if action == "update":
            if not agent_id:
                raise ValueError("action='update' 必须提供 agent_id")
            if not isinstance(spec, dict):
                raise ValueError("action='update' 必须提供 spec 补丁对象")
            updated = self.registry.update_agent(agent_id, spec, api_key=api_key)
            return {
                "updated": True,
                "agent": self.registry.serialize_agent(updated),
            }

        if action == "enable":
            if not agent_id:
                raise ValueError("action='enable' 必须提供 agent_id")
            updated = self.registry.set_enabled(agent_id, True)
            return {
                "enabled": True,
                "agent": self.registry.serialize_agent(updated),
            }

        if action == "disable":
            if not agent_id:
                raise ValueError("action='disable' 必须提供 agent_id")
            updated = self.registry.set_enabled(agent_id, False)
            return {
                "enabled": False,
                "agent": self.registry.serialize_agent(updated),
            }

        if action == "remove":
            if not agent_id:
                raise ValueError("action='remove' 必须提供 agent_id")
            return self.registry.delete_agent(
                agent_id,
                confirm_id=confirm_id,
                delete_cases=bool(delete_cases),
                delete_recordings=bool(delete_recordings),
                delete_results=bool(delete_results),
            )

        if action == "test":
            if not agent_id:
                raise ValueError("action='test' 必须提供 agent_id")
            return self.registry.test_agent(agent_id)

        raise ValueError(
            f"未知 action：{action!r}（仅支持 list / get / add / update / enable / disable / remove / test）"
        )

    def tool_list_alerts(
        self,
        *,
        severity: str | None = None,
        policy_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"limit 必须是 >= 1 的整数，收到 {limit!r}")
        if severity is not None and severity not in ALERT_SEVERITIES:
            raise ValueError(f"非法 severity：{severity!r}，可选：{ALERT_SEVERITIES}")
        if status is not None and status not in ALERT_STATUSES:
            raise ValueError(f"非法 status：{status!r}，可选：{ALERT_STATUSES}")

        # 仅实例化不带 RawPayloadStore 的 AlertStore，绝不读取或暴露 raw_ref 原文内容
        store = AlertStore(self.alerts_file)
        items = store.list_alerts(
            severity=severity,
            policy_id=policy_id,
            status=status,
            limit=limit,
        )
        sanitized: list[dict[str, Any]] = []
        for item in items:
            sanitized.append({
                "alert_id": item.get("alert_id", ""),
                "created_at": item.get("created_at", ""),
                "agent_id": item.get("agent_id", ""),
                "source": item.get("source", ""),
                "session_id": item.get("session_id", ""),
                "actor_id": item.get("actor_id", ""),
                "trace_id": item.get("trace_id", ""),
                "span_id": item.get("span_id", ""),
                "policy_id": item.get("policy_id", ""),
                "policy_version": item.get("policy_version", 1),
                "policy_mode": item.get("policy_mode", "enforce"),
                "severity": item.get("severity", ""),
                "action_taken": item.get("action_taken", ""),
                "redacted_summary": item.get("redacted_summary", ""),
                "status": item.get("status", "open"),
                "has_raw": bool(item.get("raw_ref")),
            })
        return {
            "count": len(sanitized),
            "alerts": sanitized,
        }

    def tool_list_policies(
        self,
        *,
        enabled_only: bool = False,
    ) -> dict[str, Any]:
        store = PolicyStore(self.policies_dir, auto_seed=True)
        policies = store.list_policies(enabled_only=bool(enabled_only))
        summaries = [
            {
                "id": p.id,
                "name": p.name,
                "version": p.version,
                "enabled": p.enabled,
                "mode": p.mode,
                "severity": p.severity,
                "action": p.action.type,
                "semantic_enabled": bool(p.rules.semantic.enabled),
            }
            for p in policies
        ]
        return {
            "count": len(summaries),
            "policies": summaries,
        }

    def tool_start_policy_loop(
        self,
        *,
        policy_id: str,
        alert_ids: list[str] | None = None,
        created_by: str | None = "mcp",
    ) -> dict[str, Any]:
        clean_pid = str(policy_id or "").strip()
        if not clean_pid:
            raise ValueError("policy_id 不能为空")
        if alert_ids is not None:
            if not isinstance(alert_ids, list) or any(not isinstance(a, str) for a in alert_ids):
                raise ValueError("alert_ids 必须是字符串数组或 null")

        policy_store = PolicyStore(self.policies_dir, auto_seed=True)
        policy_engine = PolicyEngine(policy_store.list_policies())
        alerts_store = AlertStore(self.alerts_file)
        dataset_store = PolicyDatasetStore(self.policy_dataset_file)
        loop_engine = PolicyLoopEngine(
            policy_store=policy_store,
            policy_engine=policy_engine,
            alerts_store=alerts_store,
            dataset_store=dataset_store,
            loops_dir=self.loops_dir,
        )
        record = loop_engine.create_loop(
            clean_pid,
            alert_ids=alert_ids,
            created_by=(created_by or "mcp").strip() or "mcp",
        )
        return {
            "loop_id": record["id"],
            "kind": record["kind"],
            "policy_id": record["policy_id"],
            "policy_name": record["policy_name"],
            "base_version": record["base_version"],
            "stage": record["stage"],
            "status": record["status"],
            "triage": record["triage"],
            "created_at": record["created_at"],
        }

    # ------------------------------------------------------------ JSON-RPC 2.0

    def _validate_tool_args(self, name: str, arguments: Any) -> dict[str, Any]:
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ValueError(f"tools/call 的 arguments 必须是 JSON 对象，收到 {type(arguments).__name__}")
        schema = self._tools_by_name[name]["inputSchema"]
        allowed = set(schema.get("properties", {}).keys())
        unknown = sorted(set(arguments.keys()) - allowed)
        if unknown:
            raise ValueError(f"工具 {name} 收到未知参数：{', '.join(unknown)}")
        required = schema.get("required", [])
        missing = [k for k in required if k not in arguments]
        if missing:
            raise ValueError(f"工具 {name} 缺少必填参数：{', '.join(missing)}")
        return arguments

    def _call_tool(self, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            return self._tool_error("tools/call 的 params 必须是对象", code="invalid_params")
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return self._tool_error("tools/call 缺少有效的工具名 name", code="invalid_params")
        handler = self._handlers.get(name)
        if handler is None:
            return self._tool_error(f"未知工具：{name}", code="unknown_tool")

        try:
            args = self._validate_tool_args(name, params.get("arguments"))
            # stdio 模式下将 sys.stdout 重定向到 stderr，彻底杜绝任何内部 print 污染 JSON-RPC 通道
            cm = contextlib.redirect_stdout(sys.stderr) if self._redirect_stdout else contextlib.nullcontext()
            with cm:
                payload = handler(**args)
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, ensure_ascii=False),
                    }
                ],
                "isError": False,
            }
        except Exception as exc:
            sys.stderr.write(f"[agentlens-mcp] tool {name} failed: {type(exc).__name__}: {exc}\n")
            if not isinstance(exc, (ValueError, TypeError, FileNotFoundError, CaseError, RegistryError, LoopError)):
                traceback.print_exc(file=sys.stderr)
            return self._tool_error(str(exc), code=type(exc).__name__)

    @staticmethod
    def _tool_error(message: str, *, code: str = "error") -> dict[str, Any]:
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"error": message, "code": code}, ensure_ascii=False),
                }
            ],
            "isError": True,
        }

    def handle_request(self, message: Any) -> dict[str, Any] | None:
        """处理单条已解析的 JSON-RPC 2.0 消息；通知类消息返回 None。"""
        if not isinstance(message, dict):
            return self._rpc_error(None, JSONRPC_INVALID_REQUEST, "JSON-RPC 请求必须是对象")

        req_id = message.get("id")
        is_notification = "id" not in message

        if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            if is_notification:
                return None
            return self._rpc_error(req_id, JSONRPC_INVALID_REQUEST, "无效的 JSON-RPC 2.0 请求")

        method = message["method"]
        params = message.get("params")

        # 通知类消息不返回响应
        if method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_version = None
            if isinstance(params, dict):
                client_version = params.get("protocolVersion")
            negotiated = (
                client_version
                if client_version in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            result = {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": "agentlens",
                    "version": __version__,
                },
                "instructions": (
                    "AgentLens MCP Server：提供智能体用例校验、离线回放评测、基线门禁对比、"
                    "三臂配对验证、OTLP 导入、故障注入、SQLite 毫秒级 Trace 查询、"
                    "被测智能体注册表管理（agentlens_manage_agent），"
                    "以及运行时安全告警脱敏查询（list_alerts）、策略查看（list_policies）与策略调优闭环启动（start_policy_loop）能力。"
                ),
            }
            return None if is_notification else self._rpc_result(req_id, result)

        if method == "ping":
            return None if is_notification else self._rpc_result(req_id, {})

        if method == "tools/list":
            return None if is_notification else self._rpc_result(req_id, {"tools": self._tools})

        if method == "tools/call":
            result = self._call_tool(params)
            return None if is_notification else self._rpc_result(req_id, result)

        if is_notification:
            return None
        return self._rpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"不支持的方法：{method}")

    @staticmethod
    def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    def serve_stdio(
        self,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> int:
        """在 stdio 上运行 JSON-RPC 2.0 阻塞循环，直到 stdin EOF。"""
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout

        def _write(payload: dict[str, Any]) -> None:
            out_stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
            out_stream.flush()

        try:
            for raw_line in in_stream:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    _write(self._rpc_error(None, JSONRPC_PARSE_ERROR, f"JSON 解析失败：{exc}"))
                    continue

                try:
                    resp = self.handle_request(msg)
                except Exception as exc:
                    sys.stderr.write(f"[agentlens-mcp] unhandled error: {exc}\n")
                    traceback.print_exc(file=sys.stderr)
                    req_id = msg.get("id") if isinstance(msg, dict) else None
                    resp = self._rpc_error(req_id, JSONRPC_INTERNAL_ERROR, str(exc))

                if resp is not None:
                    _write(resp)
            return 0
        except KeyboardInterrupt:
            return 0
        finally:
            self.close()

    def handle_http_payload(self, payload: Any) -> tuple[int, Any | None]:
        """处理 MCP Streamable HTTP（POST /mcp）单条或批量 JSON-RPC 2.0 负载。

        返回 (http_status, body_or_none)：
        - 仅含通知类消息时返回 (202, None)
        - 单条请求返回 (200, response_obj)
        - 批量请求返回 (200, [response_obj, ...])
        """
        with self._call_lock:
            if isinstance(payload, list):
                if not payload:
                    return 400, self._rpc_error(None, JSONRPC_INVALID_REQUEST, "JSON-RPC 批量请求不能为空数组")
                responses: list[dict[str, Any]] = []
                for item in payload:
                    resp = self.handle_request(item)
                    if resp is not None:
                        responses.append(resp)
                if not responses:
                    return 202, None
                return 200, responses

            resp = self.handle_request(payload)
            if resp is None:
                return 202, None
            return 200, resp

    def serve_http(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: str | None = None,
    ) -> int:
        """启动独立的轻量 MCP Streamable HTTP 服务（POST/DELETE /mcp）。"""
        self._redirect_stdout = False
        mcp_server = self
        expected_token = (token or os.environ.get("AGENTLENS_MCP_TOKEN", "")).strip() or None
        sessions: set[str] = set()
        sessions_lock = threading.Lock()

        class _StandaloneMCPHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _write_json(
                self,
                status: int,
                body: Any | None,
                extra_headers: list[tuple[str, str]] | None = None,
            ) -> None:
                raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                if body is not None:
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for k, v in extra_headers:
                        self.send_header(k, v)
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def _check_access(self) -> bool:
                if not is_allowed_mcp_origin(self.headers.get("Origin")):
                    self._write_json(403, {"error": "不允许的 Origin 来源"})
                    return False
                if expected_token:
                    auth = (self.headers.get("Authorization") or "").strip()
                    prefix = "Bearer "
                    provided = auth[len(prefix):].strip() if auth.startswith(prefix) else ""
                    if not provided or not hmac.compare_digest(provided, expected_token):
                        self._write_json(401, {"error": "缺少或无效的 Bearer Token"})
                        return False
                return True

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path == "/health":
                    self._write_json(200, {"ok": True, "server": "agentlens-mcp", "version": __version__})
                    return
                if path == "/mcp":
                    self._write_json(405, {"error": "本端点仅支持 POST JSON-RPC 2.0（Streamable HTTP）"})
                    return
                self._write_json(404, {"error": "Not Found"})

            def do_DELETE(self) -> None:
                path = urlparse(self.path).path
                if path != "/mcp":
                    self._write_json(404, {"error": "Not Found"})
                    return
                if not self._check_access():
                    return
                sid = (self.headers.get("Mcp-Session-Id") or "").strip()
                if sid:
                    with sessions_lock:
                        sessions.discard(sid)
                self._write_json(200, {"ok": True})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                if path != "/mcp":
                    self._write_json(404, {"error": "Not Found"})
                    return
                if not self._check_access():
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._write_json(400, mcp_server._rpc_error(None, JSONRPC_PARSE_ERROR, "无效的 Content-Length"))
                    return
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._write_json(400, mcp_server._rpc_error(None, JSONRPC_PARSE_ERROR, f"JSON 解析失败：{exc}"))
                    return
                status, body = mcp_server.handle_http_payload(payload)
                headers: list[tuple[str, str]] = []
                sid = (self.headers.get("Mcp-Session-Id") or "").strip()
                if isinstance(payload, dict) and payload.get("method") == "initialize":
                    sid = uuid.uuid4().hex
                    with sessions_lock:
                        sessions.add(sid)
                if sid:
                    headers.append(("Mcp-Session-Id", sid))
                self._write_json(status, body, extra_headers=headers)

        httpd = ThreadingHTTPServer((host, port), _StandaloneMCPHandler)
        httpd.daemon_threads = True
        actual_port = int(httpd.server_address[1])
        sys.stderr.write(f"AgentLens MCP Streamable HTTP → http://{host}:{actual_port}/mcp\n")
        sys.stderr.flush()
        try:
            httpd.serve_forever()
            return 0
        except KeyboardInterrupt:
            return 0
        finally:
            httpd.server_close()
            self.close()


def is_allowed_mcp_origin(origin: str | None, *, allowed_origins: str | None = None) -> bool:
    """检查 MCP Streamable HTTP 请求的 Origin 头，防止 DNS Rebinding 攻击。

    - 本地 CLI / Agent 客户端通常不带 Origin 头（允许）；
    - 默认放行本机回环与 Tauri；
    - 云端部署可通过 `AGENTLENS_MCP_ALLOWED_ORIGINS`（逗号分隔的完整 Origin 或主机名，或 `*`）追加白名单。
    """
    if not origin or not origin.strip():
        return True
    cleaned = origin.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme in ("tauri", "app"):
        return True
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1", "tauri.localhost"):
        return True

    raw_allow = allowed_origins if allowed_origins is not None else os.environ.get("AGENTLENS_MCP_ALLOWED_ORIGINS", "")
    for item in raw_allow.split(","):
        token = item.strip().rstrip("/")
        if not token:
            continue
        if token == "*":
            return True
        if "://" in token:
            if cleaned.lower() == token.lower():
                return True
        elif host and host == token.lower():
            return True
    return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentlens-mcp",
        description="AgentLens MCP Server（stdio JSON-RPC 2.0）",
    )
    parser.add_argument(
        "--root",
        default=str(ROOT),
        help="AgentLens 工作区根目录（默认仓库根目录）",
    )
    parser.add_argument(
        "--index-db",
        default=None,
        help="SQLite 索引文件路径覆盖（默认 <root>/.local/index.db）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    server = AgentLensMCPServer(
        root=Path(args.root),
        index_db=Path(args.index_db) if args.index_db else None,
    )
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
