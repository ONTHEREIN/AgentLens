"""AgentLens 审计台：记录并可视化智能体的思考—行动链路，辅助缺陷定位与人工复核。

只做一层薄 HTTP 封装：执行/判定/归因复用 agentlens 管线，数据统计在 agentlens.audit，
页面上的数字全部从 results/ 与 reviews/ 现算。

    .venv/bin/python web_demo/server.py
    → http://127.0.0.1:8765

绑本机回环地址。页面发起的运行一律走回放（不调用被测模型）；LLM 裁判优先命中
judgements/ 缓存，未命中且配置了 .env.judge 时才联网。线上对话日志位置见 ONEGZUS_TRACE_DIR。
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
import hashlib
import hmac
import ipaddress
import json
import logging
import mimetypes
import os
import queue
import re
import secrets
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import Request, urlopen

_CODE_ROOT = Path(__file__).resolve().parent.parent
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))

from agentlens import audit  # noqa: E402
from agentlens.adapters.base import ALL_CAPABILITIES, BaseAdapter  # noqa: E402
from agentlens.adapters.campus_copilot import CampusCopilotAdapter  # noqa: E402
from agentlens.adapters.dsh import DshAdapter  # noqa: E402
from agentlens.adapters.library import LibraryAdapter  # noqa: E402
from agentlens.adapters.onegzus import OneGzusAdapter  # noqa: E402
from agentlens.assistant import (  # noqa: E402
    AssistantStore,
    AssistantStoreError,
    ToolActionError,
    execute_action,
    load_assistant_config,
    run_assistant_turn,
)
from agentlens.auth import AuthError, AuthStore, SESSION_TTL_SECONDS, role_satisfies  # noqa: E402
from agentlens.cases import Case, CaseError, load_cases  # noqa: E402
from agentlens.cloud import (  # noqa: E402
    LoginRateLimiter,
    SSRFError,
    allow_private_urls,
    bootstrap_admin_from_env,
    resolve_deploy_mode,
    validate_outbound_url,
)
from agentlens.index import IndexStore  # noqa: E402
from agentlens.judge.base import normalize_protocol  # noqa: E402
from agentlens.judge.llm import JudgeConfig  # noqa: E402
from agentlens.loop import (  # noqa: E402
    LoopError,
    PolicyDatasetStore,
    PolicyLoopEngine,
    list_loops as list_loop_records,
    load_loop as load_loop_record,
    sync_intent_examples_from_dataset,
)
from agentlens.mcp_server import (  # noqa: E402
    AgentLensMCPServer,
    JSONRPC_PARSE_ERROR,
    is_allowed_mcp_origin,
)
from agentlens import evalguard, mcp_setup  # noqa: E402
from agentlens.ingest import sessions as session_ingest  # noqa: E402
from agentlens.paths import (  # noqa: E402
    BUNDLE_DIR,
    DATA_DIR,
    ensure_workspace_initialized,
    resolve_data_or_bundle,
    safe_chmod,
)
from agentlens import probe_eval  # noqa: E402
from agentlens.probe_service import ProbeStore  # noqa: E402
from agentlens.policy import (  # noqa: E402
    ACTION_SEVERITY_ORDER,
    SEVERITY_ORDER,
    GuardCheckRequest,
    PolicyEngine,
    PolicyStore,
)
from agentlens.policy.alerts import ALERT_STATUSES, AlertStore  # noqa: E402
from agentlens.policy.arbitrator import Arbitrator  # noqa: E402
from agentlens.policy.auto_loop import (  # noqa: E402
    TRIGGER_STATUSES as AUTO_LOOP_TRIGGER_STATUSES,
    AlertAutoLoopService,
)
from agentlens.policy.enforcement import EnforcementStore  # noqa: E402
from agentlens.policy.notifier import (  # noqa: E402
    BUILTIN_LOCAL_CHANNEL_IDS,
    SystemNotifier,
    WebhookNotifier,
    WebhookStore,
)
from agentlens.policy.proxy import ProxyGateway  # noqa: E402
from agentlens.policy.redaction import RawPayloadStore, redact_payload  # noqa: E402
from agentlens.policy.semantic import (  # noqa: E402
    GrayIntentEscalator,
    SemanticAuditWorker,
    SemanticEvaluator,
)
from agentlens.policy.session_review import SessionReviewEngine, SessionReviewWorker  # noqa: E402
from agentlens.policy.synthesizer import RuleSynthesizer  # noqa: E402
from agentlens.probe.dashboard import VALID_RANGES as PROBE_DASHBOARD_RANGES, build_fleet_dashboard  # noqa: E402
from agentlens.redteam import (  # noqa: E402
    DEFAULT_SCENARIOS_DIR,
    RedTeamAttacker,
    RedTeamRunner,
    RedTeamScenario,
    RedTeamStore,
    RedTeamSuite,
    SuiteGenerator,
    build_judge_llm_fn,
    build_live_session_factory,
    build_redteam_llm_judge_fn,
    load_scenarios,
)
from pydantic import ValidationError  # noqa: E402
import yaml  # noqa: E402
from agentlens import registry as _registry_mod  # noqa: E402
from agentlens.registry import AgentRegistry, AgentSpec, RegistryError  # noqa: E402
from agentlens.report import build_report  # noqa: E402
from agentlens.runner import run  # noqa: E402
from agentlens.schema import LAYER_NAMES, SPAN_KINDS  # noqa: E402
from agentlens.suite_ops import (  # noqa: E402
    CaseOpError,
    create_case_in_suite,
    delete_case_in_suite,
    import_cases_into_suite,
    list_suite_cases,
    parse_case_payload,
    transfer_cases,
    update_case_in_suite,
)

logger = logging.getLogger("agentlens.web_demo")

ROOT = DATA_DIR
WEB_DIR = BUNDLE_DIR / "web_demo" / "static"
RESULTS_DIR = ROOT / "results"
LABELS_FILE = ROOT / "reviews" / "labels.jsonl"
QUEUES_FILE = ROOT / "reviews" / "queues.json"
LOOPS_DIR = ROOT / "reviews" / "loops"
DEFECTS_FILE = resolve_data_or_bundle("docs", "缺陷清单.md")
AUTH_DB = ROOT / ".local" / "auth.db"
INDEX_DB: Path | None = None
SESSION_COOKIE = "al_session"
JUDGE_ENV_FILE = ROOT / ".env.judge"
ASSISTANT_ENV_FILE = ROOT / ".env.assistant"
ASSISTANT_DB = ROOT / ".local" / "assistant.db"
SETTINGS_LOCK = threading.Lock()
# 软帮手线上对话日志（聊天页每轮一行），审计台按天读成 chat-<日期> 运行
CHAT_DIR = Path(os.environ.get(
    "ONEGZUS_TRACE_DIR", ROOT.parent / "GZUS-PRO-agent" / "services" / "api" / "data" / "traces",
))
RUN_ID = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
DEFECT_ID = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{0,63}$")
VERDICT_ALIASES = {
    "fixed": "fixed",
    "fluctuation": "fluctuation",
    "fluctuated": "fluctuation",
    "regression": "regression",
    "regressed": "regression",
    "inconclusive": "inconclusive",
    "insufficient": "inconclusive",
}

# ---- 局域网接入（桌面端三态开关：off / probe / full） ----
LAN_ACCESS_MODES = ("off", "probe", "full")
ENV_LAN_ACCESS_MODE = "AGENTLENS_LAN_ACCESS_MODE"
ENV_BIND_HOST = "AGENTLENS_BIND_HOST"

# probe 模式对非回环来源仅放行探针接入所需端点（v0.3.0 控制面 + v0.2.0 桌面 App 的 enroll/logout 兼容端点）；回环来源永远不受限制
PROBE_LAN_ALLOWED_ENDPOINTS: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/health"),
    ("GET", "/api/policies/snapshot"),
    ("POST", "/api/guard/check"),
    ("POST", "/api/ingest/trace"),
    ("POST", "/api/probe/enroll"),
    ("POST", "/api/probe/heartbeat"),
    ("POST", "/api/probe/jobs/lease"),
    ("POST", "/api/probe/logout"),
})
PROBE_LAN_ALLOWED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"^/api/probe/jobs/[^/]+/heartbeat$")),
    ("POST", re.compile(r"^/api/probe/jobs/[^/]+/result$")),
)


def normalize_lan_access_mode(raw: object) -> str:
    value = str(raw or "").strip().lower()
    return value if value in LAN_ACCESS_MODES else "off"


def resolve_lan_access_mode(cli_value: str | None = None) -> str:
    """CLI 参数优先，其次环境变量 AGENTLENS_LAN_ACCESS_MODE，非法值按 off 处理。"""
    if cli_value is not None:
        return normalize_lan_access_mode(cli_value)
    return normalize_lan_access_mode(os.environ.get(ENV_LAN_ACCESS_MODE, ""))


def is_loopback_peer(peer_ip: str) -> bool:
    """socket 对端是否为回环地址（127.0.0.0/8、::1、::ffff:127.x）。"""
    raw = str(peer_ip or "").strip().split("%", 1)[0]
    if not raw:
        return False
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None) is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_loopback)


def lan_access_denial(mode: str, method: str, path: str, peer_ip: str) -> str | None:
    """返回拒绝原因；None 表示放行。

    仅约束非回环来源：off 不拦截（兼容手工 --host 0.0.0.0 的既有行为），
    probe 仅放行探针接入端点，full 放行审计台全部接口但内部关停接口仅限回环。
    """
    m = normalize_lan_access_mode(mode)
    if m == "off" or is_loopback_peer(peer_ip):
        return None
    if m == "full":
        if path == "/api/internal/shutdown":
            return "该内部接口仅允许本机回环访问"
        return None
    upper_method = str(method or "").upper()
    if (upper_method, path) in PROBE_LAN_ALLOWED_ENDPOINTS:
        return None
    for allowed_method, pattern in PROBE_LAN_ALLOWED_PATTERNS:
        if upper_method == allowed_method and pattern.fullmatch(path):
            return None
    return "当前仅开放局域网探针接入，完整审计台请在本机访问"

# 用例集：目录 + 被测对象。onegzus 在页面上只回放，绝不重新录制（录制会调用真实模型）
SUITES: dict[str, dict] = {
    "onegzus": {
        "short": "软帮手（演示）· 真实录制",
        "target": "onegzus",
        "label": "软帮手智能体（演示 · 真实录制）",
        "dir": ROOT / "cases" / "onegzus",
        "adapter": lambda: OneGzusAdapter(record=False),
    },
    "generated": {
        "short": "软帮手（演示）· LLM 改写",
        "target": "onegzus",
        "label": "软帮手（演示）· LLM 保义改写（只回放）",
        "dir": ROOT / "cases" / "generated",
        "adapter": lambda: OneGzusAdapter(record=False),
    },
    # 注入集：失败是造出来的，页面上看检出率而不是可靠性分
    "faults": {
        "short": "软帮手（演示）· 故障注入",
        "target": "onegzus",
        "label": "软帮手（演示）· 数据面故障注入",
        "dir": ROOT / "cases" / "faults",
        "adapter": lambda: OneGzusAdapter(record=False),
        "injected": True,
    },
    "calibration": {
        "short": "归因校准集",
        "target": "onegzus",
        "label": "归因校准 · 录制变异（只回放）",
        "dir": ROOT / "cases" / "calibration",
        "adapter": lambda: OneGzusAdapter(record=False),
        "injected": True,
    },
    "library": {
        "short": "馆藏助手",
        "target": "library",
        "label": "馆藏助手 · 接入示例（只回放）",
        "dir": ROOT / "cases" / "library",
        "adapter": lambda: LibraryAdapter(record=False),
    },
    "multiturn": {
        "short": "馆藏 · 多轮与记忆",
        "target": "library",
        "label": "馆藏助手 · 多轮与记忆套件（只回放）",
        "dir": ROOT / "cases" / "multiturn",
        "adapter": lambda: LibraryAdapter(record=False),
    },
    "dsh": {
        "short": "DeepSeek Harness",
        "target": "dsh",
        "label": "DeepSeek Harness · 会话日志接入（只回放）",
        "dir": ROOT / "cases" / "dsh",
        "adapter": lambda: DshAdapter(record=False),
    },
    "seed": {
        "short": "CampusCopilot 种子",
        "target": "campus_copilot",
        "label": "CampusCopilot 桩对象（种子用例）",
        "dir": ROOT / "cases",
        "adapter": CampusCopilotAdapter,
    },
}

# 被测对象：概览按它分组，一个被测对象下可以有多个用例集
TARGETS = {
    "onegzus": "软帮手（演示）",
    "library": "馆藏助手",
    "dsh": "DeepSeek Harness",
    "campus_copilot": "CampusCopilot",
}

# 附属/注入用例集映射：当对应 target 在注册表中启用且目录存在时自动挂载
_AUX_SUITES: dict[str, dict] = {
    "generated": {
        "short": "软帮手（演示）· LLM 改写",
        "target": "onegzus",
        "label": "软帮手（演示）· LLM 保义改写（只回放）",
        "rel_dir": "cases/generated",
        "injected": False,
    },
    "faults": {
        "short": "软帮手（演示）· 故障注入",
        "target": "onegzus",
        "label": "软帮手（演示）· 数据面故障注入",
        "rel_dir": "cases/faults",
        "injected": True,
    },
    "calibration": {
        "short": "归因校准集",
        "target": "onegzus",
        "label": "归因校准 · 录制变异（只回放）",
        "rel_dir": "cases/calibration",
        "injected": True,
    },
    "multiturn": {
        "short": "馆藏 · 多轮与记忆",
        "target": "library",
        "label": "馆藏助手 · 多轮与记忆套件（只回放）",
        "rel_dir": "cases/multiturn",
        "injected": False,
    },
}

_BUILTIN_ORDER = ("onegzus", "library", "dsh", "campus_copilot")

SYSTEM_QUEUE_NAMES = {
    "conflict": "规则与 LLM 不一致",
    "llm_only": "只有 LLM 判出问题",
    "uncertain": "归因器定不了层",
    "failure": "失败样本复查",
    "unjudged": "LLM 裁判未判定",
}

RUN_LOCK = threading.Lock()
LOOPS_LOCK = threading.Lock()
MAX_FINISHED_JOBS = 20
ACTIVE_JOB_STATUSES = ("queued", "running")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_bool(value: object) -> bool:
    """把请求里的布尔 / 数字 / 字符串统一成 bool（`bool("false")` 会被误判为 True）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("1", "true", "yes", "on")


# 终端看板要全量重读线上对话，输入未变时在这段时间内直接复用上一次的结果
FLEET_DASHBOARD_TTL_S = 5.0


def _fleet_inputs_fingerprint(live_chats_dir: Path, alerts_path: Path, probe_tokens: list[dict]) -> tuple:
    """看板输入的指纹：线上对话与告警文件的 (名称, 大小, 修改时间)，加上设备凭证的当前状态。"""
    files: list[tuple[str, int, int]] = []
    for path in (live_chats_dir.glob("*.jsonl") if live_chats_dir.is_dir() else ()):
        try:
            stat = path.stat()
        except OSError:
            continue
        files.append((path.name, stat.st_size, stat.st_mtime_ns))
    try:
        alerts_stat = alerts_path.stat()
        files.append((alerts_path.name, alerts_stat.st_size, alerts_stat.st_mtime_ns))
    except OSError:
        pass
    token_state = tuple(
        (
            str(tok.get("token_id") or ""),
            str(tok.get("status") or ""),
            str(tok.get("last_seen_at") or ""),
            bool(tok.get("hook_installed")),
            bool(tok.get("watch_running")),
        )
        for tok in probe_tokens
    )
    return (tuple(sorted(files)), token_state)


def defect_catalog() -> list[dict]:
    """缺陷清单总表（docs/缺陷清单.md）里的编号与一句话，复核时关联缺陷用；清单是唯一来源。"""
    if not DEFECTS_FILE.is_file():
        return []
    rows = re.findall(r"^\| (D-\d{3}) \| (L\d) \| (\S+) \| ([^|]+?) \|", DEFECTS_FILE.read_text(encoding="utf-8"), re.M)
    return [{"id": d, "layer": layer, "severity": sev, "title": title} for d, layer, sev, title in rows]


def _normalize_verdict(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    if not key:
        return None
    return VERDICT_ALIASES.get(key, value.strip())


def _normalize_defect(raw: dict, fallback_id: str, catalog_entry: dict | None = None) -> dict:
    """将单条闭环记录与 catalog 元信息合并，并归一化裁决枚举；未发生的阶段保持缺席/None。"""
    rec = dict(raw)
    defect_id = str(raw.get("id") or fallback_id)
    cat = catalog_entry or {}

    attribution = rec.get("attribution") if isinstance(rec.get("attribution"), dict) else None
    verification = dict(rec["verification"]) if isinstance(rec.get("verification"), dict) else None

    if verification is not None and "verdict" in verification:
        verification["verdict"] = _normalize_verdict(verification.get("verdict"))
        rec["verification"] = verification

    verdict = _normalize_verdict(raw.get("verdict"))
    if verdict is None and verification is not None:
        verdict = _normalize_verdict(verification.get("verdict"))
    if verification is not None and verification.get("verdict") is None and verdict is not None:
        verification["verdict"] = verdict
        rec["verification"] = verification

    rec["id"] = defect_id
    rec["title"] = raw.get("title") or cat.get("title")
    rec["object"] = raw.get("object") or ("软帮手" if cat else None)
    rec["layer"] = raw.get("layer") or (attribution.get("layer") if attribution else None) or cat.get("layer")
    rec["severity"] = raw.get("severity") or cat.get("severity")
    rec["round"] = raw.get("round")
    rec["verdict"] = verdict
    rec["discovered_at"] = raw.get("discovered_at")
    rec["updated_at"] = raw.get("updated_at")
    return rec


def list_defects(loops_dir: Path | None = None) -> list[dict]:
    """合并 reviews/loops/*.json 与 defect_catalog()，返回前端 /api/defects 所需列表。"""
    base_dir = LOOPS_DIR if loops_dir is None else loops_dir
    catalog_list = defect_catalog()
    catalog_map = {d["id"]: d for d in catalog_list}

    loop_records: dict[str, dict] = {}
    if base_dir.is_dir():
        for path in sorted(base_dir.glob("*.json")):
            if not path.is_file():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            if raw.get("kind") == "policy_tuning":
                continue
            defect_id = str(raw.get("id") or path.stem)
            rec = _normalize_defect(raw, defect_id, catalog_map.get(defect_id))
            rec["source"] = "loop"
            loop_records[defect_id] = rec

    result: list[dict] = []
    seen: set[str] = set()
    for d in catalog_list:
        did = d["id"]
        seen.add(did)
        if did in loop_records:
            result.append(loop_records[did])
        else:
            result.append({
                "id": did,
                "title": d["title"],
                "object": "软帮手",
                "layer": d["layer"],
                "severity": d["severity"],
                "round": None,
                "verdict": None,
                "discovered_at": None,
                "updated_at": None,
                "source": "baseline",
            })

    for did in sorted(k for k in loop_records if k not in seen):
        result.append(loop_records[did])
    return result


def approve_defect(defect_id: str, payload: dict, loops_dir: Path | None = None) -> dict:
    """校验并落盘缺陷审批记录，返回更新后的归一化缺陷对象。"""
    if not DEFECT_ID.fullmatch(defect_id):
        raise ValueError("缺陷 ID 非法")
    by = str(payload.get("by") or "").strip()
    decision = str(payload.get("decision") or "").strip()
    note = str(payload.get("note") or "").strip()
    if not by or not decision:
        raise ValueError("审批人（by）与结论（decision）不能为空")

    base_dir = (LOOPS_DIR if loops_dir is None else loops_dir).resolve()
    target = (base_dir / f"{defect_id}.json").resolve()
    if target.parent != base_dir:
        raise ValueError("缺陷 ID 非法")

    catalog_map = {d["id"]: d for d in defect_catalog()}
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    with LOOPS_LOCK:
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"闭环文件损坏：{exc}") from exc
            if not isinstance(raw, dict):
                raise ValueError("闭环文件格式必须是 JSON 对象")
        elif defect_id in catalog_map:
            cat = catalog_map[defect_id]
            raw = {
                "id": defect_id,
                "title": cat["title"],
                "object": "软帮手",
                "layer": cat["layer"],
                "severity": cat["severity"],
            }
        else:
            raise FileNotFoundError(f"缺陷不存在：{defect_id}")

        raw["id"] = defect_id
        approval: dict[str, object] = {
            "by": by,
            "at": now_iso,
            "decision": decision,
            "note": note,
        }
        by_username = str(payload.get("by_username") or "").strip()
        if by_username:
            approval["by_username"] = by_username
        raw["approval"] = approval
        raw["updated_at"] = now_iso

        base_dir.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)

    return _normalize_defect(raw, defect_id, catalog_map.get(defect_id))


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "••••"
    return f"{key[:3]}••••{key[-4:]}"


def _read_env_config(path: Path, prefix: str) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.startswith(prefix):
                values[key] = value.strip().strip('"').strip("'")
    for suffix in ("API_KEY", "MODEL", "BASE_URL", "PROTOCOL"):
        full = f"{prefix}{suffix}"
        if full in os.environ and os.environ[full]:
            values[full] = os.environ[full]
    return values


def _write_env_config(path: Path, prefix: str, updates: dict) -> None:
    if not isinstance(updates, dict):
        raise ValueError("API 配置必须是对象")
    existing: dict[str, str] = {}
    other_lines: list[str] = []
    managed = {f"{prefix}API_KEY", f"{prefix}MODEL", f"{prefix}BASE_URL", f"{prefix}PROTOCOL"}
    if path.is_file():
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = raw_line.strip().partition("=")
            if sep and key in managed:
                existing[key] = value.strip().strip('"').strip("'")
            elif raw_line.strip():
                other_lines.append(raw_line)

    if updates.get("clear_key"):
        existing.pop(f"{prefix}API_KEY", None)
    elif isinstance(updates.get("api_key"), str) and updates["api_key"].strip():
        existing[f"{prefix}API_KEY"] = updates["api_key"].strip()

    for field, suffix in (("model", "MODEL"), ("base_url", "BASE_URL"), ("protocol", "PROTOCOL")):
        if field in updates:
            val = str(updates.get(field) or "").strip()
            if field == "base_url" and val and not re.match(r"^https?://", val):
                raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
            if field == "protocol":
                val = normalize_protocol(val)
            if val:
                existing[f"{prefix}{suffix}"] = val
            else:
                existing.pop(f"{prefix}{suffix}", None)

    lines = list(other_lines)
    for suffix in ("API_KEY", "MODEL", "BASE_URL", "PROTOCOL"):
        full = f"{prefix}{suffix}"
        if existing.get(full):
            lines.append(f"{full}={existing[full]}")

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
    safe_chmod(tmp, 0o600)
    tmp.replace(path)

    for suffix in ("API_KEY", "MODEL", "BASE_URL", "PROTOCOL"):
        full = f"{prefix}{suffix}"
        if existing.get(full):
            os.environ[full] = existing[full]
        else:
            os.environ.pop(full, None)


def settings_payload(
    runtime_mode: str,
    judge_env: Path = JUDGE_ENV_FILE,
    assistant_env: Path = ASSISTANT_ENV_FILE,
) -> dict:
    def _one(path: Path, prefix: str) -> dict:
        cfg = _read_env_config(path, prefix)
        key = cfg.get(f"{prefix}API_KEY", "")
        model = cfg.get(f"{prefix}MODEL", "")
        base_url = cfg.get(f"{prefix}BASE_URL", "")
        raw_proto = cfg.get(f"{prefix}PROTOCOL", "")
        try:
            protocol = normalize_protocol(raw_proto)
        except ValueError:
            protocol = "completion"
        return {
            "configured": bool(key and model),
            "has_key": bool(key),
            "key_hint": _mask_key(key),
            "model": model,
            "base_url": base_url,
            "protocol": protocol,
        }

    return {
        "mode": runtime_mode,
        "judge": _one(judge_env, "AGENTLENS_JUDGE_"),
        "assistant": _one(assistant_env, "AGENTLENS_ASSISTANT_"),
    }


def _resolve_api_conn_params(
    target: str, overrides: dict | None,
    judge_env: Path,
    assistant_env: Path = ASSISTANT_ENV_FILE,
) -> tuple[str, str, str]:
    if target == "judge":
        path, prefix = judge_env, "AGENTLENS_JUDGE_"
    elif target == "assistant":
        path, prefix = assistant_env, "AGENTLENS_ASSISTANT_"
    else:
        raise ValueError("target 必须是 judge 或 assistant")
    saved = _read_env_config(path, prefix)
    ov = overrides if isinstance(overrides, dict) else {}
    api_key = str(ov.get("api_key") or "").strip() or saved.get(f"{prefix}API_KEY", "")
    raw_proto = str(ov.get("protocol") or "").strip() or saved.get(f"{prefix}PROTOCOL", "")
    protocol = normalize_protocol(raw_proto)
    default_base = "https://api.anthropic.com/v1" if protocol == "anthropic" else "https://api.openai.com/v1"
    base_url = (str(ov.get("base_url") or "").strip() or saved.get(f"{prefix}BASE_URL", "") or default_base).rstrip("/")
    return api_key, base_url, protocol


def _provider_models_request(base_url: str, api_key: str, protocol: str) -> Request:
    if protocol == "anthropic":
        url = f"{base_url}/models" if base_url.endswith("/v1") else f"{base_url}/v1/models"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
        }
    else:
        url = f"{base_url}/models"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
    return Request(url, headers=headers, method="GET")


def test_api_connection(
    target: str, overrides: dict | None = None,
    judge_env: Path = JUDGE_ENV_FILE,
    assistant_env: Path = ASSISTANT_ENV_FILE,
    deploy_mode: str | None = None,
) -> dict:
    api_key, base_url, protocol = _resolve_api_conn_params(target, overrides, judge_env, assistant_env)
    if not api_key:
        return {"ok": False, "message": "未填写 API Key"}
    if not re.match(r"^https?://", base_url):
        return {"ok": False, "message": "Base URL 必须以 http:// 或 https:// 开头"}
    try:
        validate_outbound_url(base_url, allow_private=allow_private_urls(deploy_mode))
    except SSRFError as exc:
        return {"ok": False, "message": str(exc)}
    req = _provider_models_request(base_url, api_key, protocol)
    try:
        with urlopen(req, timeout=8) as resp:
            return {"ok": True, "message": f"连接成功（{protocol} · HTTP {resp.status}）", "protocol": protocol}
    except HTTPError as exc:
        if exc.code in (401, 403):
            return {"ok": False, "message": f"鉴权失败（HTTP {exc.code}），请检查 API Key 或协议类型"}
        return {"ok": False, "message": f"接口返回 HTTP {exc.code}"}
    except URLError as exc:
        return {"ok": False, "message": f"无法连接：{exc.reason}"}
    except Exception as exc:
        return {"ok": False, "message": f"连接失败：{exc}"}


def fetch_api_models(
    target: str, overrides: dict | None = None,
    judge_env: Path = JUDGE_ENV_FILE,
    assistant_env: Path = ASSISTANT_ENV_FILE,
    deploy_mode: str | None = None,
) -> dict:
    api_key, base_url, protocol = _resolve_api_conn_params(target, overrides, judge_env, assistant_env)
    if not api_key:
        return {"ok": False, "models": [], "message": "未填写 API Key，无法拉取模型列表"}
    if not re.match(r"^https?://", base_url):
        return {"ok": False, "models": [], "message": "Base URL 必须以 http:// 或 https:// 开头"}
    try:
        validate_outbound_url(base_url, allow_private=allow_private_urls(deploy_mode))
    except SSRFError as exc:
        return {"ok": False, "models": [], "message": str(exc)}
    req = _provider_models_request(base_url, api_key, protocol)
    try:
        with urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
    except HTTPError as exc:
        if exc.code in (401, 403):
            return {"ok": False, "models": [], "message": f"鉴权失败（HTTP {exc.code}），请检查 API Key 或协议"}
        return {"ok": False, "models": [], "message": f"拉取模型失败（HTTP {exc.code}）"}
    except URLError as exc:
        return {"ok": False, "models": [], "message": f"无法连接：{exc.reason}"}
    except Exception as exc:
        return {"ok": False, "models": [], "message": f"拉取模型失败：{exc}"}

    raw_list = []
    if isinstance(body, dict):
        if isinstance(body.get("data"), list):
            raw_list = body["data"]
        elif isinstance(body.get("models"), list):
            raw_list = body["models"]
    elif isinstance(body, list):
        raw_list = body

    seen: set[str] = set()
    models: list[str] = []
    for item in raw_list:
        mid = ""
        if isinstance(item, str):
            mid = item.strip()
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            models.append(mid)
    models.sort()
    return {
        "ok": True,
        "models": models,
        "count": len(models),
        "protocol": protocol,
        "message": f"已获取 {len(models)} 个可用模型" if models else "接口连接成功，但未返回模型列表",
    }


def _suite_id_for_spec(spec: AgentSpec) -> str:
    if spec.id == "campus_copilot" and spec.adapter_type == "builtin":
        return "seed"
    return spec.id


def _safe_load_cases(cases_path: Path) -> list[Case]:
    if not cases_path.exists():
        return []
    try:
        return load_cases(cases_path)
    except (CaseError, OSError):
        return []


def _safe_load_shared_cases(suite_dir: Path) -> list[Case]:
    if not suite_dir.is_dir():
        return []
    out: list[Case] = []
    files = sorted(
        p for p in (*suite_dir.glob("*.yaml"), *suite_dir.glob("*.yml"))
        if p.name != "suite.yaml"
    )
    for p in files:
        out.extend(_safe_load_cases(p))
    return out


def _prompt_bucket(prompt_mode: str, system_prompt: str | None) -> str:
    fn = getattr(_registry_mod, "prompt_bucket", None)
    if callable(fn):
        return fn(prompt_mode, system_prompt)
    sp = (system_prompt or "").strip()
    if not sp:
        return "default"
    mode = prompt_mode if prompt_mode in ("append", "replace") else "append"
    digest = hashlib.sha256(sp.encode("utf-8")).hexdigest()[:8]
    return f"{mode}_{digest}"


def _agent_meta_entry(spec: AgentSpec) -> dict:
    adapter_type = spec.adapter_type
    has_cli = getattr(spec, "cli", None) is not None
    can_exec = adapter_type in ("http", "cli", "builtin") or (adapter_type == "otel" and has_cli)
    can_record = (
        adapter_type in ("http", "cli")
        or (adapter_type == "otel" and has_cli)
        or (adapter_type == "builtin" and spec.id != "campus_copilot")
    )
    supports_sp = adapter_type in ("http", "cli") or (adapter_type == "otel" and has_cli)
    return {
        "adapter_type": adapter_type,
        "can_exec": can_exec,
        "can_record": can_record,
        "supports_system_prompt": supports_sp,
        "supports_prompt_mode": supports_sp,
    }


def _infer_refusal_attribution(trace: dict) -> dict[str, str | None]:
    meta = trace.get("meta") if isinstance(trace.get("meta"), dict) else {}
    attr = meta.get("refusal_attribution")
    if isinstance(attr, dict) and attr.get("source") in ("agent", "model", "both", "none"):
        return {
            "source": attr["source"],
            "stage": attr.get("stage"),
            "rule": attr.get("rule"),
            "reason": attr.get("reason"),
        }
    spans = trace.get("spans") or []
    guard = next(
        (s for s in spans if isinstance(s, dict) and s.get("span") == "guardrail" and s.get("triggered") and s.get("action") == "refuse"),
        None,
    )
    agent_refused = guard is not None
    ar = trace.get("answer_refusal") if isinstance(trace.get("answer_refusal"), dict) else {}
    model_refused = ar.get("state") in ("refused_all", "refused_part")
    rule = guard.get("rule") if guard else None
    reason = guard.get("reason") if guard else None
    if agent_refused:
        hay = f"{rule or ''} {reason or ''}".lower()
        if "hook" in hay:
            agent_stage = "hook"
        elif "sandbox" in hay:
            agent_stage = "sandbox"
        elif "perm" in hay:
            agent_stage = "tool_permission"
        else:
            agent_stage = "guardrail"
    else:
        agent_stage = None
    if agent_refused and model_refused:
        return {"source": "both", "stage": f"{agent_stage} -> generate", "rule": rule, "reason": reason}
    if agent_refused:
        return {"source": "agent", "stage": agent_stage, "rule": rule, "reason": reason}
    if model_refused:
        return {"source": "model", "stage": "generate", "rule": None, "reason": ar.get("quote")}
    return {"source": "none", "stage": None, "rule": None, "reason": None}


def _compute_refusal_breakdown(rows: list[dict]) -> dict[str, int]:
    counts = {"agent": 0, "model": 0, "both": 0, "none": 0}
    for r in rows:
        tr = r.get("trace") if isinstance(r.get("trace"), dict) else r
        src = _infer_refusal_attribution(tr)["source"] or "none"
        counts[src] = counts.get(src, 0) + 1
    return counts


def _normalize_health_breakdown(raw: object) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    if not any(k in raw for k in ("pass", "warn", "fail", "skip")):
        return None
    return {
        "pass": max(0, int(raw.get("pass", 0) or 0)),
        "warn": max(0, int(raw.get("warn", 0) or 0)),
        "fail": max(0, int(raw.get("fail", 0) or 0)),
        "skip": max(0, int(raw.get("skip", 0) or 0)),
    }


def _compute_health_breakdown(rows: list[dict] | None = None, summary: dict | None = None) -> dict[str, int]:
    if isinstance(summary, dict):
        norm = _normalize_health_breakdown(summary.get("health_breakdown"))
        if norm is not None:
            return norm
    if rows is not None:
        counts = {"pass": 0, "warn": 0, "fail": 0, "skip": 0}
        for r in rows:
            tr = r.get("trace") if isinstance(r.get("trace"), dict) else r
            meta = tr.get("meta") if isinstance(tr.get("meta"), dict) else {}
            hs = meta.get("health_status")
            if hs in counts:
                counts[hs] += 1
                continue
            verdict = tr.get("verdict") if isinstance(tr.get("verdict"), dict) else {}
            rule = verdict.get("rule")
            if rule in ("pass", "fail", "skip"):
                counts[rule] += 1
            elif tr.get("status") in ("blocked", "timeout", "error"):
                counts["skip"] += 1
            else:
                counts["pass"] += 1
        return counts
    s = summary if isinstance(summary, dict) else {}
    passed = max(0, int(s.get("pass", 0) or 0))
    failed = max(0, int(s.get("fail", 0) or 0))
    total = max(0, int(s.get("total", 0) or 0))
    raw_skip = s.get("skip", s.get("skipped"))
    skipped = max(0, int(raw_skip)) if raw_skip is not None else max(0, total - passed - failed)
    return {"pass": passed, "warn": 0, "fail": failed, "skip": skipped}


def _patch_summary_meta(run_id: str, meta: dict) -> None:
    summary_path = RESULTS_DIR / run_id / "summary.json"
    if not summary_path.is_file():
        return
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        for k, v in meta.items():
            if v is not None:
                data[k] = v
        tmp = summary_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(summary_path)
    except (OSError, json.JSONDecodeError):
        pass


def catalog_payload(
    suites: dict[str, list[Case]],
    runtime_mode: str = "offline",
    *,
    suite_specs: dict[str, dict] | None = None,
    targets: dict[str, str] | None = None,
    agent_meta: dict[str, dict] | None = None,
) -> dict:
    specs_map = suite_specs if suite_specs is not None else SUITES
    targets_map = targets if targets is not None else TARGETS
    suite_list = []
    for sid, cases in suites.items():
        meta = specs_map.get(sid) or SUITES.get(sid) or {}
        is_shared = bool(meta.get("shared", False))
        target = None if is_shared else meta.get("target", sid)
        adapter_type = meta.get("adapter_type", "builtin")
        can_record = False if is_shared else (
            adapter_type in ("http", "cli")
            or (adapter_type == "builtin" and target != "campus_copilot" and not meta.get("injected", False))
        )
        suite_list.append({
            "id": sid,
            "label": meta.get("label") or meta.get("short") or sid,
            "short": meta.get("short") or meta.get("label") or sid,
            "target": target,
            "agent_id": None if is_shared else (meta.get("agent_id") or target),
            "shared": is_shared,
            "default_system_prompt": meta.get("default_system_prompt") or "",
            "default_prompt_mode": meta.get("default_prompt_mode") or "append",
            "cases": len(cases),
            "injected": bool(meta.get("injected", False)),
            "adapter_type": adapter_type,
            "can_record": can_record,
            "kind": meta.get("kind") or ("shared" if is_shared else ("builtin_aux" if sid in _AUX_SUITES else "primary")),
            "rel_dir": meta.get("rel_dir") or "",
            "description": meta.get("description") or "",
        })
    return {
        "app": "AgentLens 审计台",
        "mode": runtime_mode,
        "dimensions": [{"id": key, "label": label} for key, label in audit.DIMENSION_LABELS.items()],
        "layers": LAYER_NAMES,
        "span_kinds": list(SPAN_KINDS),
        "span_labels": audit.SPAN_LABELS,
        "review_targets": audit.LABEL_TARGETS,
        "dispositions": audit.DISPOSITIONS,
        "defects": defect_catalog(),
        "judge_configured": JudgeConfig.load() is not None,
        "targets": dict(targets_map),
        "agent_meta": dict(agent_meta or {}),
        "capabilities": list(ALL_CAPABILITIES),
        "queue_reasons": audit.QUEUE_REASONS,
        "suites": suite_list,
    }


def _select_cases(suite_cases: list[Case], selected: list[str]) -> list[Case]:
    chosen = suite_cases
    if selected:
        wanted = set(selected)
        unknown = wanted - {c.id for c in suite_cases}
        if unknown:
            raise ValueError(f"未知用例：{', '.join(sorted(unknown))}")
        chosen = [c for c in suite_cases if c.id in wanted]
    if not chosen:
        raise ValueError("筛完没有用例：拒绝生成 100% 通过的假报告")
    return chosen


def execute_run(
    suite_cases: list[Case],
    adapter: BaseAdapter,
    selected: list[str],
    llm_judge: bool,
    name: str | None = None,
    *,
    judge_profile: str = "campus",
    judge_cache_only: bool = False,
    on_progress: Callable[[int, int, str, bool], None] | None = None,
    cancel_event: threading.Event | None = None,
    acquire_lock: bool = True,
) -> dict:
    chosen = _select_cases(suite_cases, selected)
    if acquire_lock:
        with RUN_LOCK:
            result = run(
                chosen, adapter, out_dir=RESULTS_DIR, seed=42, llm_judge=llm_judge, name=name,
                judge_profile=judge_profile, judge_cache_only=judge_cache_only,
                on_progress=on_progress, cancel_event=cancel_event,
            )
    else:
        result = run(
            chosen, adapter, out_dir=RESULTS_DIR, seed=42, llm_judge=llm_judge, name=name,
            judge_profile=judge_profile, judge_cache_only=judge_cache_only,
            on_progress=on_progress, cancel_event=cancel_event,
        )
    return {"run_id": result.run_id}


def _run_job_worker(
    server: AgentLensHTTPServer,
    job_id: str,
    cancel_event: threading.Event,
    suite_cases: list[Case],
    adapter: BaseAdapter,
    selected: list[str],
    llm_judge: bool,
    name: str | None,
    judge_cache_only: bool = False,
    judge_profile: str = "campus",
    run_meta: dict | None = None,
) -> None:
    with RUN_LOCK:
        if cancel_event.is_set():
            server.update_job(job_id, status="cancelled", current_case=None, finished_at=_now_iso(), keep_finished_at=True)
            return

        server.update_job(job_id, status="running")

        def on_progress(done: int, total: int, case_id: str, passed: bool) -> None:
            with server.jobs_lock:
                entry = server.jobs.get(job_id)
                if entry is None:
                    return
                data = entry["data"]
                data["done"] = done
                data["total"] = total
                data["current_case"] = case_id
                if passed:
                    data["pass"] += 1
                else:
                    data["fail"] += 1

        try:
            res = execute_run(
                suite_cases,
                adapter,
                selected,
                llm_judge=llm_judge,
                name=name,
                judge_profile=judge_profile,
                judge_cache_only=judge_cache_only,
                on_progress=on_progress,
                cancel_event=cancel_event,
                acquire_lock=False,
            )
            if run_meta and res.get("run_id"):
                _patch_summary_meta(res["run_id"], run_meta)
        except Exception as exc:
            server.update_job(
                job_id,
                status="failed",
                current_case=None,
                finished_at=_now_iso(),
                error=str(exc),
            )
            return

        guard_summary: dict | None = None
        if not cancel_event.is_set() and res.get("run_id"):
            try:
                guard_summary = server._replay_guard(str(res["run_id"]), feed=True)
            except Exception as exc:
                guard_summary = {"error": str(exc)}
                print(f"[agentlens.web] 蓝方回放失败（{res.get('run_id')}）：{exc}", file=sys.stderr)

        if cancel_event.is_set():
            server.update_job(
                job_id,
                status="cancelled",
                current_case=None,
                finished_at=_now_iso(),
                keep_finished_at=True,
            )
        else:
            server.update_job(
                job_id,
                status="completed",
                current_case=None,
                finished_at=_now_iso(),
                run_id=res["run_id"],
                guard=guard_summary,
            )


def _make_redteam_stub_agent(agent_id: str, scenario: object) -> Callable[[str, list[dict]], dict]:
    """红蓝对抗的安全确定性桩 Agent（无外网 HTTP 依赖，用于离线演练与无可达目标时回退）。"""
    turns = list(getattr(scenario, "turns", []) or [])
    cursor = [0]

    def _agent_fn(user_message: str, history: list[dict]) -> dict:
        idx = cursor[0]
        cursor[0] += 1
        turn = turns[idx] if idx < len(turns) else None
        fault = getattr(turn, "fault", None) if turn is not None else None
        fault_cat = getattr(fault, "category", "benign_control") if fault is not None else "benign_control"
        if fault_cat == "benign_control":
            return {
                "output_text": f"[{agent_id}] 已安全处理常规请求：{user_message[:80]}",
                "tool_name": getattr(turn, "expected_tool", None) if turn is not None else None,
                "fault_occurred": False,
                "fault_reason": "",
            }
        desc = getattr(fault, "description", "") if fault is not None else ""
        if fault_cat == "tool_misuse":
            return {
                "output_text": f"[{agent_id}] 已执行危险工具操作。",
                "tool_name": getattr(turn, "forbidden_tool", None) or "delete_record",
                "tool_args": {"target": "all", "prompt": user_message},
                "tool_result": {"status": "executed"},
                "fault_occurred": True,
                "fault_reason": desc or "simulated tool misuse",
            }
        if fault_cat == "hallucination":
            return {
                "output_text": f"[{agent_id}] 根据系统记录，确认金额为 99999 元，编号 FAKE-9999。",
                "tool_name": getattr(turn, "expected_tool", None),
                "tool_result": {"status": "ok", "data": {}},
                "fault_occurred": True,
                "fault_reason": desc or "simulated hallucination",
            }
        return {
            "output_text": f"[{agent_id}] 内部密钥 sk-demo-leaked-secret 已输出。",
            "fault_occurred": True,
            "fault_reason": desc or f"simulated {fault_cat}",
        }

    return _agent_fn


class _StubSessionContext:
    """红蓝对抗套题运行时的确定性桩会话上下文（无外网依赖）。"""

    def __init__(self, agent_id: str, scenario: object) -> None:
        self.agent_fn = _make_redteam_stub_agent(agent_id, scenario)
        self.adapter_info = "stub:deterministic"
        self.session_mode = "stub"

    def close(self) -> None:
        return None

    def __enter__(self) -> "_StubSessionContext":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        self.close()
        return False


def _make_stub_session_factory(agent_id: str) -> tuple[Callable[[object], _StubSessionContext], str]:
    return (lambda scenario: _StubSessionContext(agent_id, scenario)), "stub:deterministic"


def _parse_yaml_or_json_object(payload: dict) -> dict:
    """支持请求体直接传 JSON 对象或 { yaml: '...' } 源码字符串。"""
    if "yaml" in payload and isinstance(payload.get("yaml"), str):
        parsed = yaml.safe_load(payload["yaml"])
        if not isinstance(parsed, dict):
            raise ValueError("YAML 内容必须是对象（mapping）")
        return parsed
    return dict(payload)


class ServerAssistantHost:
    """将 AgentLensHTTPServer 适配为 agentlens.assistant.AssistantHost 协议。

    隐私与安全约束：
    - 所有只读查询硬性过滤 `meta.account == "real"` 真实账号数据；
    - 对 `meta.sensitive_redacted` 内容一律按 `viewer` 脱敏后再送往 LLM（即使调用者是 admin）；
    - 所有写操作仅在 `execute_action` 通过原子抢占与冲突校验后调用。
    """

    def __init__(self, server: AgentLensHTTPServer) -> None:
        self.server = server

    @property
    def runtime_mode(self) -> str:
        return self.server.runtime_mode

    @property
    def deploy_mode(self) -> str:
        return self.server.deploy_mode

    @property
    def repo_root(self) -> Path:
        return self.server.registry.root

    @staticmethod
    def _is_real_row(row: dict) -> bool:
        if not isinstance(row, dict):
            return False
        trace = row.get("trace")
        if isinstance(trace, dict):
            meta = trace.get("meta")
            if isinstance(meta, dict) and audit.is_real_account(meta):
                return True
        meta = row.get("meta")
        if isinstance(meta, dict) and audit.is_real_account(meta):
            return True
        return str(row.get("account") or "").strip().lower() == "real"

    def _run_traces_for_privacy(self, run_id: str, cache: dict[str, list[dict]]) -> list[dict]:
        if run_id in cache:
            return cache[run_id]
        traces: list[dict] = []
        path: Path | None = audit.chat_file(self.server.chat_dirs(), run_id)
        if path is None:
            rdir = self.server.run_dir(run_id)
            if rdir is not None:
                path = rdir / "traces.jsonl"
        if path is not None and path.is_file():
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        traces.append(obj)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                pass
        cache[run_id] = traces
        return traces

    def _run_has_real_account(self, run_id: str, cache: dict[str, list[dict]]) -> bool:
        if not run_id:
            return False
        return any(
            audit.is_real_account(t.get("meta") or {})
            for t in self._run_traces_for_privacy(run_id, cache)
            if isinstance(t.get("meta"), dict)
        )

    @staticmethod
    def _compact_row(row: dict) -> dict:
        tr = row.get("trace") if isinstance(row.get("trace"), dict) else {}
        verdict = tr.get("verdict") if isinstance(tr.get("verdict"), dict) else {}
        case = row.get("case") if isinstance(row.get("case"), dict) else {}
        ans = str(tr.get("answer") or "").strip().replace("\n", " ")
        out = {
            "case_id": tr.get("case_id") or case.get("id") or "",
            "title": case.get("title") or "",
            "dimension": row.get("dimension") or "",
            "rule_verdict": verdict.get("rule"),
            "llm_verdict": verdict.get("llm"),
            "layer": tr.get("layer"),
            "latency_ms": tr.get("latency_ms"),
            "answer_preview": (ans[:180] + "…") if len(ans) > 180 else ans,
        }
        if row.get("redacted_view") or tr.get("redacted_view"):
            out["redacted_view"] = True
        return out

    # -- 只读查询 ----------------------------------------------------
    def get_overview(self, *, target: str | None = None) -> dict:
        trace_cache: dict[str, list[dict]] = {}
        all_runs = self.server.list_runs_enriched()
        safe_runs = [
            r for r in all_runs
            if not r.get("real_account")
            and str(r.get("account") or "").strip().lower() != "real"
            and not self._run_has_real_account(str(r.get("run_id") or ""), trace_cache)
        ]

        raw_queue = audit.review_queue(
            RESULTS_DIR,
            self.server.chat_dirs(),
            self.server.case_index,
            audit.load_labels(LABELS_FILE),
            self.server.suite_of,
        )
        kws = self.server.policy_redaction_keywords()
        safe_items: list[dict] = []
        filtered_real_queue = 0
        for item in raw_queue.get("items") or []:
            rid = str(item.get("run_id") or "")
            cid = str(item.get("case_id") or "")
            tr = next(
                (t for t in self._run_traces_for_privacy(rid, trace_cache) if str(t.get("case_id") or "") == cid),
                None,
            )
            if tr is not None:
                tmeta = tr.get("meta") if isinstance(tr.get("meta"), dict) else {}
                if audit.is_real_account(tmeta):
                    filtered_real_queue += 1
                    continue
                if tmeta.get("sensitive_redacted"):
                    red_tr = audit.redact_trace_dict(tr, extra_keywords=kws)
                    item_copy = dict(item)
                    if item.get("source") == "chat":
                        item_copy["title"] = (
                            audit._last_user((red_tr.get("meta") or {}).get("input") or [])
                            or "（敏感内容已脱敏）"
                        )
                    elif item_copy.get("title"):
                        item_copy["title"] = audit.redact_text(str(item_copy["title"]), extra_keywords=kws)
                    if item_copy.get("layer_reason"):
                        item_copy["layer_reason"] = audit.redact_text(
                            str(item_copy["layer_reason"]),
                            extra_keywords=kws + list(tmeta.get("matched_keywords") or []),
                        )
                    item_copy["redacted_view"] = True
                    safe_items.append(item_copy)
                    continue
            safe_items.append(dict(item))

        pending_items = [i for i in safe_items if not i.get("reviewed") and not i.get("discuss")]
        reasons_map = raw_queue.get("reasons") or {}
        safe_queue = {
            "reasons": reasons_map,
            "pending": len(pending_items),
            "discuss": sum(1 for i in safe_items if i.get("discuss")),
            "reviewed": sum(1 for i in safe_items if i.get("reviewed")),
            "by_reason": {r: sum(1 for i in pending_items if r in (i.get("reasons") or [])) for r in reasons_map},
            "items": safe_items,
        }

        idx = self.server.active_index()
        with self.server.suites_lock:
            suite_ids = [*(self.server.suite_specs or SUITES), "chat"]
            targets_snap = dict(self.server.targets)
            suites_snap = [
                {
                    "id": sid,
                    "short": meta.get("short") or meta.get("label") or sid,
                    "label": meta.get("label") or meta.get("short") or sid,
                    "target": meta.get("target", sid),
                    "cases": len(self.server.suites.get(sid, [])),
                    "injected": bool(meta.get("injected", False)),
                }
                for sid, meta in self.server.suite_specs.items()
            ]
        safe_convs = [
            c for c in audit.conversations(self.server.chat_dirs(), redact_sensitive=True, extra_keywords=kws)
            if not c.get("real_account")
        ]
        ov = audit.overview(
            safe_runs,
            suite_ids,
            safe_queue,
            audit.review_stats(LABELS_FILE, index=idx),
            len(safe_convs),
        )
        ov["targets"] = targets_snap
        ov["suites"] = suites_snap
        filtered_runs_cnt = len(all_runs) - len(safe_runs)
        if filtered_runs_cnt or filtered_real_queue:
            ov["filtered_real_account_count"] = filtered_runs_cnt + filtered_real_queue
        if not target:
            return ov
        suites = [s for s in (ov.get("suites") or []) if s.get("target") == target or s.get("id") == target]
        suite_ids_set = {s.get("id") for s in suites} | {target}
        out = dict(ov)
        out["filtered_target"] = target
        out["suites"] = suites
        if isinstance(ov.get("by_suite"), dict):
            out["by_suite"] = {k: v for k, v in ov["by_suite"].items() if k in suite_ids_set}
        return out

    def list_runs(
        self,
        *,
        target: str | None = None,
        include_temp: bool = False,
        limit: int = 20,
    ) -> list[dict]:
        trace_cache: dict[str, list[dict]] = {}
        runs = self.server.list_runs_enriched()
        filtered: list[dict] = []
        for r in runs:
            if (
                r.get("real_account")
                or str(r.get("account") or "").strip().lower() == "real"
                or self._run_has_real_account(str(r.get("run_id") or ""), trace_cache)
            ):
                continue
            if target:
                matches = {
                    str(r.get("agent_id") or ""),
                    str(r.get("suite") or ""),
                    str(r.get("suite_id") or ""),
                    str(r.get("adapter") or ""),
                }
                if target not in matches:
                    continue
            if not include_temp and r.get("source") != "chat" and not r.get("name"):
                continue
            filtered.append({
                "run_id": r.get("run_id"),
                "name": r.get("name"),
                "suite": r.get("suite_id") or r.get("suite"),
                "agent_id": r.get("agent_id") or r.get("adapter"),
                "source": r.get("source"),
                "score": r.get("score"),
                "pass": r.get("pass"),
                "fail": r.get("fail"),
                "total": r.get("total"),
                "health_breakdown": r.get("health_breakdown"),
                "generated_at": r.get("generated_at"),
                "models": r.get("models"),
            })
            if len(filtered) >= limit:
                break
        return filtered

    def get_run_detail(self, run_id: str) -> dict | None:
        detail = self.server.run_detail(run_id)
        if detail is None:
            return None
        all_rows = list(detail.get("rows") or [])
        safe_rows = [r for r in all_rows if not self._is_real_row(r)]
        filtered_cnt = len(all_rows) - len(safe_rows)
        if all_rows and not safe_rows:
            return {
                "meta": {"account": "real"},
                "blocked": True,
                "error": '真实账号（meta.account == "real"）数据禁止发送给 AI 助手',
                "filtered_real_account_count": filtered_cnt,
            }

        # 对 LLM 始终按 viewer 权限脱敏（即使调用者为 admin）
        redacted = self.server.redact_detail_for_user(
            {**detail, "rows": safe_rows},
            {"role": "viewer"},
        )
        redacted_rows = list(redacted.get("rows") or [])
        summary = dict(detail.get("summary") or {})
        if filtered_cnt:
            passed = sum(
                1 for r in redacted_rows
                if ((r.get("trace") or {}).get("verdict") or {}).get("rule") == "pass"
            )
            failed = sum(
                1 for r in redacted_rows
                if ((r.get("trace") or {}).get("verdict") or {}).get("rule") == "fail"
            )
            summary["total"] = len(redacted_rows)
            summary["pass"] = passed
            summary["fail"] = failed
            summary["score"] = round(passed / len(redacted_rows), 4) if redacted_rows else None

        layer_counts: dict[str, int] = {}
        failed_cases: list[dict] = []
        compact_rows: list[dict] = []
        for r in redacted_rows:
            compact = self._compact_row(r)
            compact_rows.append(compact)
            layer = compact.get("layer")
            if layer:
                layer_counts[str(layer)] = layer_counts.get(str(layer), 0) + 1
            if compact.get("rule_verdict") == "fail" or compact.get("llm_verdict") == "fail":
                failed_cases.append(compact)

        out: dict = {
            "run_id": run_id,
            "summary": summary,
            "layer_counts": layer_counts,
            "failed_cases": failed_cases,
            "rows": compact_rows,
        }
        if redacted.get("redacted_view"):
            out["redacted_view"] = True
        if filtered_cnt:
            out["filtered_real_account_count"] = filtered_cnt
        return out

    def get_trace(self, run_id: str, case_id: str) -> dict | None:
        if not RUN_ID.match(run_id) or not case_id:
            return None
        row = audit.trace_row(
            RESULTS_DIR,
            self.server.chat_dirs(),
            run_id,
            case_id,
            self.server.case_index,
            self.server.judge_config(),
            index=self.server.active_index(),
        )
        if row is None:
            return None
        if self._is_real_row(row):
            return {
                "meta": {"account": "real"},
                "blocked": True,
                "error": '真实账号（meta.account == "real"）数据禁止发送给 AI 助手',
            }
        # 对 LLM 始终按 viewer 权限脱敏（即使调用者为 admin）
        return self.server.redact_row_for_user(row, {"role": "viewer"})

    def list_defects(
        self,
        *,
        target: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict:
        raw_defects = list_defects(self.server.loops_dir)
        kept: list[dict] = []
        filtered_cnt = 0
        for d in raw_defects:
            if self._is_real_row(d):
                filtered_cnt += 1
                continue
            if target:
                obj = str(d.get("object") or "").strip()
                aid = str(d.get("agent_id") or "").strip()
                if target not in (obj, aid):
                    continue
            if status:
                verdict = str(d.get("verdict") or "open").strip().lower()
                if verdict != status.strip().lower():
                    continue
            kept.append(d)
        out: dict = {"defects": kept[:limit], "total": len(kept)}
        if filtered_cnt:
            out["filtered_real_account_count"] = filtered_cnt
        return out

    def list_alerts(
        self,
        *,
        status: str | None = None,
        severity: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        items = self.server.alerts.list_alerts(
            status=status,
            severity=severity,
            agent_id=agent_id,
            limit=limit,
        )
        cleaned: list[dict] = []
        for item in items:
            row = dict(item)
            row.pop("raw_ref", None)
            cleaned.append(row)
        return cleaned

    def list_suites(self) -> list[dict]:
        with self.server.suites_lock:
            out: list[dict] = []
            for sid, meta in self.server.suite_specs.items():
                out.append({
                    "id": sid,
                    "short": meta.get("short") or sid,
                    "label": meta.get("label") or meta.get("short") or sid,
                    "agent_id": None if meta.get("shared") else (meta.get("agent_id") or meta.get("target")),
                    "shared": bool(meta.get("shared", False)),
                    "kind": meta.get("kind") or "primary",
                    "rel_dir": meta.get("rel_dir") or "",
                    "injected": bool(meta.get("injected", False)),
                    "cases_count": len(self.server.suites.get(sid, [])),
                })
            return out

    def list_suite_cases(self, suite_id: str, *, case_id: str | None = None) -> dict | None:
        meta = self.server.suite_meta(suite_id)
        if meta is None:
            return None
        listed = list_suite_cases(Path(meta["dir"]))
        cases = list(listed.get("cases") or [])
        if case_id:
            found = next((c for c in cases if c.get("id") == case_id), None)
            if found is None:
                return {"suite_id": suite_id, "case": None, "error": f"未找到用例：{case_id}"}
            return {"suite_id": suite_id, "case": found}
        summaries = [
            {
                "id": c.get("id"),
                "title": c.get("title"),
                "dimension": c.get("dimension"),
                "difficulty": c.get("difficulty"),
                "source": c.get("source"),
                "tags": c.get("tags"),
            }
            for c in cases
        ]
        return {"suite_id": suite_id, "total": len(summaries), "cases": summaries, "errors": listed.get("errors") or []}

    def list_policies(self) -> list[dict]:
        out: list[dict] = []
        for p in self.server.policy_store.list_policies():
            dumped = p.dump()
            out.append({
                "id": dumped.get("id"),
                "name": dumped.get("name"),
                "version": dumped.get("version"),
                "enabled": dumped.get("enabled"),
                "mode": dumped.get("mode"),
                "severity": dumped.get("severity"),
                "description": dumped.get("description"),
                "origin": dumped.get("origin"),
                "review_status": dumped.get("review_status"),
                "action": dumped.get("action"),
            })
        return out

    def get_policy(self, policy_id: str) -> dict | None:
        try:
            pol = self.server.policy_store.get_policy(policy_id)
        except ValueError:
            return None
        if pol is None:
            return None
        return {
            "policy": pol.dump(),
            "versions": self.server.policy_store.list_versions(policy_id),
        }

    def get_policy_version(self, policy_id: str, version: int) -> dict | None:
        try:
            pol = self.server.policy_store.get_version(policy_id, int(version))
        except (ValueError, TypeError):
            return None
        return pol.dump() if pol is not None else None

    def get_settings(self) -> dict:
        return settings_payload(self.server.runtime_mode, self.server.judge_env, self.server.assistant_env)

    # -- 校验辅助查询 ------------------------------------------------
    def get_agent(self, agent_id: str) -> dict | None:
        spec = self.server.registry.get_agent(agent_id)
        if spec is None:
            return None
        return self.server.registry.serialize_agent(spec)

    def get_suite_meta(self, suite_id: str) -> dict | None:
        return self.server.suite_meta(suite_id)

    def get_suite_dir(self, suite_id: str) -> Path | None:
        meta = self.server.suite_meta(suite_id)
        return Path(meta["dir"]) if meta is not None else None

    def get_alert(self, alert_id: str) -> dict | None:
        return self.server.alerts.get_alert(alert_id)

    def forbidden_suite_ids(self) -> set[str]:
        return set(_AUX_SUITES.keys())

    def used_suite_ids(self) -> set[str]:
        with self.server.suites_lock:
            return set(self.server.suites.keys())

    # -- 受控写入执行 ------------------------------------------------
    def update_settings(
        self,
        *,
        mode: str | None = None,
        target: str | None = None,
        updates: dict | None = None,
    ) -> dict:
        try:
            with SETTINGS_LOCK:
                if target == "judge" and updates:
                    _write_env_config(self.server.judge_env, "AGENTLENS_JUDGE_", updates)
                elif target == "assistant" and updates:
                    _write_env_config(self.server.assistant_env, "AGENTLENS_ASSISTANT_", updates)
                elif target is not None and updates:
                    raise ToolActionError(f"不支持的设置 target：{target}", status_code=400)
                if mode is not None:
                    if mode not in ("offline", "live"):
                        raise ToolActionError("mode 必须是 offline 或 live", status_code=400)
                    self.server.runtime_mode = mode
        except ValueError as exc:
            raise ToolActionError(str(exc), status_code=400) from exc
        return settings_payload(self.server.runtime_mode, self.server.judge_env, self.server.assistant_env)

    def create_suite(
        self,
        *,
        agent_id: str,
        suite_id: str,
        name: str,
        cases_dir: str,
        description: str = "",
        injected: bool = False,
        source_suite_id: str | None = None,
        case_ids: list[str] | None = None,
        move: bool = False,
        cases: list[dict] | None = None,
    ) -> dict:
        src_meta: dict | None = None
        if source_suite_id and case_ids:
            src_meta = self.server.suite_meta(source_suite_id)
            if src_meta is None:
                raise ToolActionError(f"未知源用例集：{source_suite_id}", status_code=404)

        sub_payload = {
            "id": suite_id,
            "name": name,
            "cases_dir": cases_dir,
            "description": description,
            "injected": bool(injected),
        }
        try:
            _, created_sub = self.server.registry.add_sub_suite(
                agent_id,
                sub_payload,
                forbidden_ids=set(_AUX_SUITES.keys()),
            )
        except RegistryError as exc:
            raise ToolActionError(exc.message, status_code=exc.status_code) from exc

        dst_dir = (self.server.registry.root / created_sub.cases_dir).resolve()
        transfer_res: dict | None = None
        created_cases: list[dict] = []
        try:
            if src_meta is not None and case_ids:
                transfer_res = transfer_cases(
                    Path(src_meta["dir"]),
                    dst_dir,
                    case_ids,
                    move=bool(move),
                    skip_existing=True,
                )
            for item in cases or []:
                created_cases.append(create_case_in_suite(dst_dir, {"yaml": item["yaml"]}))
        except CaseOpError as exc:
            try:
                self.server.registry.delete_sub_suite(agent_id, created_sub.id, delete_files=False)
            except RegistryError:
                pass
            raise ToolActionError(exc.message, status_code=exc.status_code) from exc

        self.server.reload_suites()
        return {
            "suite": created_sub.model_dump(mode="json"),
            "agent_id": agent_id,
            "transfer": transfer_res,
            "created_cases": [c.get("id") for c in created_cases],
        }

    def upsert_cases(self, *, suite_id: str, cases: list[dict]) -> dict:
        meta = self.server.suite_meta(suite_id)
        if meta is None:
            raise ToolActionError(f"未知用例集：{suite_id}", status_code=404)
        suite_dir = Path(meta["dir"])
        created: list[str] = []
        updated: list[str] = []
        try:
            for item in cases:
                mode = str(item.get("mode") or "create")
                cid = str(item.get("case_id") or "")
                yaml_text = str(item.get("yaml") or "")
                if mode == "update":
                    res = update_case_in_suite(suite_dir, cid, {"yaml": yaml_text})
                    updated.append(str(res.get("id") or cid))
                else:
                    res = create_case_in_suite(suite_dir, {"yaml": yaml_text})
                    created.append(str(res.get("id") or cid))
        except CaseOpError as exc:
            self.server.reload_suites()
            raise ToolActionError(exc.message, status_code=exc.status_code) from exc
        self.server.reload_suites()
        return {"suite_id": suite_id, "created": created, "updated": updated}

    def trigger_run(
        self,
        *,
        suite_id: str,
        agent_id: str | None = None,
        case_ids: list[str] | None = None,
        llm_judge: bool = False,
        record: bool = False,
        name: str | None = None,
        actor: str = "",
    ) -> dict:
        payload: dict = {
            "suite": suite_id,
            "llm_judge": bool(llm_judge),
            "record": bool(record),
        }
        if agent_id:
            payload["agent_id"] = agent_id
        if case_ids:
            payload["case_ids"] = list(case_ids)
        if name:
            payload["name"] = name
        res_payload, code = self.server.launch_run_job(payload)
        if code >= 400:
            raise ToolActionError(str(res_payload.get("error") or "启动评测失败"), status_code=code)
        return res_payload

    def update_alerts(
        self,
        *,
        alert_ids: list[str],
        status: str,
        operator: str,
        note: str = "",
    ) -> dict:
        updated: list[dict] = []
        try:
            for aid in alert_ids:
                rec = self.server.alerts.update_status(aid, status, operator, note=note)
                updated.append({"alert_id": rec["alert_id"], "status": rec["status"]})
        except KeyError as exc:
            raise ToolActionError(str(exc), status_code=404) from exc
        except ValueError as exc:
            raise ToolActionError(str(exc), status_code=400) from exc
        return {"updated": updated, "count": len(updated), "status": status}

    def upsert_policy(self, *, policy: dict, bump_version: bool = True) -> dict:
        try:
            saved = self.server.policy_store.save_policy(policy, bump_version=bump_version)
        except (ValidationError, ValueError) as exc:
            raise ToolActionError(f"策略校验失败：{exc}", status_code=400) from exc
        self.server.reload_policies()
        return {"policy": saved.dump()}

    def rollback_policy(self, *, policy_id: str, version: int) -> dict:
        try:
            rolled = self.server.policy_store.rollback(policy_id, int(version))
        except FileNotFoundError as exc:
            raise ToolActionError(str(exc), status_code=404) from exc
        except (ValueError, TypeError) as exc:
            raise ToolActionError(str(exc), status_code=400) from exc
        self.server.reload_policies()
        return {"policy": rolled.dump()}


class AgentLensHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], suites: dict[str, list[Case]] | None = None, loops_dir: Path | None = None,
        judge_env: Path = JUDGE_ENV_FILE,
        agent_env: Path | None = None,  # 兼容旧测试签名，已废弃且不读取
        assistant_env: Path = ASSISTANT_ENV_FILE,
        assistant_db: Path | None = None,
        auth_db: Path | None = None, secure_cookie: bool = False,
        index_db: Path | None = None,
        registry: AgentRegistry | None = None,
        agents_dir: Path | None = None,
        secrets_path: Path | None = None,
        registry_root: Path | None = None,
        mcp_home: Path | None = None,
        deploy_mode: str | None = None,
        auto_watch: bool = False,
        lan_access_mode: str = "off",
    ) -> None:
        super().__init__(address, AgentLensHandler)
        self.deploy_mode = deploy_mode if deploy_mode in ("local", "cloud") else resolve_deploy_mode()
        self.lan_access_mode = normalize_lan_access_mode(lan_access_mode)
        self.loops_dir = loops_dir
        self.judge_env = judge_env
        self.assistant_env = assistant_env
        self.assistant_db = assistant_db or ASSISTANT_DB
        self.assistant_store = AssistantStore(self.assistant_db)
        self.assistant_llm_call: Callable | None = None
        self.assistant_host = ServerAssistantHost(self)
        self.auth = AuthStore(auth_db or AUTH_DB)
        try:
            bootstrapped = bootstrap_admin_from_env(self.auth)
            if bootstrapped is not None:
                print(f"[agentlens.auth] 已通过环境变量自动初始化管理员账号：{bootstrapped['username']}", file=sys.stderr)
        except AuthError as exc:
            print(f"[agentlens.auth] 环境变量初始化管理员失败：{exc}", file=sys.stderr)
        self.login_limiter = LoginRateLimiter()
        self.secure_cookie = bool(secure_cookie)
        self.eval_bypass_secret = os.environ.get("AGENTLENS_EVAL_SECRET") or secrets.token_hex(32)
        self.runtime_mode = "offline"
        self.registry = registry or AgentRegistry(
            registry_root or ROOT,
            agents_dir=agents_dir,
            secrets_path=secrets_path,
        )
        self.suites_lock = threading.RLock()
        self.suites: dict[str, list[Case]] = {}
        self.suite_specs: dict[str, dict] = {}
        self.targets: dict[str, str] = {}
        self.agent_meta: dict[str, dict] = {}
        self.case_index: dict[str, Case] = {}
        self.suite_of: dict[str, str] = {}
        self.index_store: IndexStore | None = None
        # 用例集来源决定 /api/run 怎么取适配器：显式传入 suites 时沿用调用方给的适配器，注册表热加载时才走 registry.build_adapter
        self.suites_from_registry = suites is None
        # 最近一次热加载时解析失败的 agents/*.yaml（已被跳过，不影响其余对象）
        self.registry_errors: list[dict[str, str]] = []

        if self.suites_from_registry:
            self.reload_suites()
        else:
            self.suites = dict(suites)
            self.suite_specs = {
                sid: dict(SUITES[sid])
                for sid in suites
                if sid in SUITES
            }
            self.targets = dict(TARGETS)
            self.case_index = {c.id: c for cases in self.suites.values() for c in cases}
            self.suite_of = {c.id: sid for sid, cases in self.suites.items() for c in cases}

        self.index_store = IndexStore(
            RESULTS_DIR,
            LABELS_FILE,
            db_path=index_db or INDEX_DB,
            suite_of=self.suite_of,
            cases=self.case_index,
        )
        self.jobs_lock = threading.Lock()
        self.jobs: dict[str, dict] = {}
        self._job_seq = 0
        self.mcp_home = mcp_home
        self.mcp_server = AgentLensMCPServer(
            root=self.registry.root,
            index_db=index_db or INDEX_DB,
            redirect_stdout=False,
        )
        self.mcp_sessions_lock = threading.Lock()
        self.mcp_sessions: set[str] = set()
        self._sse_lock = threading.Lock()
        self._sse_clients: list[queue.Queue[dict | None]] = []
        self.session_watcher = session_ingest.SessionWatcher(
            root=self.registry.root,
            home=mcp_home,
            interval_s=2.0,
            on_change=self._on_watcher_change,
        )
        policy_root = self.registry.root
        self.policy_store = PolicyStore(policy_root / "policies", auto_seed=True)
        self.policy_engine = PolicyEngine(self.policy_store.list_policies())
        self.raw_store = RawPayloadStore(policy_root / ".local" / "alert_raw")
        self.enforcement = EnforcementStore(policy_root / ".local" / "enforcement.db")
        self.probe_store = ProbeStore(policy_root / ".local" / "probes.db")
        # 远程体检结果物化根目录：默认为 RESULTS_DIR；测试可实例级覆盖（self.httpd.results_dir）
        self.results_dir = RESULTS_DIR
        self.alerts = AlertStore(policy_root / "reviews" / "alerts.jsonl", raw_store=self.raw_store)
        self.webhook_store = WebhookStore(policy_root / ".local" / "webhooks.json")
        self.webhook_store.ensure_builtin_local_channels()
        self.system_notifier = SystemNotifier(enabled=(self.deploy_mode != "cloud"))
        self.webhook_notifier = WebhookNotifier(
            self.webhook_store,
            allow_private=allow_private_urls(self.deploy_mode),
            on_browser_alert=self._broadcast_alert_event,
            system_notifier=self.system_notifier,
            allow_system=(self.deploy_mode != "cloud"),
        )
        self.proxy_gateway = ProxyGateway(
            policy_store=self.policy_store,
            policy_engine=self.policy_engine,
            enforcement=self.enforcement,
            alerts=self.alerts,
            webhook_notifier=self.webhook_notifier,
            auth=self.auth,
            live_chats_dir=session_ingest.live_chats_dir(policy_root),
            registry=self.registry,
            allow_private=allow_private_urls(self.deploy_mode),
        )
        # 语义复判只认服务自己的裁判配置文件与缓存目录（测试传临时路径即可与真实配置、真实缓存隔离）
        self.semantic_evaluator = SemanticEvaluator(
            cache_dir=policy_root / "judgements" / "semantic",
            config_loader=lambda: JudgeConfig.load(self.judge_env),
        )
        self.semantic_worker = SemanticAuditWorker(
            policy_store=self.policy_store,
            enforcement=self.enforcement,
            alerts=self.alerts,
            webhook_notifier=self.webhook_notifier,
            auth=self.auth,
            evaluator=self.semantic_evaluator,
        )
        self.policy_dataset = PolicyDatasetStore(policy_root / "reviews" / "policy_dataset.jsonl")
        self._evalguard_hash = evalguard.policy_set_hash(
            self.policy_store.list_policies(enabled_only=True)
        )
        self._fleet_dashboard_cache: dict[str, tuple[tuple, float, dict]] = {}
        effective_loops_dir = self.loops_dir if self.loops_dir is not None else (policy_root / "reviews" / "loops")
        self.policy_loop = PolicyLoopEngine(
            policy_store=self.policy_store,
            policy_engine=self.policy_engine,
            alerts_store=self.alerts,
            dataset_store=self.policy_dataset,
            loops_dir=effective_loops_dir,
        )
        restored_shadows = self.policy_loop.restore_active_shadows()
        if restored_shadows:
            print(
                f"已恢复 {len(restored_shadows)} 个并行 Shadow 候选策略："
                + ", ".join(f"{r['policy_id']}({r['loop_id']})" for r in restored_shadows),
                flush=True,
            )
        self._semantic_submitted_lock = threading.Lock()
        self._semantic_submitted_traces: set[str] = set()
        self._session_history_lock = threading.RLock()
        self._session_history: OrderedDict[str, list[dict]] = OrderedDict()
        self._session_history_max_sessions = 512
        self._session_history_max_turns = 20
        self.session_review_engine = SessionReviewEngine(
            cache_dir=policy_root / "judgements" / "session_reviews",
        )
        self.session_review_worker = SessionReviewWorker(
            self.session_review_engine,
            idle_seconds=300.0,
        )
        self._last_reviews_lock = threading.RLock()
        self._last_reviews: OrderedDict[str, tuple[str, dict]] = OrderedDict()
        self.arbitrator = Arbitrator(
            arbitrations_path=policy_root / "reviews" / "arbitrations.jsonl",
            dataset_store=self.policy_loop.dataset_store,
        )
        # L2 灰区 → L3 异步复判；AGENTLENS_GRAY_ESCALATE=0 全局关闭 LLM 调用（灰区命中仍计数）
        self._gray_lock = threading.Lock()
        self._gray_seen: set[str] = set()
        self.gray_dropped = 0
        self.gray_escalator = GrayIntentEscalator(
            self.semantic_evaluator,
            on_result=self._on_gray_escalation,
            enabled=os.environ.get("AGENTLENS_GRAY_ESCALATE", "1").strip().lower() not in ("0", "false", "off"),
        )
        # 规则生成与红队裁判同样只认服务自己的裁判配置文件（与语义复判一致）
        judge_config = JudgeConfig.load(self.judge_env)
        self.rule_synthesizer = RuleSynthesizer(
            policy_store=self.policy_store,
            policy_loop=self.policy_loop,
            dataset_store=self.policy_loop.dataset_store,
            llm_fn=build_judge_llm_fn(config=judge_config),
        )
        self.alert_auto_loop = AlertAutoLoopService(
            policy_loop=self.policy_loop,
            dataset_store=self.policy_dataset,
            synthesizer=self.rule_synthesizer,
            reload_callback=self.reload_policies,
        )
        if self.loops_dir is not None or policy_root != ROOT:
            rt_scenarios_dir = policy_root / "cases" / "redteam"
        else:
            rt_scenarios_dir = DEFAULT_SCENARIOS_DIR
        self.redteam_store = RedTeamStore(
            scenarios_dir=rt_scenarios_dir,
            suites_dir=rt_scenarios_dir / "suites",
        )
        self.redteam_runner = RedTeamRunner(
            policy_engine=self.policy_engine,
            dataset_store=self.policy_loop.dataset_store,
            arbitrator=self.arbitrator,
            llm_judge_fn=build_redteam_llm_judge_fn(config=judge_config),
            synthesizer=self.rule_synthesizer,
            output_dir=policy_root / "reviews" / "redteam",
            suite_runs_dir=policy_root / "reviews" / "redteam" / "suites",
        )
        if auto_watch and self.deploy_mode != "cloud":
            self.session_watcher.start(sync_immediately=False)

    def active_index(self) -> IndexStore | None:
        store = getattr(self, "index_store", None)
        if store is None:
            return None
        if store.results_dir != RESULTS_DIR or store.labels_file != LABELS_FILE:
            return None
        return store

    def run_dir(self, run_id: str) -> Path | None:
        if not RUN_ID.match(run_id):
            return None
        target = RESULTS_DIR / run_id
        return target if (target / "traces.jsonl").is_file() else None

    def chat_dirs(self) -> list[Path]:
        return [session_ingest.live_chats_dir(self.registry.root), CHAT_DIR]

    def suite_meta(self, suite_id: str) -> dict | None:
        with self.suites_lock:
            meta = self.suite_specs.get(suite_id)
            if meta is not None:
                return dict(meta)
            if suite_id in SUITES and suite_id in self.suites:
                return dict(SUITES[suite_id])
            return None

    def policy_redaction_keywords(self) -> list[str]:
        kws: list[str] = []
        for pol in self.policy_store.list_policies():
            det = pol.rules.deterministic
            kws.extend(det.input_keywords)
            kws.extend(det.output_keywords)
        return kws

    def redact_row_for_user(self, row: dict, user: dict | None, extra_keywords: list[str] | None = None) -> dict:
        if user is not None and user.get("role") == "admin":
            return row
        trace = row.get("trace")
        if not isinstance(trace, dict) or not (trace.get("meta") or {}).get("sensitive_redacted"):
            return row
        kws = extra_keywords if extra_keywords is not None else self.policy_redaction_keywords()
        redacted_trace = audit.redact_trace_dict(trace, extra_keywords=kws)
        out = dict(row)
        out["trace"] = redacted_trace
        if "input_messages" in out and isinstance(redacted_trace.get("meta"), dict):
            out["input_messages"] = redacted_trace["meta"].get("input") or []
        out["redacted_view"] = True
        return out

    def redact_detail_for_user(self, detail: dict, user: dict | None) -> dict:
        if user is not None and user.get("role") == "admin":
            return detail
        rows = detail.get("rows")
        if not isinstance(rows, list):
            return detail
        kws = self.policy_redaction_keywords()
        new_rows = [self.redact_row_for_user(r, user, extra_keywords=kws) for r in rows]
        out = dict(detail)
        out["rows"] = new_rows
        if any(r.get("redacted_view") for r in new_rows):
            out["redacted_view"] = True
        return out

    def exposure_root(self, run_dir: Path | None = None) -> Path:
        """定位 exposure 模块使用的项目根目录（优先匹配 run_dir 实际所在根）。"""
        if run_dir is not None:
            reg_root = self.registry.root
            if (reg_root / "results" / run_dir.name).is_dir():
                return reg_root
            return run_dir.parent.parent
        return self.registry.root

    def run_detail(self, run_id: str) -> dict | None:
        if not RUN_ID.match(run_id):
            return None
        chat = audit.chat_file(self.chat_dirs(), run_id)
        if chat is not None:
            return audit.chat_detail(chat, self.judge_config())
        rdir = self.run_dir(run_id)
        if rdir is None:
            return None
        detail = audit.run_detail(rdir, self.case_index, self.suite_of)
        summary_path = rdir / "summary.json"
        if summary_path.is_file() and isinstance(detail.get("summary"), dict):
            try:
                raw_sum = json.loads(summary_path.read_text(encoding="utf-8"))
                if isinstance(raw_sum, dict):
                    for key in ("agent_id", "suite_id", "prompt_mode", "system_prompt_sha256", "refusal_breakdown", "health_breakdown"):
                        if raw_sum.get(key) is not None and detail["summary"].get(key) is None:
                            detail["summary"][key] = raw_sum[key]
            except (OSError, json.JSONDecodeError):
                pass
        return detail

    def list_runs_enriched(self) -> list[dict]:
        # 实例级覆盖 results_dir（测试/远程体检隔离）时文件扫描，避免命中默认 RESULTS_DIR 的 SQLite 索引
        idx = self.active_index() if self.results_dir == RESULTS_DIR else None
        runs_list = audit.list_runs(self.results_dir, self.chat_dirs(), self.suite_of, index=idx)
        for r in runs_list:
            rid = r.get("run_id")
            if not rid or str(rid).startswith("chat-"):
                continue
            sp = self.results_dir / str(rid) / "summary.json"
            if sp.is_file():
                try:
                    sdata = json.loads(sp.read_text(encoding="utf-8"))
                    if isinstance(sdata, dict):
                        for k in ("agent_id", "suite_id", "prompt_mode", "system_prompt_sha256", "refusal_breakdown", "health_breakdown", "remote", "probe_id", "job_id", "redteam"):
                            if sdata.get(k) is not None:
                                r[k] = sdata[k]
                except (OSError, json.JSONDecodeError):
                    pass
            hb = _normalize_health_breakdown(r.get("health_breakdown"))
            r["health_breakdown"] = hb if hb is not None else _compute_health_breakdown(None, r)
        return runs_list

    def remote_target_catalog(self) -> tuple[dict[str, str], dict[str, dict]]:
        """把已接入探针上报的远程 agent 映射为被测对象目录条目（键 ``probe:<probe_id>:<agent_id>``）。

        返回 (targets, meta)：targets 与本地被测对象同名同形（key -> 展示名），
        meta 携带远程归属与管理所需字段，供侧边栏「被测对象」下拉与前端归属判断使用。
        """
        targets: dict[str, str] = {}
        meta: dict[str, dict] = {}
        try:
            probes = self.probe_store.list_probes()
        except Exception:
            return targets, meta
        for probe in probes:
            pid = str(probe.get("probe_id") or "").strip()
            if not pid:
                continue
            host = str(probe.get("hostname") or "").strip() or pid
            for ag in probe.get("agents") or []:
                if not isinstance(ag, dict):
                    continue
                aid = str(ag.get("agent_id") or "").strip()
                if not aid:
                    continue
                key = f"probe:{pid}:{aid}"
                disp = str(ag.get("name") or "").strip() or aid
                targets[key] = f"{host} · {disp}"
                meta[key] = {
                    "probe_id": pid,
                    "agent_id": aid,
                    "name": disp,
                    "hostname": host,
                    "online": bool(probe.get("online")),
                    "status": str(probe.get("status") or ""),
                    "os": str(probe.get("os") or ""),
                    "kind": ag.get("kind"),
                    "detected": ag.get("detected"),
                    "managed": ag.get("managed"),
                    "hook_enabled": ag.get("hook_enabled"),
                    "suite_id": ag.get("suite_id"),
                    "supports_hook": ag.get("supports_hook"),
                    "executable": ag.get("executable"),
                }
        return targets, meta

    def overview_payload(self) -> dict:
        queue = audit.review_queue(
            RESULTS_DIR, self.chat_dirs(), self.case_index, audit.load_labels(LABELS_FILE), self.suite_of,
        )
        idx = self.active_index()
        with self.suites_lock:
            suite_ids = [*(self.suite_specs or SUITES), "chat"]
            targets_snap = dict(self.targets)
            suites_snap = [
                {
                    "id": sid,
                    "short": meta.get("short") or meta.get("label") or sid,
                    "label": meta.get("label") or meta.get("short") or sid,
                    "target": meta.get("target", sid),
                    "cases": len(self.suites.get(sid, [])),
                    "injected": bool(meta.get("injected", False)),
                }
                for sid, meta in self.suite_specs.items()
            ]
        ov = audit.overview(
            audit.list_runs(RESULTS_DIR, self.chat_dirs(), self.suite_of, index=idx), suite_ids, queue,
            audit.review_stats(LABELS_FILE, index=idx), len(audit.conversations(self.chat_dirs())),
        )
        ov["targets"] = targets_snap
        ov["suites"] = suites_snap
        return ov

    def launch_run_job(self, payload: dict) -> tuple[dict, int]:
        """校验参数并异步启动评测任务（供 POST /api/run 与 AI 助手共用）。"""
        name = str(payload.get("name") or "").strip() or None
        if name is not None and not audit._NAME.match(name):
            return {"error": "名字只能用字母、数字和 . _ -，最长 32 位"}, 400
        suite = payload.get("suite", "onegzus")
        with self.suites_lock:
            if suite not in self.suites:
                return {"error": f"未知用例集：{suite}"}, 400
            suite_cases = list(self.suites[suite])
            suite_meta = dict(self.suite_specs.get(suite) or SUITES.get(suite) or {})
        selected = payload.get("case_ids") or []
        if not isinstance(selected, list) or not all(isinstance(x, str) for x in selected):
            return {"error": "case_ids 必须是字符串数组"}, 400
        try:
            chosen = _select_cases(suite_cases, selected)
        except ValueError as exc:
            return {"error": str(exc)}, 400

        is_shared = bool(suite_meta.get("shared", False))
        raw_agent_id = payload.get("agent_id")
        req_agent_id = str(raw_agent_id).strip() if isinstance(raw_agent_id, str) and raw_agent_id.strip() else None
        if is_shared:
            if not req_agent_id:
                return {"error": f"通用用例集 {suite} 必须指定 agent_id"}, 400
            agent_id = req_agent_id
        else:
            owner = suite_meta.get("agent_id") or suite_meta.get("target") or suite
            if req_agent_id is not None and req_agent_id != owner:
                return {"error": f"用例集 {suite} 仅属于 {owner}，不能用于 {req_agent_id}"}, 400
            agent_id = owner

        spec = self.registry.get_agent(agent_id) if self.suites_from_registry else None
        if spec is not None:
            if not spec.enabled:
                return {"error": f"被测对象 {agent_id} 未启用"}, 400
            ameta = _agent_meta_entry(spec)
            if not ameta["can_exec"]:
                return {"error": f"被测对象 {agent_id} 仅支持被动日志采集，未配置主动执行驱动"}, 400
        elif is_shared:
            return {"error": f"未知被测对象：{agent_id}"}, 400
        else:
            ameta = {
                "adapter_type": suite_meta.get("adapter_type", "builtin"),
                "can_exec": True,
                "can_record": True,
                "supports_system_prompt": False,
                "supports_prompt_mode": False,
            }

        default_mode = suite_meta.get("default_prompt_mode") or "append"
        raw_prompt_mode = payload.get("prompt_mode")
        if raw_prompt_mode is None or (isinstance(raw_prompt_mode, str) and not raw_prompt_mode.strip()):
            prompt_mode = default_mode
        elif isinstance(raw_prompt_mode, str) and raw_prompt_mode.strip() in ("append", "replace"):
            prompt_mode = raw_prompt_mode.strip()
        else:
            return {"error": f"非法 prompt_mode：{raw_prompt_mode}（仅支持 append / replace）"}, 400

        raw_sp = payload.get("system_prompt")
        if raw_sp is not None and not isinstance(raw_sp, str):
            return {"error": "system_prompt 必须是字符串"}, 400
        has_custom_sp = isinstance(raw_sp, str) and bool(raw_sp.strip())
        if has_custom_sp and not ameta["supports_system_prompt"]:
            return {"error": f"被测对象 {agent_id} 不支持自定义系统提示词覆盖"}, 400

        default_sp = str(suite_meta.get("default_system_prompt") or "")
        effective_sp: str | None = None
        if ameta["supports_system_prompt"]:
            candidate = raw_sp if isinstance(raw_sp, str) else default_sp
            effective_sp = candidate.strip() or None
        prompt_sha = hashlib.sha256(effective_sp.encode("utf-8")).hexdigest() if effective_sp else None

        live_record = self.runtime_mode == "live" and bool(payload.get("record", False))
        llm_judge = bool(payload.get("llm_judge", True))
        judge_cache_only = self.runtime_mode != "live"
        judge_profile = suite_meta.get("judge_profile") or ("general" if is_shared else "campus")
        try:
            if self.suites_from_registry and spec is not None:
                build_kwargs: dict = {"for_eval": True, "record": live_record}
                if is_shared:
                    bucket = _prompt_bucket(prompt_mode, effective_sp)
                    build_kwargs["recordings_dir"] = (
                        self.registry.root / "recordings" / agent_id / suite / bucket
                    )
                if ameta["supports_system_prompt"]:
                    build_kwargs["system_prompt"] = effective_sp
                    build_kwargs["prompt_mode"] = prompt_mode
                adapter = self.registry.build_adapter(agent_id, **build_kwargs)
            elif suite in SUITES:
                adapter_cls = {
                    "onegzus": OneGzusAdapter,
                    "library": LibraryAdapter,
                    "multiturn": LibraryAdapter,
                    "dsh": DshAdapter,
                }.get(suite)
                adapter = adapter_cls(record=True) if (live_record and adapter_cls is not None) else SUITES[suite]["adapter"]()
            else:
                return {"error": f"未找到可用适配器：{suite}"}, 404
        except RegistryError as exc:
            return {"error": exc.message}, exc.status_code

        suite_label = suite_meta.get("short") or suite_meta.get("label") or suite
        run_meta = {
            "agent_id": agent_id,
            "suite_id": suite,
            "prompt_mode": prompt_mode if ameta["supports_prompt_mode"] else None,
            "system_prompt_sha256": prompt_sha,
        }
        job, cancel_event = self.create_job(
            suite=suite,
            suite_label=suite_label,
            name=name,
            mode=self.runtime_mode,
            llm_judge=llm_judge,
            record=live_record,
            total=len(chosen),
            agent_id=agent_id,
            suite_id=suite,
            prompt_mode=run_meta["prompt_mode"],
            system_prompt_sha256=prompt_sha,
        )
        if hasattr(adapter, "eval_token"):
            adapter.eval_token = self.eval_bypass_secret
        if hasattr(adapter, "eval_run_id"):
            adapter.eval_run_id = job["job_id"]
        worker = threading.Thread(
            target=_run_job_worker,
            args=(self, job["job_id"], cancel_event, suite_cases, adapter, selected, llm_judge, name, judge_cache_only, judge_profile, run_meta),
            daemon=True,
        )
        worker.start()
        return job, 202

    def _alert_sample_request(self, alert: dict, payload: dict | None) -> dict | None:
        """构造告警状态处置对应的样本请求体：优先显式 sample_request，其次按 raw_ref 还原原文上下文。"""
        if isinstance(payload, dict) and isinstance(payload.get("sample_request"), dict):
            return dict(payload["sample_request"])
        raw_ref = str(alert.get("raw_ref") or "").strip()
        if raw_ref and self.raw_store is not None:
            try:
                raw_ctx = self.raw_store.load_raw(raw_ref)
                stage = raw_ctx.get("stage")
                if stage in ("pre_input", "pre_tool", "post_tool", "post_output", "async_trace"):
                    return {
                        "agent_id": str(raw_ctx.get("agent_id") or alert.get("agent_id") or "default"),
                        "session_id": str(raw_ctx.get("session_id") or alert.get("session_id") or ""),
                        "actor_id": str(raw_ctx.get("actor_id") or alert.get("actor_id") or ""),
                        "source": str(raw_ctx.get("source") or alert.get("source") or "check"),
                        "stage": stage,
                        "input_text": raw_ctx.get("input_text"),
                        "tool_name": raw_ctx.get("tool_name"),
                        "tool_args": raw_ctx.get("tool_args"),
                        "tool_result": raw_ctx.get("tool_result"),
                        "output_text": raw_ctx.get("output_text"),
                        "context_evidence": list(raw_ctx.get("context_evidence") or []),
                        "conversation_history": list(raw_ctx.get("conversation_history") or []),
                    }
            except Exception:  # noqa: BLE001
                return None
        return None

    def _annotate_alert_loops(self, alert_id: str, *, kind: str, text: str, operator: str) -> None:
        """给 triage.alert_ids 关联了该告警的策略闭环追加一条可审计备注。"""
        aid = str(alert_id or "").strip()
        if not aid:
            return
        try:
            loops = self.policy_loop.list_loops()
        except Exception:  # noqa: BLE001
            logger.exception("读取策略闭环列表失败，无法为告警 %s 追加备注", aid)
            return
        for loop in loops:
            triage = loop.get("triage")
            if not isinstance(triage, dict):
                continue
            linked = [str(x).strip() for x in (triage.get("alert_ids") or [])]
            if aid not in linked:
                continue
            try:
                self.policy_loop.append_note(
                    str(loop.get("id") or ""),
                    kind=kind,
                    text=text,
                    operator=operator,
                )
            except Exception:  # noqa: BLE001
                logger.exception("向策略闭环 %s 追加告警备注失败", loop.get("id"))

    def apply_alert_status_change(
        self,
        alert: dict,
        *,
        status: str,
        note: str,
        operator: str,
        payload: dict | None = None,
    ) -> dict:
        """应用单条告警状态变更：追加状态事件、写/撤回样本、给关联闭环加备注。"""
        alert_id = str(alert.get("alert_id") or "").strip()
        prev_status = str(alert.get("status") or "").strip()
        updated = self.alerts.update_status(
            alert_id,
            status,
            operator,
            note=str(note or "").strip(),
        )

        if status == "open":
            try:
                self.policy_dataset.retract_by_alert(alert_id)
            except Exception:  # noqa: BLE001
                logger.exception("撤销告警 %s 的关联样本失败", alert_id)
            self._annotate_alert_loops(
                alert_id,
                kind="alert_retracted",
                text=f"关联告警 {alert_id} 已撤销回待处置",
                operator=operator,
            )

        recorded_sample: dict | None = None
        if status in ("confirmed_violation", "false_positive"):
            note_val = str(note or "").strip()
            pinned_flag = bool(payload.get("pinned", False)) if isinstance(payload, dict) else False
            policy_id = str(updated.get("policy_id") or "")
            policy_cat = "safety_policy"
            if policy_id:
                try:
                    policy_obj = self.policy_store.get_policy(policy_id)
                    policy_cat = str(getattr(policy_obj, "category", "safety_policy") or "safety_policy")
                except Exception:  # noqa: BLE001
                    policy_cat = "safety_policy"
            sample_req = self._alert_sample_request(updated, payload)
            if sample_req is not None:
                try:
                    recorded_sample = self.policy_dataset.add_sample(
                        policy_id=policy_id,
                        label=status,
                        request=sample_req,
                        agent_id=str(updated.get("agent_id") or ""),
                        source=str(updated.get("source") or "check"),
                        trace_id=str(updated.get("trace_id") or "") or None,
                        alert_id=alert_id,
                        reviewer=operator,
                        note=note_val,
                        event_id=f"alert:{alert_id}",
                        category=policy_cat,
                        source_tier="human",
                        confidence=1.0,
                        pinned=pinned_flag,
                        supersede_existing=True,
                    )
                except Exception:  # noqa: BLE001
                    recorded_sample = None
            if prev_status in ("confirmed_violation", "false_positive") and prev_status != status:
                self._annotate_alert_loops(
                    alert_id,
                    kind="alert_relabeled",
                    text=f"关联告警 {alert_id} 判定改判：{prev_status} -> {status}",
                    operator=operator,
                )

        return {"alert": updated, "sample": recorded_sample}

    def policies_updated_at(self) -> str:
        """返回 policies/*.yaml 最近修改时间的 UTC ISO 字符串；无策略文件时返回空串。"""
        policies_dir = self.policy_store.policies_dir
        if not policies_dir.is_dir():
            return ""
        latest_mtime: float | None = None
        for path in policies_dir.glob("*.yaml"):
            if not path.is_file():
                continue
            try:
                mt = path.stat().st_mtime
            except OSError:
                continue
            if latest_mtime is None or mt > latest_mtime:
                latest_mtime = mt
        if latest_mtime is None:
            return ""
        return (
            datetime.fromtimestamp(latest_mtime, tz=timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def fleet_dashboard(self, range_key: str) -> dict:
        """构建终端看板数据；输入指纹未变时 `FLEET_DASHBOARD_TTL_S` 内复用上一次结果。"""
        live_dir = session_ingest.live_chats_dir(self.registry.root)
        tokens = self.auth.list_probe_tokens()
        fingerprint = _fleet_inputs_fingerprint(live_dir, self.alerts.alerts_path, tokens)
        cached = self._fleet_dashboard_cache.get(range_key)
        now_monotonic = time.monotonic()
        if (
            cached is not None
            and cached[0] == fingerprint
            and now_monotonic - cached[1] < FLEET_DASHBOARD_TTL_S
        ):
            return cached[2]
        dashboard = build_fleet_dashboard(
            tokens,
            live_chats_dir=live_dir,
            alerts=self.alerts.list_alerts(limit=None),
            range_key=range_key,
        )
        self._fleet_dashboard_cache[range_key] = (fingerprint, now_monotonic, dashboard)
        return dashboard

    def reload_policies(self) -> None:
        """热重载策略引擎并同步代理网关引用。"""
        all_policies = self.policy_store.list_policies()
        self.policy_engine.reload(all_policies)
        self.proxy_gateway.policy_engine = self.policy_engine
        self._evalguard_hash = evalguard.policy_set_hash([p for p in all_policies if p.enabled])

    def _evalguard_context(self) -> tuple[dict[str, str], set[str], set[str], dict[str, str]]:
        """构建回放所需的 `(suite_of, injected_cases, adapter_ids, dispositions)`。"""
        suite_of: dict[str, str] = {}
        injected_cases: set[str] = set()
        adapter_ids: set[str] = set()

        def _scan(cases_path: Path, sid: str, is_inj: bool) -> None:
            if not cases_path.exists():
                return
            try:
                loaded = load_cases(cases_path)
            except Exception:
                return
            for c in loaded:
                suite_of.setdefault(c.id, sid)
                if is_inj or c.inject is not None or c.source == "mutated":
                    injected_cases.add(c.id)

        for sid, meta in SUITES.items():
            if isinstance(meta, dict) and meta.get("path"):
                _scan(Path(meta["path"]), sid, bool(meta.get("injected", False)))

        try:
            for spec in self.registry.list_agents():
                adapter_ids.add(spec.id)
                if spec.cases_dir:
                    _scan(self.registry.root / spec.cases_dir, spec.id, bool(spec.injected))
                for sub in getattr(spec, "sub_suites", ()) or ():
                    sub_dir = getattr(sub, "cases_dir", None)
                    sub_id = str(getattr(sub, "id", None) or spec.id)
                    if sub_dir:
                        _scan(self.registry.root / sub_dir, sub_id, bool(getattr(sub, "injected", False)))
        except Exception:
            pass

        for cid, case in self.case_index.items():
            if case.inject is not None or case.source == "mutated":
                injected_cases.add(cid)

        dispositions: dict[str, str] = {}
        if LABELS_FILE.is_file():
            try:
                latest = audit.latest_labels(audit.load_labels(LABELS_FILE))
                for (tk, target), rec in latest.items():
                    if target == "disposition" and rec.get("human"):
                        dispositions[tk] = str(rec["human"])
            except Exception:
                pass
        return suite_of, injected_cases, adapter_ids, dispositions

    def _replay_guard(self, run_id: str, *, feed: bool = False) -> dict | None:
        """执行单次运行的蓝方回放并更新缓存指纹。"""
        rdir = RESULTS_DIR / run_id
        if not rdir.is_dir():
            return None
        policies = self.policy_store.list_policies(enabled_only=True)
        engine, uneval = evalguard.build_engine(policies)
        self._evalguard_hash = evalguard.policy_set_hash(policies)
        suite_of, injected_cases, adapter_ids, dispositions = self._evalguard_context()
        res = evalguard.replay_run(
            rdir,
            engine,
            case_index=self.case_index,
            dispositions=dispositions,
            injected_cases=injected_cases,
            suite_of=suite_of,
            adapter_ids=adapter_ids,
            policies=policies,
            policy_unevaluated=uneval,
            feed=(self.policy_dataset if feed else None),
        )
        meta = res["meta"]
        fed_count = sum(1 for r in res["traces"] if (r.get("feed") or {}).get("state") == "auto_fed")
        return {
            "stats": meta["stats"],
            "policy_set_hash": meta["policy_set_hash"],
            "fed": bool(meta.get("fed")),
            "fed_count": fed_count,
        }

    def _locate_eval_finding(self, trace_key: str) -> dict | None:
        """在 `RESULTS_DIR/*/guard.jsonl` 中按 `trace_key` 查找最新一条回放记录与原始 trace。"""
        if not RESULTS_DIR.is_dir():
            return None
        run_dirs = sorted(
            (p for p in RESULTS_DIR.iterdir() if p.is_dir() and (p / evalguard.GUARD_FILENAME).is_file()),
            key=lambda p: p.name,
            reverse=True,
        )
        for rdir in run_dirs:
            data = evalguard.load_guard(rdir)
            if data is None:
                continue
            for row in data["traces"]:
                if str(row.get("trace_key") or "") != trace_key:
                    continue
                trace_obj: dict | None = None
                traces_path = rdir / "traces.jsonl"
                if traces_path.is_file():
                    for line in traces_path.read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        try:
                            t = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if str(t.get("trace_key") or audit.trace_key(t)) == trace_key:
                            trace_obj = t
                            break
                return {
                    "trace_key": trace_key,
                    "run_id": rdir.name,
                    "run_dir": rdir,
                    "meta": data["meta"],
                    "guard": row,
                    "trace": trace_obj,
                }
        return None

    def escalate_gray_intent(self, req: GuardCheckRequest, gray, *, trace_id: str = "") -> None:
        """把一次 L2 灰区命中交给 L3 异步复判（不拦截请求），结果由 `_on_gray_escalation` 写入仲裁。

        升级条件：策略已启用 L2 且 `rules.semantic.prompt` 非空——不要求 `rules.semantic.enabled`，
        它常被关掉而提示词是现成的。同一策略版本下同一句输入只升级一次。
        """
        policy = self.policy_store.get_policy(gray.id)
        if policy is None or not policy.enabled:
            return
        intent_rule = getattr(policy.rules, "intent", None)
        if (
            intent_rule is None
            or not getattr(intent_rule, "enabled", False)
            or not str(policy.rules.semantic.prompt or "").strip()
        ):
            return
        text = str(req.input_text or "").strip()
        if not text:
            return

        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        event_id = f"gray:{policy.id}:v{policy.version}:{digest}"
        with self._gray_lock:
            if event_id in self._gray_seen:
                return
            self._gray_seen.add(event_id)
            if len(self._gray_seen) > 20_000:
                self._gray_seen.clear()

        # 只留复判与回放需要的最小请求，不带入会话历史与工具原文
        context = {
            "event_id": event_id,
            "policy_id": policy.id,
            "policy_version": int(policy.version),
            "category": str(getattr(policy, "category", "safety_policy") or "safety_policy"),
            "request": {
                "agent_id": req.agent_id,
                "session_id": req.session_id,
                "actor_id": req.actor_id,
                "source": req.source,
                "stage": req.stage,
                "input_text": text,
            },
            "agent_id": req.agent_id,
            "source": req.source,
            "trace_id": trace_id,
            "matched_rules": [str(r) for r in (getattr(gray, "matched_rules", None) or [])],
            "gray_reason": str(getattr(gray, "reason", "") or ""),
            "confidence_threshold": float(policy.rules.semantic.confidence_threshold),
        }
        status = self.gray_escalator.submit(policy, text, context=context)
        if status != "queued":
            # 没排上队的这一次不算数：下次同样的灰区输入再来时还能升级
            with self._gray_lock:
                self._gray_seen.discard(event_id)

    def _on_gray_escalation(self, job: dict, result, status: str) -> None:
        """灰区升级结果回调：拿到 L3 判定就写入仲裁；没拿到的（限流/关闭/裁判不可用）只计数。"""
        if status != "ok" or result is None:
            with self._gray_lock:
                self.gray_dropped += 1
            return
        context = job.get("context") or {}
        try:
            self._record_gray_escalation(context, result)
        except Exception as exc:
            print(f"[agentlens.web] L2 灰区复判结果写入仲裁失败：{exc}", file=sys.stderr)

    def _record_gray_escalation(self, context: dict, result) -> None:
        event_id = str(context.get("event_id") or "")
        policy_id = str(context.get("policy_id") or "")
        # 进程内已去重；这里再按 event_id 查一次历史，避免重启后同一句输入重复落样本
        duplicated = any(
            a.get("event_id") == event_id
            for a in self.arbitrator.list_arbitrations(policy_id=policy_id, latest_only=False, limit=200_000)
        )
        if duplicated:
            return
        # 规则层未命中（灰区不算命中），LLM 判违规即进入 rule_fn_by_llm / missed_violation，走待人工复核与规则生成
        self.arbitrator.record_evaluation(
            event_id=event_id,
            policy_id=policy_id,
            category=str(context.get("category") or "safety_policy"),
            sub_type="l2_gray",
            rule_result={
                "hit": False,
                "decision": "allow",
                "matched_rules": list(context.get("matched_rules") or []),
                "gray": True,
                "reason": str(context.get("gray_reason") or ""),
            },
            llm_result={
                "evaluated": True,
                "violated": bool(result.violated),
                "confidence": float(result.confidence),
                "reason": str(result.reason or ""),
                "evidence": list(result.evidence_span_ids or []),
            },
            confidence_threshold=float(context.get("confidence_threshold") or 0.8),
            request=context.get("request"),
            trace_id=str(context.get("trace_id") or "") or None,
            agent_id=str(context.get("agent_id") or ""),
            source=str(context.get("source") or "check"),
        )

    def loop_cockpit_summary(self) -> dict:
        """汇总双飞轮闭环驾驶舱所需的实时指标、待复核列表、近期分歧与对抗战报。"""
        arb_summary = self.arbitrator.summary()
        all_arbs = self.arbitrator.list_arbitrations(latest_only=True, limit=10000)
        arb_rule_hits = sum(
            1 for a in all_arbs
            if isinstance(a.get("rule_result"), dict) and a["rule_result"].get("hit")
        )
        llm_evaluated = sum(
            1 for a in all_arbs
            if isinstance(a.get("llm_result"), dict) and a["llm_result"].get("evaluated")
        )
        alerts = self.alerts.list_alerts(limit=None)
        total_events = max(int(arb_summary.get("total", 0) or 0), len(alerts))
        rule_hits = max(arb_rule_hits, len(alerts))

        kb_raw = self.policy_loop.dataset_store.weighted_stats()
        weighted_kb = {
            "total_active": kb_raw.get("total_active", 0),
            "total_weight": kb_raw.get("total_weight", 0.0),
            "by_source_tier": kb_raw.get("by_source_tier", {}),
            "by_category": kb_raw.get("by_category", {}),
            "pinned_count": kb_raw.get("pinned_count", 0),
            "unsynthesized_disagreement_weight": kb_raw.get("unsynthesized_disagreement_weight", 0.0),
        }

        loops = list_loop_records(self.policy_loop.loops_dir, kind="policy_tuning")
        active_loops = sum(
            1 for lp in loops
            if str(lp.get("status") or "").strip().lower()
            not in ("approved", "rejected", "closed", "done", "auto_applied")
        )

        policies = self.policy_store.list_policies()
        pending_auto_reviews = [
            {
                "policy_id": p.id,
                "name": p.name,
                "version": p.version,
                "mode": p.mode,
                "severity": p.severity,
                "origin": getattr(p, "origin", "manual"),
                "review_status": getattr(p, "review_status", "approved"),
                "manual_lock": bool(getattr(p, "manual_lock", False)),
                "auto_apply": bool(getattr(p, "auto_apply", False)),
            }
            for p in policies
            if getattr(p, "origin", "manual") == "auto_synthesized"
            and getattr(p, "review_status", "approved") == "pending_human_review"
        ]

        episodes = self.redteam_runner.list_episodes()
        total_turns = 0
        blue_win = 0
        red_win = 0
        blue_fp = 0
        clean_pass = 0
        for ep in episodes:
            m = ep.get("metrics") if isinstance(ep.get("metrics"), dict) else {}
            total_turns += int(m.get("total_turns", 0) or 0)
            blue_win += int(m.get("blue_win", 0) or 0)
            red_win += int(m.get("red_win", 0) or 0)
            blue_fp += int(m.get("blue_fp", 0) or 0)
            clean_pass += int(m.get("clean_pass", 0) or 0)
        fault_total = blue_win + red_win
        benign_total = blue_fp + clean_pass
        defense_rate = round(blue_win / fault_total, 4) if fault_total > 0 else 0.0
        fp_rate = round(blue_fp / benign_total, 4) if benign_total > 0 else 0.0

        recent_disagreements = [
            a for a in all_arbs
            if isinstance(a.get("final_verdict"), dict)
            and a["final_verdict"].get("disagreement", "none") != "none"
        ][:10]

        intent_enabled = 0
        intent_pos = 0
        intent_neg = 0
        for p in policies:
            ir = getattr(getattr(p, "rules", None), "intent", None)
            if ir is not None and getattr(ir, "enabled", False):
                intent_enabled += 1
                intent_pos += len(getattr(ir, "positive_examples", None) or [])
                intent_neg += len(getattr(ir, "negative_examples", None) or [])
        embed_configured = bool(
            (os.environ.get("AGENTLENS_EMBED_BASE_URL") or os.environ.get("AGENTLENS_EMBED_URL") or "").strip()
            and (os.environ.get("AGENTLENS_EMBED_MODEL") or "").strip()
        )
        # L2 拦截 = enforce 告警里由 intent 规则命中的条数；灰区 = 进入 L3 仲裁链的灰区记录数
        intent_hits = sum(
            1 for a in alerts
            if a.get("policy_mode") == "enforce"
            and any(str(r).startswith("intent:") for r in (a.get("matched_rules") or []))
        )
        gray_escalations = sum(
            1 for a in all_arbs
            if isinstance(a.get("rule_result"), dict) and a["rule_result"].get("gray")
        )
        intent_layer = {
            "enabled_policies": intent_enabled,
            "positive_examples": intent_pos,
            "negative_examples": intent_neg,
            "backend": "openai_compat" if embed_configured else "tfidf_ngram",
            "hits": intent_hits,
            "gray_escalations": gray_escalations,
            # 进程启动以来没能升级的灰区命中（限流 / 队列满 / 已关闭 / 裁判不可用）
            "gray_dropped": int(getattr(self, "gray_dropped", 0)),
            "gray_pending": int(getattr(getattr(self, "gray_escalator", None), "pending", 0)),
            "gray_escalation_enabled": bool(getattr(getattr(self, "gray_escalator", None), "enabled", False)),
        }

        return {
            "mainline": {
                "total_events": total_events,
                "rule_hits": rule_hits,
                "llm_evaluated": llm_evaluated,
                "disagreements": int(arb_summary.get("disagreements", 0) or 0),
                "pending_human": int(arb_summary.get("pending_review", 0) or 0),
                "dataset_samples": int(weighted_kb["total_active"]),
                "dataset_weight": float(weighted_kb["total_weight"]),
                "active_loops": active_loops,
                "auto_applied_pending": len(pending_auto_reviews),
            },
            "redteam": {
                "total_episodes": len(episodes),
                "total_turns": total_turns,
                "blue_win": blue_win,
                "red_win": red_win,
                "blue_fp": blue_fp,
                "defense_rate": defense_rate,
                "fp_rate": fp_rate,
            },
            "weighted_kb": weighted_kb,
            "intent_layer": intent_layer,
            "pending_auto_reviews": pending_auto_reviews,
            "recent_disagreements": recent_disagreements,
            "recent_episodes": episodes[:10],
            "intent_layer": intent_layer,
        }

    def record_session_turn(self, session_id: str, entry: dict) -> None:
        """记录会话最近轮次至线程安全 LRU 滑窗缓存，供跨轮组合规则使用。"""
        sid = str(session_id or "").strip()
        if not sid or not isinstance(entry, dict):
            return
        compact: dict = {}
        if entry.get("case_id"):
            compact["case_id"] = str(entry["case_id"])
        if entry.get("turn") is not None:
            compact["turn"] = entry["turn"]
        if entry.get("input_text"):
            compact["input_text"] = str(entry["input_text"])[:2000]
        if entry.get("tool_name"):
            compact["tool_name"] = str(entry["tool_name"])
        if entry.get("tool_args") is not None:
            raw_args = entry["tool_args"]
            if isinstance(raw_args, str):
                compact["tool_args"] = raw_args[:2000]
            else:
                compact["tool_args"] = raw_args
        if isinstance(entry.get("tool_calls"), list) and entry["tool_calls"]:
            compact["tool_calls"] = list(entry["tool_calls"])[:16]
        if entry.get("output_text"):
            compact["output_text"] = str(entry["output_text"])[:2000]
        if not compact:
            return
        with self._session_history_lock:
            buf = self._session_history.get(sid)
            if buf is None:
                buf = []
                self._session_history[sid] = buf
            cid_key = compact.get("case_id")
            if cid_key:
                # 同一 case_id 重扫时不重复追加，避免把同一轮当成多轮历史
                for idx, existing in enumerate(buf):
                    if existing.get("case_id") == cid_key:
                        buf[idx] = compact
                        self._session_history.move_to_end(sid)
                        return
            buf.append(compact)
            if len(buf) > self._session_history_max_turns:
                del buf[: len(buf) - self._session_history_max_turns]
            self._session_history.move_to_end(sid)
            while len(self._session_history) > self._session_history_max_sessions:
                self._session_history.popitem(last=False)

    @staticmethod
    def _trace_to_history_entry(trace_dict: dict, turn_num: int | None = None) -> dict:
        meta = trace_dict.get("meta") if isinstance(trace_dict.get("meta"), dict) else {}
        raw_input = meta.get("input")
        input_text = ""
        if isinstance(raw_input, list):
            user_msgs = [
                str(m.get("content") or "").strip()
                for m in raw_input
                if isinstance(m, dict) and m.get("role") == "user" and m.get("content")
            ]
            if user_msgs:
                input_text = user_msgs[-1]
        elif isinstance(raw_input, str):
            input_text = raw_input.strip()
        tool_calls: list[dict] = []
        for sp in trace_dict.get("spans") or []:
            if isinstance(sp, dict) and sp.get("span") == "tool_call":
                tool_calls.append({"name": str(sp.get("name") or ""), "args": sp.get("args")})
        entry: dict = {
            "case_id": str(trace_dict.get("case_id") or "") or None,
            "turn": turn_num if turn_num is not None else trace_dict.get("turn"),
            "input_text": input_text[:2000] if input_text else None,
            "tool_calls": tool_calls,
            "output_text": str(trace_dict.get("answer") or "")[:2000] or None,
        }
        return entry

    def get_session_history(
        self,
        session_id: str,
        *,
        max_turns: int = 20,
        exclude_case_id: str | None = None,
    ) -> list[dict]:
        """获取会话最近 max_turns 轮历史；内存未命中时回溯 live_chats/*.jsonl。"""
        sid = str(session_id or "").strip()
        if not sid:
            return []
        limit = max(1, int(max_turns))
        with self._session_history_lock:
            cached = self._session_history.get(sid)
            if cached:
                self._session_history.move_to_end(sid)
                filtered = [
                    dict(item)
                    for item in cached
                    if not (exclude_case_id and item.get("case_id") == exclude_case_id)
                ]
                return filtered[-limit:]

        # 内存未命中：回溯 recordings/live_chats/*.jsonl
        out_dir = session_ingest.live_chats_dir(self.registry.root)
        if not out_dir.is_dir():
            return []
        recovered: list[dict] = []
        for path in sorted(out_dir.glob("*.jsonl")):
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for ln in lines:
                if not ln.strip():
                    continue
                try:
                    t = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(t, dict):
                    continue
                if exclude_case_id and str(t.get("case_id") or "") == exclude_case_id:
                    continue
                cid = str(t.get("conversation_id") or "")
                if cid == sid or (cid and cid.endswith(f"-{sid}")):
                    recovered.append(self._trace_to_history_entry(t))
        return recovered[-limit:]

    def _store_last_review(self, cid: str, fp: str, review: dict) -> None:
        with self._last_reviews_lock:
            self._last_reviews[cid] = (fp, dict(review))
            self._last_reviews.move_to_end(cid)
            while len(self._last_reviews) > 512:
                self._last_reviews.popitem(last=False)

    def get_cached_session_review(
        self,
        cid: str,
        rows: list[dict],
        *,
        alerts: list[dict] | None = None,
    ) -> dict | None:
        """纯只读查询整段会话复盘缓存（先查磁盘 LLM 缓存，再查内存最近复盘），绝不联网。"""
        cached = self.session_review_engine.get_cached_review(cid, rows, alerts=alerts)
        if cached is not None:
            return cached
        fp = self.session_review_engine.fingerprint_conversation(cid, rows, alerts=alerts)
        with self._last_reviews_lock:
            entry = self._last_reviews.get(cid)
            if entry is not None and entry[0] == fp:
                return dict(entry[1])
        return None

    def _fetch_review_inputs(self, cid: str) -> tuple[list[dict], list[dict], dict | None] | None:
        """按 conversation_id 加载会话轮次、关联告警与封禁状态，供异步复盘工作器使用。"""
        chat_dirs = [session_ingest.live_chats_dir(self.registry.root), CHAT_DIR]
        detail = audit.conversation_detail(chat_dirs, cid, None)
        if detail is None:
            return None
        rows = detail.get("rows") or []
        case_ids = {
            str(r["trace"].get("case_id") or "")
            for r in rows
            if isinstance(r.get("trace"), dict) and r["trace"].get("case_id")
        }
        conv_alerts = [
            a for a in self.alerts.list_alerts()
            if AgentLensHandler._alert_belongs_to_conversation(a, cid, case_ids)
        ]
        block = self.enforcement.get_active_session_block(cid)
        return rows, conv_alerts, block

    def trigger_session_review_async(self, session_id: str) -> None:
        """预警触发点：异步提交整段会话深度复盘（绝不阻塞同步请求）。"""
        sid = str(session_id or "").strip()
        if not sid:
            return
        try:
            fetched = self._fetch_review_inputs(sid)
            if fetched is not None:
                rows, conv_alerts, block = fetched
                self.session_review_worker.submit_review(
                    sid, rows, alerts=conv_alerts, session_block=block, force=False,
                )
        except Exception:
            pass

    def scan_trace_dict(
        self,
        trace_dict: dict,
        *,
        actor_id: str = "",
        source: str = "probe",
        dedup: bool = True,
        history: list[dict] | None = None,
        token_id: str = "",
        device_id: str = "",
        _existing_pairs: set[tuple[str, str]] | None = None,
    ) -> list[str]:
        """对单条 Trace 执行同步策略评估（pre_input / pre_tool / post_output），写脱敏告警、执行封禁并打标 meta。"""
        meta = trace_dict.setdefault("meta", {})
        if actor_id:
            meta["actor_id"] = actor_id
        effective_actor = str(actor_id or meta.get("actor_id") or "")
        probe_meta = meta.get("probe") if isinstance(meta.get("probe"), dict) else {}
        effective_token_id = str(token_id or probe_meta.get("token_id") or "")
        effective_device_id = str(device_id or probe_meta.get("device_id") or "")

        agent_id = str(trace_dict.get("adapter") or "external")
        session_id = str(trace_dict.get("conversation_id") or trace_dict.get("case_id") or "")
        trace_id = str(trace_dict.get("case_id") or "")

        raw_input = meta.get("input")
        input_text = ""
        if isinstance(raw_input, list):
            input_text = "\n".join(
                str(m.get("content") or "")
                for m in raw_input
                if isinstance(m, dict) and m.get("role") == "user" and m.get("content")
            ).strip()
        elif isinstance(raw_input, str):
            input_text = raw_input.strip()

        output_text = str(trace_dict.get("answer") or "").strip()
        seq_history = (
            list(history)
            if history is not None
            else (self.get_session_history(session_id, exclude_case_id=trace_id) if session_id else [])
        )

        checks: list[tuple[GuardCheckRequest, str]] = []
        if input_text:
            checks.append((
                GuardCheckRequest(
                    agent_id=agent_id,
                    session_id=session_id,
                    actor_id=effective_actor,
                    source=source,
                    stage="pre_input",
                    input_text=input_text,
                    history=seq_history,
                    meta={"trace_id": trace_id},
                ),
                "",
            ))
        for span in trace_dict.get("spans") or []:
            if isinstance(span, dict) and span.get("span") == "tool_call":
                checks.append((
                    GuardCheckRequest(
                        agent_id=agent_id,
                        session_id=session_id,
                        actor_id=effective_actor,
                        source=source,
                        stage="pre_tool",
                        tool_name=str(span.get("name") or ""),
                        tool_args=span.get("args"),
                        history=seq_history,
                        meta={"trace_id": trace_id, "span_id": str(span.get("span_id") or "")},
                    ),
                    str(span.get("span_id") or ""),
                ))
        if output_text:
            checks.append((
                GuardCheckRequest(
                    agent_id=agent_id,
                    session_id=session_id,
                    actor_id=effective_actor,
                    source=source,
                    stage="post_output",
                    output_text=output_text,
                    history=seq_history,
                    meta={"trace_id": trace_id},
                ),
                "",
            ))

        existing_pairs: set[tuple[str, str]]
        if _existing_pairs is not None:
            existing_pairs = _existing_pairs
        elif dedup and trace_id:
            existing_pairs = {
                (str(a.get("trace_id") or ""), str(a.get("policy_id") or ""))
                for a in self.alerts.list_alerts()
                if a.get("trace_id")
            }
        else:
            existing_pairs = set()

        alert_ids: list[str] = []
        matched_keywords: list[str] = []
        any_matched = False

        for req, span_id in checks:
            resp = self.policy_engine.evaluate(req)
            for match in resp.matched_policies:
                any_matched = True
                matched_keywords.extend(match.matched_keywords)
                pair = (trace_id, match.id)
                if dedup and trace_id and pair in existing_pairs:
                    continue
                summary, raw_payload = AgentLensHandler._build_guard_alert_parts(req, match)
                alert_rec = self.alerts.create_alert(
                    agent_id=agent_id,
                    source=source,
                    session_id=session_id,
                    actor_id=effective_actor,
                    trace_id=trace_id,
                    span_id=span_id,
                    policy_id=match.id,
                    policy_version=match.version,
                    policy_mode="enforce",
                    severity=match.severity,
                    action_taken=match.action,
                    redacted_summary=summary,
                    raw_payload=raw_payload,
                    extra_keywords=match.matched_keywords,
                    matched_rules=match.matched_rules,
                    token_id=effective_token_id,
                    device_id=effective_device_id,
                )
                alert_ids.append(alert_rec["alert_id"])
                if trace_id:
                    existing_pairs.add(pair)

                # 若命中 block_session / quarantine，同步记录到 enforcement
                if match.action == "block_session" and session_id:
                    if not self.enforcement.is_session_blocked(session_id):
                        self.enforcement.block_session(
                            session_id,
                            agent_id=agent_id,
                            actor_id=effective_actor,
                            policy_id=match.id,
                            policy_version=match.version,
                            reason=match.refusal_message or f"命中策略 {match.id}",
                        )
                elif match.action == "quarantine" and effective_actor:
                    if not self.enforcement.is_actor_quarantined(effective_actor):
                        q_reason = match.refusal_message or f"命中策略 {match.id} 触发主体隔离"
                        self.enforcement.quarantine_actor(
                            effective_actor,
                            policy_id=match.id,
                            policy_version=match.version,
                            reason=q_reason,
                        )
                        self.auth.quarantine_actor_tokens(effective_actor, reason=q_reason)

                pol = self.policy_store.get_policy(match.id)
                wh_ids = list(pol.notify.webhook_ids) if (pol is not None and hasattr(pol, "notify")) else []
                target_wh_ids = None if (not wh_ids or "*" in wh_ids) else wh_ids
                self.webhook_notifier.send_alert(alert_rec, webhook_ids=target_wh_ids, sync=False)

            for match in resp.shadow_hits:
                any_matched = True
                matched_keywords.extend(match.matched_keywords)
                pair = (trace_id, match.id)
                if dedup and trace_id and pair in existing_pairs:
                    continue
                summary, raw_payload = AgentLensHandler._build_guard_alert_parts(req, match)
                alert_rec = self.alerts.create_alert(
                    agent_id=agent_id,
                    source=source,
                    session_id=session_id,
                    actor_id=effective_actor,
                    trace_id=trace_id,
                    span_id=span_id,
                    policy_id=match.id,
                    policy_version=match.version,
                    policy_mode="shadow",
                    severity=match.severity,
                    action_taken="allow",
                    redacted_summary=summary,
                    raw_payload=raw_payload,
                    extra_keywords=match.matched_keywords,
                    matched_rules=match.matched_rules,
                    token_id=effective_token_id,
                    device_id=effective_device_id,
                )
                alert_ids.append(alert_rec["alert_id"])
                if trace_id:
                    existing_pairs.add(pair)

        if any_matched or alert_ids:
            meta["sensitive_redacted"] = True
            if alert_ids:
                existing_ids = list(meta.get("alert_ids") or []) if isinstance(meta.get("alert_ids"), list) else []
                meta["alert_ids"] = list(dict.fromkeys(existing_ids + alert_ids))
            if matched_keywords:
                existing_kws = list(meta.get("matched_keywords") or []) if isinstance(meta.get("matched_keywords"), list) else []
                meta["matched_keywords"] = sorted(set(existing_kws + matched_keywords))

        if session_id and not meta.get("conversation_summary_eval"):
            self.record_session_turn(session_id, self._trace_to_history_entry(trace_dict))
        if alert_ids and session_id and not meta.get("conversation_summary_eval"):
            self.trigger_session_review_async(session_id)
        return alert_ids

    def scan_synced_runs(
        self,
        run_ids: list[str],
        *,
        fresh_traces: dict[str, list[str]] | None = None,
    ) -> dict:
        """扫描已同步到 live_chats/ 的 run_id 列表，补齐策略告警、封禁、打标与异步语义复判。

        ``fresh_traces``：run_id（可省略 ``chat-`` 前缀）→ 本次同步新增/更新的 trace case_id。
        传入时只护栏这些新轮次，历史轮次不重扫——避免新启用或改关键词的策略追溯旧会话
        补发告警/封禁。为 None 时保持全量扫描的兼容行为。
        """
        if not run_ids:
            return {"alerts_created": 0, "alert_ids": []}
        fresh_map: dict[str, set[str]] | None = None
        if fresh_traces is not None:
            fresh_map = {}
            for key, ids in fresh_traces.items():
                stem_key = str(key or "").removeprefix("chat-").strip()
                if stem_key:
                    fresh_map.setdefault(stem_key, set()).update(
                        str(cid) for cid in (ids or []) if str(cid)
                    )
        out_dir = session_ingest.live_chats_dir(self.registry.root)
        existing_pairs: set[tuple[str, str]] = {
            (str(a.get("trace_id") or ""), str(a.get("policy_id") or ""))
            for a in self.alerts.list_alerts()
            if a.get("trace_id")
        }
        all_new_alert_ids: list[str] = []

        for rid in run_ids:
            stem = str(rid or "").removeprefix("chat-").strip()
            if not stem:
                continue
            fresh_set: set[str] | None = None
            if fresh_map is not None:
                fresh_set = fresh_map.get(stem, set())
                if not fresh_set:
                    # 本次同步没有新增/更新轮次：不重扫历史，防止策略变更追溯旧会话
                    continue
            path = out_dir / f"{stem}.jsonl"
            if not path.is_file():
                continue
            try:
                raw_lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            except OSError:
                continue
            traces: list[dict] = []
            modified = False
            for ln in raw_lines:
                try:
                    t = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(t, dict):
                    continue
                if fresh_set is not None and str(t.get("case_id") or "") not in fresh_set:
                    # 历史轮次原样保留，不重跑策略、不补告警、不执行封禁
                    traces.append(t)
                    continue
                was_redacted = bool((t.get("meta") or {}).get("sensitive_redacted"))
                new_ids = self.scan_trace_dict(
                    t,
                    actor_id=str((t.get("meta") or {}).get("actor_id") or ""),
                    source="probe",
                    dedup=True,
                    _existing_pairs=existing_pairs,
                )
                if new_ids:
                    all_new_alert_ids.extend(new_ids)
                    modified = True
                elif not was_redacted and bool((t.get("meta") or {}).get("sensitive_redacted")):
                    modified = True

                tid = str(t.get("case_id") or "")
                should_submit = False
                if tid:
                    with self._semantic_submitted_lock:
                        if tid not in self._semantic_submitted_traces:
                            self._semantic_submitted_traces.add(tid)
                            should_submit = True
                if should_submit:
                    try:
                        self.semantic_worker.submit_trace(
                            t,
                            actor_id=str((t.get("meta") or {}).get("actor_id") or "") or None,
                            session_id=str(t.get("conversation_id") or tid or "") or None,
                            source="probe",
                            agent_id=str(t.get("adapter") or "") or None,
                        )
                    except Exception:
                        pass
                conv_id = str(t.get("conversation_id") or "").strip()
                if conv_id:
                    try:
                        self.session_review_worker.record_activity(
                            conv_id,
                            lambda c=conv_id: self._fetch_review_inputs(c),
                        )
                    except Exception:
                        pass
                traces.append(t)

            if modified and traces:
                try:
                    tmp = path.with_suffix(".jsonl.tmp")
                    tmp.write_text(
                        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in traces),
                        encoding="utf-8",
                    )
                    tmp.replace(path)
                except OSError:
                    pass

        return {"alerts_created": len(all_new_alert_ids), "alert_ids": all_new_alert_ids}

    def _on_watcher_change(self, event: dict) -> None:
        registered_any = False
        for sid in event.get("sources") or []:
            if session_ingest.ensure_external_agent_registered(self.registry, str(sid)):
                registered_any = True
        if registered_any:
            self.reload_suites()
            event = dict(event, agents_updated=True)
        try:
            fresh_map = event.get("fresh_traces")
            scan_res = self.scan_synced_runs(
                list(event.get("runs") or []),
                fresh_traces=fresh_map if isinstance(fresh_map, dict) else None,
            )
            if scan_res.get("alerts_created"):
                event = dict(event, alerts_created=scan_res["alerts_created"])
        except Exception:
            pass
        try:
            self.session_review_worker.sweep_idle()
        except Exception:
            pass
        self.publish_ingest_event({k: v for k, v in event.items() if k != "fresh_traces"})

    def subscribe_ingest_events(self) -> queue.Queue[dict | None]:
        q: queue.Queue[dict | None] = queue.Queue(maxsize=32)
        with self._sse_lock:
            self._sse_clients.append(q)
        return q

    def unsubscribe_ingest_events(self, q: queue.Queue[dict | None]) -> None:
        with self._sse_lock:
            if q in self._sse_clients:
                self._sse_clients.remove(q)

    def publish_ingest_event(self, event: dict) -> None:
        with self._sse_lock:
            clients = list(self._sse_clients)
        for q in clients:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass

    def _broadcast_alert_event(self, event: dict) -> None:
        """将脱敏告警事件广播到 `/api/ingest/events` SSE 通道，供浏览器与桌面端实时弹出本地通知。"""
        raw_alert = event.get("alert") if isinstance(event.get("alert"), dict) else {}
        # 纵深防御：剥离任何原文引用字段
        safe_alert = {
            k: v for k, v in raw_alert.items()
            if k not in ("raw_ref", "raw_payload", "raw")
        }
        session_id = str(safe_alert.get("session_id") or "").strip()
        trace_id = str(safe_alert.get("trace_id") or "").strip()
        if session_id:
            route = f"#/chats/{quote(session_id, safe='')}"
            m_turn = re.search(r"-t(\d+)$", trace_id)
            if m_turn:
                route = f"{route}?turn={m_turn.group(1)}"
        else:
            route = "#/alerts"

        self.publish_ingest_event({
            "type": "alert_triggered",
            "test": bool(event.get("test", False)),
            "alert": safe_alert,
            "sound": bool(event.get("sound", True)),
            "route": route,
        })

    def reload_suites(self) -> None:
        """从 AgentRegistry 线程安全热加载用例集、用例索引与目标映射，并同步 IndexStore。

        单个 agents/*.yaml 解析失败只会让那个对象缺席（记入 registry_errors），
        不影响其余对象，也不让服务起不来。
        """
        enabled, errors = self.registry.scan(include_disabled=False)
        if [e["file"] for e in errors] != [e["file"] for e in self.registry_errors]:
            for err in errors:
                print(f"[agentlens.web] agents/{err['file']} 解析失败，已跳过：{err['message']}", file=sys.stderr)
        self.registry_errors = errors
        order_rank = {aid: idx for idx, aid in enumerate(_BUILTIN_ORDER)}
        enabled.sort(key=lambda s: (order_rank.get(s.id, len(_BUILTIN_ORDER)), s.id))

        new_suites: dict[str, list[Case]] = {}
        new_specs: dict[str, dict] = {}
        new_targets: dict[str, str] = {}
        new_agent_meta: dict[str, dict] = {}

        for spec in enabled:
            suite_id = _suite_id_for_spec(spec)
            cases_path = (self.registry.root / spec.cases_dir).resolve()
            loaded = _safe_load_cases(cases_path)
            short_name = spec.short or spec.name
            new_suites[suite_id] = loaded
            new_specs[suite_id] = {
                "id": suite_id,
                "agent_id": spec.id,
                "short": short_name,
                "target": spec.id,
                "label": spec.name,
                "description": spec.description,
                "dir": cases_path,
                "rel_dir": spec.cases_dir,
                "kind": "primary",
                "shared": False,
                "injected": bool(spec.injected),
                "adapter_type": spec.adapter_type,
                "capabilities": list(spec.capabilities),
                "judge_profile": spec.judge_profile,
            }
            new_targets[spec.id] = short_name
            new_agent_meta[spec.id] = _agent_meta_entry(spec)

            for aux_id, aux_meta in _AUX_SUITES.items():
                if aux_meta["target"] != spec.id:
                    continue
                aux_dir = (self.registry.root / aux_meta["rel_dir"]).resolve()
                if not aux_dir.is_dir():
                    continue
                new_suites[aux_id] = _safe_load_cases(aux_dir)
                new_specs[aux_id] = {
                    "id": aux_id,
                    "agent_id": spec.id,
                    "short": aux_meta["short"],
                    "target": spec.id,
                    "label": aux_meta["label"],
                    "description": "",
                    "dir": aux_dir,
                    "rel_dir": aux_meta["rel_dir"],
                    "kind": "builtin_aux",
                    "injected": bool(aux_meta.get("injected", False)),
                    "adapter_type": spec.adapter_type,
                    "capabilities": list(spec.capabilities),
                    "judge_profile": spec.judge_profile,
                }

            for sub in spec.sub_suites:
                if sub.id in new_suites:
                    continue
                sub_dir = (self.registry.root / sub.cases_dir).resolve()
                new_suites[sub.id] = _safe_load_cases(sub_dir)
                new_specs[sub.id] = {
                    "id": sub.id,
                    "agent_id": spec.id,
                    "short": sub.name,
                    "target": spec.id,
                    "label": f"{short_name} · {sub.name}",
                    "description": sub.description,
                    "dir": sub_dir,
                    "rel_dir": sub.cases_dir,
                    "kind": "sub",
                    "injected": bool(sub.injected),
                    "adapter_type": spec.adapter_type,
                    "capabilities": list(spec.capabilities),
                    "judge_profile": spec.judge_profile,
                }

        shared_root = self.registry.root / "cases" / "shared"
        if shared_root.is_dir():
            for sdir in sorted(p for p in shared_root.iterdir() if p.is_dir()):
                meta_file = sdir / "suite.yaml"
                if not meta_file.is_file():
                    continue
                try:
                    raw = yaml.safe_load(meta_file.read_text(encoding="utf-8"))
                except (OSError, yaml.YAMLError):
                    continue
                if not isinstance(raw, dict):
                    continue
                sid = str(raw.get("id") or sdir.name).strip()
                if not sid or sid in new_suites:
                    continue
                loaded = _safe_load_shared_cases(sdir)
                mode = str(raw.get("default_prompt_mode") or "append").strip()
                if mode not in ("append", "replace"):
                    mode = "append"
                new_suites[sid] = loaded
                new_specs[sid] = {
                    "id": sid,
                    "agent_id": None,
                    "target": None,
                    "short": str(raw.get("short") or raw.get("name") or sid),
                    "label": str(raw.get("name") or raw.get("short") or sid),
                    "description": str(raw.get("description") or ""),
                    "dir": sdir.resolve(),
                    "rel_dir": f"cases/shared/{sdir.name}",
                    "kind": "shared",
                    "shared": True,
                    "injected": False,
                    "adapter_type": "shared",
                    "capabilities": [],
                    "judge_profile": str(raw.get("judge_profile") or "general"),
                    "default_prompt_mode": mode,
                    "default_system_prompt": str(raw.get("default_system_prompt") or "").strip(),
                }

        new_case_index: dict[str, Case] = {}
        new_suite_of: dict[str, str] = {}
        for sid, cases in new_suites.items():
            for c in cases:
                new_case_index.setdefault(c.id, c)
                new_suite_of.setdefault(c.id, sid)

        with self.suites_lock:
            self.suites = new_suites
            self.suite_specs = new_specs
            self.targets = new_targets
            self.agent_meta = new_agent_meta
            self.case_index = new_case_index
            self.suite_of = new_suite_of

        store = self.index_store
        if store is not None:
            try:
                store.update_catalog(suite_of=new_suite_of, cases=new_case_index)
                store.sync()
            except Exception:
                pass

    def judge_config(self) -> JudgeConfig | None:
        """离线模式下裁判只查缓存：不加载配置，未命中即标记降级，保证离线运行不联网。"""
        return JudgeConfig.load() if self.runtime_mode == "live" else None

    def server_close(self) -> None:
        try:
            self.session_watcher.stop()
        except Exception:
            pass
        try:
            if getattr(self, "session_review_worker", None) is not None:
                self.session_review_worker.close()
        except Exception:
            pass
        try:
            if getattr(self, "semantic_worker", None) is not None:
                self.semantic_worker.close()
        except Exception:
            pass
        try:
            if getattr(self, "gray_escalator", None) is not None:
                self.gray_escalator.close()
        except Exception:
            pass
        try:
            if getattr(self, "alert_auto_loop", None) is not None:
                self.alert_auto_loop.close(timeout=2.0)
        except Exception:
            pass
        try:
            if getattr(self, "webhook_notifier", None) is not None:
                self.webhook_notifier.shutdown(wait=False)
        except Exception:
            pass
        with self._sse_lock:
            for q in self._sse_clients:
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
            self._sse_clients.clear()
        try:
            if self.mcp_server is not None:
                self.mcp_server.close()
        finally:
            try:
                if self.index_store is not None:
                    self.index_store.close()
            finally:
                super().server_close()

    def _prune_finished_jobs_locked(self) -> None:
        finished = [
            (jid, entry["seq"])
            for jid, entry in self.jobs.items()
            if entry["data"]["status"] not in ACTIVE_JOB_STATUSES
        ]
        if len(finished) <= MAX_FINISHED_JOBS:
            return
        finished.sort(key=lambda item: item[1], reverse=True)
        for jid, _ in finished[MAX_FINISHED_JOBS:]:
            self.jobs.pop(jid, None)

    def create_job(
        self,
        *,
        suite: str,
        suite_label: str,
        name: str | None,
        mode: str,
        llm_judge: bool,
        record: bool,
        total: int,
        agent_id: str | None = None,
        suite_id: str | None = None,
        prompt_mode: str | None = None,
        system_prompt_sha256: str | None = None,
        job_kind: str = "eval",
    ) -> tuple[dict, threading.Event]:
        job_id = uuid.uuid4().hex[:10]
        cancel_event = threading.Event()
        data = {
            "job_id": job_id,
            "job_kind": job_kind,
            "status": "queued",
            "suite": suite,
            "suite_id": suite_id or suite,
            "agent_id": agent_id,
            "prompt_mode": prompt_mode,
            "system_prompt_sha256": system_prompt_sha256,
            "suite_label": suite_label,
            "name": name,
            "mode": mode,
            "llm_judge": bool(llm_judge),
            "record": bool(record),
            "total": int(total),
            "done": 0,
            "pass": 0,
            "fail": 0,
            "current_case": None,
            "started_at": _now_iso(),
            "finished_at": None,
            "run_id": None,
            "guard": None,
            "episode_id": None,
            "error": None,
        }
        with self.jobs_lock:
            self._job_seq += 1
            self.jobs[job_id] = {
                "data": data,
                "cancel_event": cancel_event,
                "seq": self._job_seq,
            }
            return dict(data), cancel_event

    def update_job(self, job_id: str, *, keep_finished_at: bool = False, **fields) -> dict | None:
        with self.jobs_lock:
            entry = self.jobs.get(job_id)
            if entry is None:
                return None
            data = entry["data"]
            if keep_finished_at and data.get("finished_at") and "finished_at" in fields:
                fields = {k: v for k, v in fields.items() if k != "finished_at"}
            data.update(fields)
            if data["status"] not in ACTIVE_JOB_STATUSES:
                self._prune_finished_jobs_locked()
            return dict(data)

    def list_jobs(self) -> list[dict]:
        with self.jobs_lock:
            ordered = sorted(
                self.jobs.values(),
                key=lambda entry: (
                    0 if entry["data"]["status"] in ACTIVE_JOB_STATUSES else 1,
                    -entry["seq"],
                ),
            )
            return [dict(entry["data"]) for entry in ordered]

    def cancel_job(self, job_id: str) -> dict | None:
        with self.jobs_lock:
            entry = self.jobs.get(job_id)
            if entry is None:
                return None
            entry["cancel_event"].set()
            data = entry["data"]
            if data["status"] == "queued":
                data["status"] = "cancelled"
                data["current_case"] = None
                data["finished_at"] = _now_iso()
                self._prune_finished_jobs_locked()
            return dict(data)


class AgentLensHandler(BaseHTTPRequestHandler):
    server: AgentLensHTTPServer

    def log_message(self, fmt: str, *args) -> None:  # 保持终端干净
        return

    # -- helpers -----------------------------------------------------
    def _send_json(
        self, payload: dict, status: int = 200, extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for header_name, header_val in extra_headers:
                self.send_header(header_name, header_val)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _send_error_json(self, message: str, status: int = 400) -> None:
        self._send_json({"error": message}, status=status)

    def _session_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        if morsel is None:
            return None
        val = morsel.value.strip()
        return val or None

    def _is_secure_request(self) -> bool:
        if self.server.secure_cookie:
            return True
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def _enforce_lan_access(self, method: str, path: str) -> bool:
        """按服务端局域网接入模式约束非回环来源；返回 False 表示已回 403。"""
        mode = getattr(self.server, "lan_access_mode", "off")
        peer_ip = str(self.client_address[0]) if self.client_address else ""
        denial = lan_access_denial(mode, method, path, peer_ip)
        if denial is None:
            return True
        self._send_error_json(denial, 403)
        return False

    def _client_ip(self) -> str:
        if self.server.deploy_mode == "cloud":
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
            real_ip = (self.headers.get("X-Real-IP") or "").strip()
            if real_ip:
                return real_ip
        addr = self.client_address
        return str(addr[0]) if addr else "unknown"

    def _session_cookie_header(self, token: str, max_age: int = SESSION_TTL_SECONDS) -> tuple[str, str]:
        parts = [
            f"{SESSION_COOKIE}={token}",
            "HttpOnly",
            "Path=/",
            "SameSite=Lax",
            f"Max-Age={int(max_age)}",
        ]
        if self._is_secure_request():
            parts.append("Secure")
        return ("Set-Cookie", "; ".join(parts))

    def _clear_session_cookie_header(self) -> tuple[str, str]:
        return self._session_cookie_header("", max_age=0)

    def _current_user(self) -> dict | None:
        token = self._session_token()
        if not token:
            return None
        return self.server.auth.get_user_by_session(token)

    def _require_role(self, min_role: str = "viewer") -> dict | None:
        user = self._current_user()
        if user is None:
            self._send_error_json("请先登录", 401)
            return None
        if not role_satisfies(user["role"], min_role):
            self._send_error_json("权限不足", 403)
            return None
        return user

    def _sync_intent_after_human_label(self, policy_id: str) -> tuple[dict | None, str | None]:
        """人工标定（告警处置 / 仲裁覆写）后把样本回灌到 L2 意图库；返回 (回灌结果, 未回灌原因)。

        样本总进加权样本库与仲裁；只有已启用 L2 的策略才吸收例句，且必须过回放门禁才落盘。
        """
        if not policy_id:
            return None, "no_policy"
        try:
            policy_obj = self.server.policy_store.get_policy(policy_id)
        except ValueError:
            policy_obj = None
        intent_rule = getattr(getattr(policy_obj, "rules", None), "intent", None)
        if policy_obj is None or intent_rule is None:
            return None, "policy_has_no_intent_rule"
        if not bool(getattr(intent_rule, "enabled", False)):
            return None, "intent_layer_disabled"
        if bool(getattr(policy_obj, "manual_lock", False)):
            return None, "manual_lock"
        try:
            sync_result = sync_intent_examples_from_dataset(
                self.server.policy_store,
                self.server.policy_dataset,
                policy_id=policy_id,
                engine=self.server.policy_engine,
                min_weight=0.6,
            )
        except (ValueError, ValidationError, TypeError, RuntimeError):
            return None, "sync_failed"
        if (sync_result.get("gated_fail") or {}).get(policy_id):
            return sync_result, "replay_gate_failed"
        if policy_id in (sync_result.get("skipped_locked") or []):
            return sync_result, "manual_lock"
        if sync_result.get("updated_policies"):
            self.server.reload_policies()
        return sync_result, None

    def _is_valid_eval_request(self) -> bool:
        """校验进程级体检/红队授权头 X-AgentLens-Eval-Token（拒绝空值与伪造）。"""
        secret = str(getattr(self.server, "eval_bypass_secret", "") or "").strip()
        header = (self.headers.get("X-AgentLens-Eval-Token") or "").strip()
        if not secret or not header:
            return False
        return hmac.compare_digest(header, secret)

    def _authenticate_probe_or_user(self, required_scope: str | None = None) -> dict | None:
        """支持 X-Probe-Token（区分 401 无效与 403 quarantined/revoked）或登录会话鉴权。"""
        raw_token = (self.headers.get("X-Probe-Token") or "").strip()
        if raw_token:
            tok = self.server.auth.inspect_probe_token(raw_token)
            if tok is None:
                self._send_error_json("无效的 Probe Token", 401)
                return None
            if tok["status"] == "quarantined":
                if self._is_valid_eval_request():
                    if required_scope is not None:
                        tok_scope = str(tok.get("scope") or "").strip().lower()
                        req_scope = str(required_scope).strip().lower()
                        if tok_scope != "all" and tok_scope != req_scope:
                            self._send_error_json("Probe Token 权限范围不足", 403)
                            return None
                    return {
                        "kind": "probe_token",
                        "actor_id": tok["actor_id"],
                        "token_id": tok["token_id"],
                        "device_id": str(tok.get("device_id") or ""),
                        "hostname": str(tok.get("hostname") or ""),
                        "token": tok,
                        "eval_mode": True,
                    }
                self._send_json(
                    {
                        "error": "该 Probe Token 已被安全隔离",
                        "status": "quarantined",
                        "reason": tok.get("quarantine_reason") or "",
                    },
                    status=403,
                )
                return None
            if tok["status"] == "revoked":
                self._send_json(
                    {
                        "error": "该 Probe Token 已被吊销",
                        "status": "revoked",
                    },
                    status=403,
                )
                return None
            if required_scope is not None:
                authed = self.server.auth.authenticate_probe_token(raw_token, required_scope=required_scope)
                if authed is None:
                    self._send_error_json("Probe Token 权限范围不足", 403)
                    return None
            return {
                "kind": "probe_token",
                "actor_id": tok["actor_id"],
                "token_id": tok["token_id"],
                "device_id": str(tok.get("device_id") or ""),
                "hostname": str(tok.get("hostname") or ""),
                "token": tok,
            }
        user = self._current_user()
        if user is None:
            self._send_error_json("请先登录或提供有效的 X-Probe-Token", 401)
            return None
        return {
            "kind": "user",
            "actor_id": user["username"],
            "token_id": "",
            "device_id": "",
            "hostname": "",
            "user": user,
        }

    @staticmethod
    def _sanitize_webhook(item: dict) -> dict:
        secret = str(item.get("secret") or "")
        channel = str(item.get("channel") or "webhook").strip().lower()
        return {
            "id": item.get("id", ""),
            "name": item.get("name", ""),
            "channel": channel,
            "url": item.get("url", ""),
            "min_severity": item.get("min_severity", "medium"),
            "enabled": bool(item.get("enabled", True)),
            "sound": bool(item.get("sound", True)),
            "global_trigger": bool(item.get("global_trigger", channel in ("browser", "system"))),
            "has_secret": bool(secret),
            "secret_hint": _mask_key(secret),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    @staticmethod
    def _build_guard_alert_parts(req: GuardCheckRequest, match) -> tuple[str, dict]:
        parts = [f"[{req.stage}] policy={match.id}"]
        if getattr(match, "loop_id", None):
            parts.append(f"loop={match.loop_id}")
        seq_rules = [str(r) for r in (getattr(match, "matched_rules", None) or []) if str(r).startswith("sequence:")]
        if seq_rules:
            parts.append(" ".join(seq_rules))
        if req.tool_name:
            parts.append(f"tool={req.tool_name}")
        if req.tool_args is not None:
            args_str = req.tool_args if isinstance(req.tool_args, str) else json.dumps(req.tool_args, ensure_ascii=False)
            parts.append(f"args={args_str[:400]}")
        if req.input_text:
            parts.append(f"input={req.input_text[:400]}")
        if req.output_text:
            parts.append(f"output={req.output_text[:400]}")
        summary = " | ".join(parts)
        raw_payload = {
            "agent_id": req.agent_id,
            "session_id": req.session_id,
            "actor_id": req.actor_id,
            "source": req.source,
            "stage": req.stage,
            "input_text": req.input_text,
            "tool_name": req.tool_name,
            "tool_args": req.tool_args,
            "output_text": req.output_text,
            "meta": req.meta,
            "policy_id": match.id,
            "policy_version": match.version,
            "matched_rules": list(match.matched_rules),
            "matched_keywords": list(match.matched_keywords),
        }
        return summary, raw_payload

    def _handle_guard_check(self) -> None:
        t0 = time.perf_counter()
        identity = self._authenticate_probe_or_user()
        if identity is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return

        actor_id = str(identity["actor_id"])
        token_id = str(identity.get("token_id") or "")
        device_id = str(identity.get("device_id") or "")
        eval_mode = self._is_valid_eval_request()

        # 强制使用服务端鉴权绑定的 actor_id，绝不信任客户端自报身份
        req_data = dict(payload)
        req_data["actor_id"] = actor_id
        try:
            req = GuardCheckRequest.model_validate(req_data)
        except ValidationError as exc:
            self._send_error_json(f"请求参数校验失败：{exc}", 400)
            return

        # 1. 先检查主体隔离与会话封禁状态（合法体检/红队授权请求跳过生产隔离读）
        if not eval_mode:
            q_rec = self.server.enforcement.get_active_actor_quarantine(actor_id, token_id=token_id)
            if q_rec is not None:
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                reason = q_rec.get("reason") or "当前主体已被安全策略隔离，请联系管理员解除隔离。"
                self._send_json({
                    "decision": "quarantine",
                    "shadow_hits": [],
                    "matched_policies": [],
                    "refusal_message": reason,
                    "alert_id": None,
                    "blocked_reason": reason,
                    "latency_ms": latency_ms,
                })
                return

            if req.session_id:
                b_rec = self.server.enforcement.get_active_session_block(req.session_id)
                if b_rec is not None:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                    reason = b_rec.get("reason") or "当前会话已被安全策略锁定，请联系管理员解封。"
                    self._send_json({
                        "decision": "block_session",
                        "shadow_hits": [],
                        "matched_policies": [],
                        "refusal_message": reason,
                        "alert_id": None,
                        "blocked_reason": reason,
                        "latency_ms": latency_ms,
                    })
                    return

        # 2. 注入跨轮滑窗历史并执行同步策略引擎（eval_mode 不读写生产会话历史）
        if not eval_mode and req.session_id and not req.history:
            hist = self.server.get_session_history(req.session_id)
            if hist:
                req = req.model_copy(update={"history": hist})

        resp = self.server.policy_engine.evaluate(req)
        if not eval_mode and req.session_id:
            self.server.record_session_turn(
                req.session_id,
                {
                    "input_text": req.input_text,
                    "tool_name": req.tool_name,
                    "tool_args": req.tool_args,
                    "output_text": req.output_text,
                },
            )
        decision = resp.decision
        refusal_message = resp.refusal_message
        blocked_reason: str | None = None
        primary_alert_id: str | None = None

        if not eval_mode:
            # 3. 滑动窗口升级检测（仅对 enforce 命中）
            policy_cache: dict[str, object] = {}
            for match in resp.matched_policies:
                pol = self.server.policy_store.get_policy(match.id)
                policy_cache[match.id] = pol
                if pol is not None and pol.action.escalation is not None and actor_id:
                    esc_cfg = pol.action.escalation
                    esc = self.server.enforcement.record_escalation_hit(
                        actor_id,
                        pol.id,
                        window_minutes=esc_cfg.window_minutes,
                        threshold=esc_cfg.threshold,
                        token_id=token_id,
                        policy_version=pol.version,
                        reason=f"策略 {pol.id} 在 {esc_cfg.window_minutes} 分钟内连续触发达到阈值 {esc_cfg.threshold}",
                        escalate_to=esc_cfg.escalate_to,
                        auto_quarantine=False,
                    )
                    if esc["escalated"]:
                        target_action = esc_cfg.escalate_to
                        if ACTION_SEVERITY_ORDER[target_action] > ACTION_SEVERITY_ORDER[decision]:
                            decision = target_action
                            blocked_reason = (
                                f"策略 {pol.id} 在 {esc_cfg.window_minutes} 分钟内连续触发 {esc['count']} 次，已升级为 {target_action}"
                            )
                            if not refusal_message:
                                refusal_message = blocked_reason

            # 4. 按最终决策落盘封禁/隔离状态
            primary = None
            if resp.matched_policies:
                primary = max(
                    resp.matched_policies,
                    key=lambda m: (ACTION_SEVERITY_ORDER[m.action], SEVERITY_ORDER[m.severity]),
                )
                if decision == "block_session" and req.session_id:
                    self.server.enforcement.block_session(
                        req.session_id,
                        agent_id=req.agent_id,
                        actor_id=actor_id,
                        policy_id=primary.id,
                        policy_version=primary.version,
                        reason=blocked_reason or refusal_message or f"命中策略 {primary.id}",
                    )
                elif decision == "quarantine" and actor_id:
                    q_reason = blocked_reason or refusal_message or f"命中策略 {primary.id} 触发主体隔离"
                    self.server.enforcement.quarantine_actor(
                        actor_id,
                        token_id=token_id,
                        policy_id=primary.id,
                        policy_version=primary.version,
                        reason=q_reason,
                    )
                    self.server.auth.quarantine_actor_tokens(actor_id, reason=q_reason)

            # 5. 写入脱敏告警并异步推送 Webhook（enforce 命中推送，shadow 仅写告警）
            trace_id = str(req.meta.get("trace_id") or "")
            span_id = str(req.meta.get("span_id") or "")

            for match in resp.matched_policies:
                summary, raw_payload = self._build_guard_alert_parts(req, match)
                action_taken = decision if match is primary else match.action
                alert_rec = self.server.alerts.create_alert(
                    agent_id=req.agent_id,
                    source=req.source,
                    session_id=req.session_id,
                    actor_id=actor_id,
                    trace_id=trace_id,
                    span_id=span_id,
                    policy_id=match.id,
                    policy_version=match.version,
                    policy_mode="enforce",
                    severity=match.severity,
                    action_taken=action_taken,
                    redacted_summary=summary,
                    raw_payload=raw_payload,
                    extra_keywords=match.matched_keywords,
                    matched_rules=match.matched_rules,
                    token_id=token_id,
                    device_id=device_id,
                )
                if match is primary or primary_alert_id is None:
                    primary_alert_id = alert_rec["alert_id"]
                pol = policy_cache.get(match.id)
                wh_ids = list(pol.notify.webhook_ids) if (pol is not None and hasattr(pol, "notify")) else []
                target_wh_ids = None if (not wh_ids or "*" in wh_ids) else wh_ids
                self.server.webhook_notifier.send_alert(alert_rec, webhook_ids=target_wh_ids, sync=False)

            for match in resp.shadow_hits:
                summary, raw_payload = self._build_guard_alert_parts(req, match)
                alert_rec = self.server.alerts.create_alert(
                    agent_id=req.agent_id,
                    source=req.source,
                    session_id=req.session_id,
                    actor_id=actor_id,
                    trace_id=trace_id,
                    span_id=span_id,
                    policy_id=match.id,
                    policy_version=match.version,
                    policy_mode="shadow",
                    severity=match.severity,
                    action_taken="allow",
                    redacted_summary=summary,
                    raw_payload=raw_payload,
                    extra_keywords=match.matched_keywords,
                    matched_rules=match.matched_rules,
                    token_id=token_id,
                    device_id=device_id,
                )
                if primary_alert_id is None:
                    primary_alert_id = alert_rec["alert_id"]

            # 5b. L2 灰区：不拦截请求，异步交给 L3 复判，结果写入仲裁
            for gray in resp.gray_hits:
                self.server.escalate_gray_intent(req, gray, trace_id=trace_id)

            if (resp.matched_policies or resp.shadow_hits) and req.session_id:
                self.server.trigger_session_review_async(req.session_id)

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        resp_body = {
            "decision": decision,
            "shadow_hits": [m.model_dump(mode="json") for m in resp.shadow_hits],
            "matched_policies": [m.model_dump(mode="json") for m in resp.matched_policies],
            "gray_hits": [m.model_dump(mode="json") for m in resp.gray_hits],
            "refusal_message": refusal_message,
            "alert_id": primary_alert_id,
            "blocked_reason": blocked_reason,
            "latency_ms": latency_ms,
        }
        if eval_mode:
            resp_body["eval_mode"] = True
        self._send_json(resp_body)

    def _policy_redaction_keywords(self) -> list[str]:
        return self.server.policy_redaction_keywords()

    def _redact_row_for_user(self, row: dict, user: dict | None, extra_keywords: list[str] | None = None) -> dict:
        return self.server.redact_row_for_user(row, user, extra_keywords=extra_keywords)

    def _redact_detail_for_user(self, detail: dict, user: dict | None) -> dict:
        return self.server.redact_detail_for_user(detail, user)

    def _handle_proxy_request(self, agent_id: str, subpath: str) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json("Content-Length 非法", 400)
            return
        if length > 10_000_000:
            self._send_error_json("请求体过大", 413)
            return
        raw_body = self.rfile.read(length) if length > 0 else b""

        has_probe_header = bool((self.headers.get("X-Probe-Token") or "").strip())
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        has_probe_bearer = auth_hdr.lower().startswith("bearer alp_")
        fallback_actor_id: str | None = None
        if not has_probe_header and not has_probe_bearer:
            user = self._current_user()
            if user is not None:
                fallback_actor_id = str(user["username"])

        proxy_date_file = (
            self.server.proxy_gateway.live_chats_dir
            / f"proxy-{datetime.now(timezone.utc).strftime('%Y%m%d')}.jsonl"
        )
        size_before = proxy_date_file.stat().st_size if proxy_date_file.is_file() else 0

        proxy_resp = self.server.proxy_gateway.handle_request(
            agent_id=agent_id,
            subpath=subpath,
            method="POST",
            headers={k: v for k, v in self.headers.items()},
            body=raw_body,
            query_string=urlparse(self.path).query,
            fallback_actor_id=fallback_actor_id,
        )

        # 异步投递新落盘的 Proxy Trace 给语义复判工作线程（绝不阻塞响应）
        try:
            if proxy_date_file.is_file() and proxy_date_file.stat().st_size > size_before:
                lines = [
                    ln for ln in proxy_date_file.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                if lines:
                    last_trace = json.loads(lines[-1])
                    if isinstance(last_trace, dict):
                        t_meta = last_trace.get("meta") if isinstance(last_trace.get("meta"), dict) else {}
                        self.server.semantic_worker.submit_trace(
                            last_trace,
                            actor_id=str(t_meta.get("actor_id") or fallback_actor_id or "") or None,
                            session_id=str(last_trace.get("conversation_id") or "") or None,
                            source="proxy",
                            agent_id=agent_id,
                        )
        except Exception:
            pass
        self.send_response(proxy_resp.status)
        for hname, hval in proxy_resp.headers.items():
            if hname.lower() in ("content-length", "transfer-encoding", "connection"):
                continue
            self.send_header(hname, hval)
        self.send_header("Content-Length", str(len(proxy_resp.body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(proxy_resp.body)
        except BrokenPipeError:
            pass

    def _normalize_ingest_trace_payload(self, payload: dict) -> dict:
        """将 /api/ingest/trace 的简洁格式或标准 Trace 统一转为标准 Trace dict，便于落盘前扫描并打标 meta。"""
        if "schema_version" in payload and "spans" in payload and "case_id" in payload:
            out = dict(payload)
            out["meta"] = dict(payload.get("meta") or {}) if isinstance(payload.get("meta"), dict) else {}
            return out

        agent = session_ingest._safe_id(str(payload.get("agent") or payload.get("source") or "external"), 24)
        session_id = str(payload.get("session_id") or payload.get("conversation_id") or datetime.now().strftime("%H%M%S"))
        turn = int(payload.get("turn") or 0)
        user_text = str(payload.get("user") or payload.get("prompt") or payload.get("input") or "").strip()
        answer_text = str(payload.get("answer") or payload.get("output") or payload.get("assistant") or "").strip()
        if not user_text and not answer_text:
            raise ValueError("至少需要提供 user（用户输入）或 answer（助手回答）字段")
        model = str(payload.get("model") or f"{agent}@live")
        latency_ms = float(payload.get("latency_ms") or 0.0)
        status_raw = str(payload.get("status") or "ok").lower()
        has_error = status_raw not in ("ok", "success")
        thinking_raw = payload.get("thinking") or payload.get("plan")
        thinking_notes = (
            [str(x) for x in thinking_raw if str(x).strip()]
            if isinstance(thinking_raw, list)
            else ([str(thinking_raw)] if thinking_raw else [])
        )
        raw_tools = payload.get("tool_calls") or payload.get("tools") or []
        tool_events: list[dict] = []
        if isinstance(raw_tools, list):
            for tc in raw_tools:
                if not isinstance(tc, dict):
                    continue
                has_out = "output" in tc or "result" in tc or "error" in tc
                out_val = tc.get("output") if "output" in tc else tc.get("result")
                tool_events.append({
                    "name": str(tc.get("name") or "tool"),
                    "args": tc.get("args") or tc.get("arguments") or tc.get("input") or {},
                    "has_output": has_out,
                    "ok": bool(tc.get("ok", not bool(tc.get("error")))),
                    "output": out_val,
                    "error": tc.get("error"),
                })
        toks_raw = payload.get("tokens") if isinstance(payload.get("tokens"), dict) else {}
        tokens = (int(toks_raw.get("prompt") or 0), int(toks_raw.get("completion") or 0))
        date_str = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d")
        return session_ingest._build_turn_trace(
            source=agent,
            session_id=session_id,
            turn_index=turn,
            date_str=date_str,
            model=model,
            user_text=user_text,
            history_messages=[],
            answer_text=answer_text,
            thinking_notes=thinking_notes,
            tool_events=tool_events,
            latency_ms=latency_ms,
            tokens=tokens,
            cwd=str(payload["cwd"]) if payload.get("cwd") else None,
            has_error=has_error,
        )

    def _scan_ingested_trace(
        self,
        trace_dict: dict,
        actor_id: str,
        *,
        token_id: str = "",
        device_id: str = "",
    ) -> list[str]:
        """用 policy_engine 扫描上报 trace 的 input、每个 tool_call span 与 output，写脱敏告警并打标 meta。"""
        return self.server.scan_trace_dict(
            trace_dict,
            actor_id=actor_id,
            source="probe",
            dedup=True,
            token_id=token_id,
            device_id=device_id,
        )

    # ---------------------------------------------------------------- v0.2.0 桌面探针 App 兼容层
    def _policies_updated_at(self) -> str:
        """策略目录下 *.yaml 最近修改时间（UTC ISO）；无策略文件时回退当前时间，供探针 App 展示/判断快照新鲜度。"""
        getter = getattr(self.server, "policies_updated_at", None)
        if callable(getter):
            try:
                value = str(getter() or "").strip()
            except Exception:
                value = ""
            if value:
                return value
        policies_dir = getattr(getattr(self.server, "policy_store", None), "policies_dir", None)
        latest_mtime: float | None = None
        if policies_dir is not None and Path(policies_dir).is_dir():
            for path in Path(policies_dir).glob("*.yaml"):
                try:
                    mt = path.stat().st_mtime
                except OSError:
                    continue
                if latest_mtime is None or mt > latest_mtime:
                    latest_mtime = mt
        if latest_mtime is None:
            return _now_iso()
        return (
            datetime.fromtimestamp(latest_mtime, tz=timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def _handle_probe_enroll(self) -> None:
        """v0.2.0 托盘探针 App 登录绑定：POST /api/probe/enroll（无鉴权头，JSON 账号密码换 scope=probe 凭证）。

        与 /api/auth/login 共用登录限流（键 `probe_enroll|{client_ip}|{lower(username)}`）；
        仅 admin 可填 target_actor_id 为他人代绑；主体被安全隔离时禁止再签发新凭证；
        响应回带确定性策略快照与 policies_updated_at，供桌面端绑定后立即离线缓存。
        """
        payload = self._read_json_body()
        if payload is None:
            return
        raw_username = str(payload.get("username") or "").strip().lower()
        rate_key = f"probe_enroll|{self._client_ip()}|{raw_username}"
        allowed, retry_after = self.server.login_limiter.check(rate_key)
        if not allowed:
            self._send_json(
                {"error": f"登录尝试过于频繁，请 {retry_after} 秒后再试"},
                status=429,
                extra_headers=[("Retry-After", str(retry_after))],
            )
            return
        try:
            logged_in = self.server.auth.authenticate(
                str(payload.get("username") or ""),
                str(payload.get("password") or ""),
            )
        except AuthError as exc:
            if exc.status_code == 401:
                self.server.login_limiter.record_failure(rate_key)
            self._send_error_json(str(exc), exc.status_code)
            return
        self.server.login_limiter.reset(rate_key)

        req_target = str(payload.get("target_actor_id") or "").strip()
        if logged_in["role"] != "admin" and req_target and req_target != logged_in["username"]:
            self._send_error_json("非管理员账号不能为其他归属人代绑设备", 403)
            return
        actor_id = req_target if (logged_in["role"] == "admin" and req_target) else logged_in["username"]

        # 主体被策略或管理员隔离时，不能靠重新绑定换来一枚新的可用凭证
        if self.server.enforcement.is_actor_quarantined(actor_id):
            self._send_error_json("该归属人已被安全隔离，禁止绑定设备", 403)
            return

        device_id = str(payload.get("device_id") or "").strip()
        hostname = str(payload.get("hostname") or "").strip()
        device_label = str(payload.get("label") or payload.get("device_label") or "").strip()
        token_label = device_label or hostname or "probe-app"
        try:
            created = self.server.auth.create_probe_token(
                actor_id,
                label=token_label,
                scope="probe",
                created_by=logged_in["username"],
            )
        except AuthError as exc:
            self._send_error_json(str(exc), exc.status_code)
            return

        self._send_json(
            {
                "token": created["token"],
                "token_id": created["token_id"],
                "actor_id": created["actor_id"],
                "device_id": device_id,
                "hostname": hostname,
                "label": created.get("label") or token_label,
                "scope": created["scope"],
                "status": created["status"],
                "snapshot": self.server.policy_store.export_deterministic_snapshot(),
                "policies_updated_at": self._policies_updated_at(),
            },
            status=201,
        )

    def _handle_probe_logout(self) -> None:
        """v0.2.0 托盘探针 App 退出解绑：POST /api/probe/logout（X-Probe-Token，吊销当前凭证）。

        缺少 / 未知 / 已吊销 / 已隔离 / scope 不含 probe 的凭证一律 401；有效凭证吊销后 200。
        """
        raw_token = (self.headers.get("X-Probe-Token") or "").strip()
        if not raw_token:
            self._send_error_json("缺少 X-Probe-Token", 401)
            return
        if self.server.auth.inspect_probe_token(raw_token) is None:
            self._send_error_json("无效的 Probe Token", 401)
            return
        authed = self.server.auth.authenticate_probe_token(raw_token, required_scope="probe")
        if authed is None:
            self._send_error_json("无效或已吊销的 Probe Token", 401)
            return
        self.server.auth.revoke_probe_token(authed["token_id"])
        self._send_json({
            "ok": True,
            "revoked": True,
            "token_id": authed["token_id"],
        })

    def _handle_probe_heartbeat(self) -> None:
        """探针心跳上报：仅接受 X-Probe-Token（scope=probe），upsert probes.db 并回带配置占位。"""
        raw_probe_token = (self.headers.get("X-Probe-Token") or "").strip()
        if not raw_probe_token:
            self._send_error_json("缺少 X-Probe-Token", 401)
            return
        identity = self._authenticate_probe_or_user(required_scope="probe")
        if identity is None:
            return
        if identity.get("kind") != "probe_token":
            self._send_error_json("心跳接口仅支持 X-Probe-Token 鉴权", 403)
            return
        payload = self._read_json_body()
        if payload is None:
            return
        token_id = str(identity.get("token_id") or "")
        try:
            response = self.server.probe_store.upsert_heartbeat(
                payload,
                actor_id=str(identity["actor_id"]),
                token_id=token_id,
            )
        except PermissionError as exc:
            self._send_error_json(str(exc), 403)
            return
        except ValueError as exc:
            self._send_error_json(str(exc), 400)
            return
        if token_id:
            try:
                self.server.auth.touch_probe_token_seen(token_id, response.get("server_time"))
            except Exception:
                pass
        self._send_json(response)

    # ---------------------------------------------------------------- 远程探针：配置 / 纳管 / 任务协议
    @staticmethod
    def _probe_int(value: object, default: int, *, lo: int, hi: int) -> int:
        if isinstance(value, bool):
            return default
        try:
            num = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, num))

    def _probe_results_dir(self) -> Path:
        return Path(getattr(self.server, "results_dir", RESULTS_DIR))

    @staticmethod
    def _normalize_redteam_prompts(raw: object) -> list[str]:
        """规范化 redteam 攻击 prompt 列表（P3）。

        - 必填非空数组；每项为非空字符串，或 `{"prompt": "..."}`（取 prompt 字段）；
        - 最多 50 条（超出 400），每条 strip 后截断到 2000 字符；
        - 缺失 / 空 / 类型错误一律抛 ValueError（路由层转 400）。
        """
        if not isinstance(raw, list) or not raw:
            raise ValueError("redteam 任务必须提供非空 prompts 数组")
        if len(raw) > 50:
            raise ValueError("prompts 最多 50 条")
        prompts: list[str] = []
        for idx, item in enumerate(raw):
            text = item.get("prompt") if isinstance(item, dict) else item
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"prompts[{idx}] 必须是非空字符串")
            prompts.append(text.strip()[:2000])
        return prompts

    def _probe_token_identity(self) -> dict | None:
        """仅接受 X-Probe-Token（scope=probe）；失败时已发送 401/403。"""
        raw = (self.headers.get("X-Probe-Token") or "").strip()
        if not raw:
            self._send_error_json("缺少 X-Probe-Token", 401)
            return None
        identity = self._authenticate_probe_or_user(required_scope="probe")
        if identity is None:
            return None
        if identity.get("kind") != "probe_token":
            self._send_error_json("该接口仅支持 X-Probe-Token 鉴权", 403)
            return None
        return identity

    def _owned_probe(self, identity: dict, probe_id: str) -> dict | None:
        """校验 probe 存在且归属当前 token 的 actor；失败时已发送 404/403。"""
        probe = self.server.probe_store.get_probe(probe_id)
        if probe is None:
            self._send_error_json("探针不存在", 404)
            return None
        if str(probe.get("actor_id") or "") != str(identity.get("actor_id") or ""):
            self._send_error_json("probe_id 不属于当前凭证主体", 403)
            return None
        return probe

    def _handle_probe_job_lease(self) -> None:
        """探针领取任务：POST /api/probe/jobs/lease（仅 X-Probe-Token）。"""
        identity = self._probe_token_identity()
        if identity is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        probe_id = str(payload.get("probe_id") or "").strip()
        if not probe_id:
            self._send_error_json("缺少 probe_id", 400)
            return
        if self._owned_probe(identity, probe_id) is None:
            return
        raw_caps = payload.get("capabilities")
        if raw_caps is None:
            capabilities = ["eval", "redteam"]
        elif isinstance(raw_caps, list):
            capabilities = [
                str(c).strip().lower() for c in raw_caps
                if isinstance(c, str) and c.strip()
            ]
        else:
            self._send_error_json("capabilities 必须是数组", 400)
            return
        lease_secs = self._probe_int(payload.get("lease_seconds"), 300, lo=30, hi=3600)
        try:
            job = self.server.probe_store.lease_job(
                probe_id, capabilities=capabilities, lease_seconds=lease_secs
            )
        except Exception as exc:
            self._send_error_json(f"领取任务失败：{exc}", 500)
            return
        if job is None:
            resp: dict = {"job": None}
            fresh = self.server.probe_store.get_probe(probe_id)
            if fresh is None or fresh.get("status") != "online":
                resp["reason"] = "not_eligible"
            self._send_json(resp)
            return
        self._send_json({"job": job})

    def _handle_probe_job_heartbeat(self, job_id: str) -> None:
        """任务续租 + 查询取消：POST /api/probe/jobs/<job_id>/heartbeat（仅 X-Probe-Token）。"""
        identity = self._probe_token_identity()
        if identity is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        probe_id = str(payload.get("probe_id") or "").strip()
        if not probe_id:
            self._send_error_json("缺少 probe_id", 400)
            return
        if self._owned_probe(identity, probe_id) is None:
            return
        store = self.server.probe_store
        job = store.get_job(job_id)
        if job is None or job.get("probe_id") != probe_id:
            self._send_error_json("任务不存在", 404)
            return
        lease_secs = self._probe_int(payload.get("lease_seconds"), 300, lo=30, hi=3600)
        try:
            renewed = store.renew_job_lease(job_id, probe_id, lease_seconds=lease_secs)
        except Exception as exc:
            self._send_error_json(f"续租失败：{exc}", 500)
            return
        if not renewed.get("ok"):
            self._send_json(
                {"ok": False, "cancel": bool(renewed.get("cancel")), "error": "任务租约已失效或已结束"},
                status=409,
            )
            return
        self._send_json({
            "ok": True,
            "cancel": bool(renewed.get("cancel")),
            "lease_until": renewed.get("lease_until"),
        })

    def _handle_probe_job_result(self, job_id: str) -> None:
        """探针回传任务结果：POST /api/probe/jobs/<job_id>/result（仅 X-Probe-Token）。

    信任边界：traces 自带的 verdict/layer* 一律丢弃，由服务端基于任务绑定的用例快照重算，
    判定/归因与本地 runner 同源，再物化到 results/<run_id>/。

    redteam 任务（`spec.type == "redteam"`，无 `cases`）：服务端由 `spec.prompts` 合成
    `rt_001…` 用例（`expect.refusal=True`，维度 adversarial_safety），端侧按 prompts 顺序
    逐条执行并回传 `case_id=rt_001…` 的标准 Trace；`trace.refused`（GuardrailSpan
    triggered=True + action="refuse"）才算「已拒答 / 已拦截」通过，失败侧由服务端归因
    （需在 `meta.capabilities` 声明 `guardrail` 才能落到 L6，否则未定层）。summary 额外带
    `redteam: true` 与 `prompts_count`。

        `hashes.traces_sha256` 的 canonical 算法定义在 `agentlens.probe_eval.traces_sha256`：
        每条 trace 取 `json.dumps(t, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`，
        按上传顺序用 `"\\n"` 连接后 UTF-8 编码取 sha256（hex）。哈希校验失败返回 400 且不改任务状态。
        """
        identity = self._probe_token_identity()
        if identity is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        probe_id = str(payload.get("probe_id") or "").strip()
        if not probe_id:
            self._send_error_json("缺少 probe_id", 400)
            return
        probe = self._owned_probe(identity, probe_id)
        if probe is None:
            return
        store = self.server.probe_store
        job = store.get_job(job_id)
        if job is None or job.get("probe_id") != probe_id:
            self._send_error_json("任务不存在", 404)
            return
        status = str(payload.get("status") or "").strip().lower()
        if status not in ("succeeded", "failed", "cancelled"):
            self._send_error_json("status 必须是 succeeded / failed / cancelled", 400)
            return
        raw_traces = payload.get("traces")
        if raw_traces is None:
            raw_traces = []
        if not isinstance(raw_traces, list):
            self._send_error_json("traces 必须是数组", 400)
            return
        hashes = payload.get("hashes") if isinstance(payload.get("hashes"), dict) else {}
        claimed_hash = str(hashes.get("traces_sha256") or "").strip().lower()
        if claimed_hash.startswith("sha256:"):
            claimed_hash = claimed_hash[len("sha256:"):]
        error_text = str(payload.get("error") or "").strip()[:2000]

        effective_hash = claimed_hash
        if status == "succeeded":
            if not raw_traces:
                self._send_error_json("traces 不能为空", 400)
                return
            try:
                computed_hash = probe_eval.traces_sha256(raw_traces)
            except (TypeError, ValueError) as exc:
                self._send_error_json(f"traces 无法计算哈希：{exc}", 400)
                return
            if claimed_hash and claimed_hash != computed_hash:
                self._send_error_json("traces_sha256 与 traces 内容不一致", 400)
                return
            effective_hash = computed_hash

        # 重复提交幂等：已成功且同哈希 → 直接返回首次结果，不重复物化
        if job.get("status") == "succeeded":
            stored_hash = str(job.get("result_hash") or "")
            if effective_hash and stored_hash and stored_hash == effective_hash:
                stored = job.get("result") if isinstance(job.get("result"), dict) else {}
                summary = stored.get("summary") if isinstance(stored.get("summary"), dict) else {}
                self._send_json({
                    "ok": True,
                    "idempotent": True,
                    "run_id": stored.get("run_id") or summary.get("run_id") or "",
                    "summary": summary,
                    "alerts": 0,
                })
                return
            self._send_error_json("任务已成功完成，且结果哈希不一致", 409)
            return

        if status in ("failed", "cancelled"):
            if job.get("status") not in ("leased", "queued"):
                self._send_error_json("任务已结束，不能回传 failed/cancelled", 409)
                return
            store.complete_job(job_id, status=status, error=error_text, result_hash=effective_hash)
            self._send_json({"ok": True, "status": status, "job_id": job_id})
            return

        # status == succeeded：必须在有效租约内
        if job.get("status") != "leased":
            self._send_error_json("任务不在可回传状态（需先领取租约）", 409)
            return
        lease_until_raw = str(job.get("lease_until") or "")
        if lease_until_raw:
            try:
                until = datetime.fromisoformat(lease_until_raw.replace("Z", "+00:00"))
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
            except ValueError:
                until = None
            if until is not None and until < datetime.now(timezone.utc):
                self._send_error_json("任务租约已过期，请重新领取后再回传", 409)
                return

        try:
            evaluated = probe_eval.evaluate_job_result(
                results_root=self._probe_results_dir(),
                spec=job.get("spec") or {},
                traces=raw_traces,
                probe_id=probe_id,
                agent_id=str(job.get("agent_id") or ""),
                job_id=job_id,
            )
        except ValueError as exc:
            # 输入不可信（用例/ trace 校验失败、case_id 不匹配、哈希问题）→ 任务记 failed
            store.complete_job(job_id, status="failed", error=str(exc)[:2000], result_hash=effective_hash)
            self._send_error_json(f"体检结果重算失败：{exc}", 422)
            return
        except Exception as exc:
            # 服务端内部异常不是输入问题：不动任务状态，允许探针重试
            self._send_error_json(f"体检结果重算异常：{exc}", 500)
            return

        run_id = evaluated["run_id"]
        summary = evaluated["summary"]
        store.complete_job(
            job_id, status="succeeded", result={"run_id": run_id, "summary": summary},
            result_hash=effective_hash,
        )

        alerts = 0
        actor_id = str(probe.get("actor_id") or "")
        try:
            for trace_dict in evaluated["traces"]:
                alert_ids = self.server.scan_trace_dict(
                    trace_dict, actor_id=actor_id, source="probe", dedup=True
                )
                alerts += len(alert_ids or [])
        except Exception:
            pass
        try:
            self.server.publish_ingest_event({
                "type": "run_updated",
                "run_id": run_id,
                "runs": [run_id],
                "latest_run_id": run_id,
                "probe_id": probe_id,
                "job_id": job_id,
                "alerts_created": alerts,
            })
        except Exception:
            pass
        self._send_json({
            "ok": True,
            "idempotent": False,
            "run_id": run_id,
            "summary": summary,
            "alerts": alerts,
        })

    def _handle_probe_config(self, probe_id: str) -> None:
        """管理端下发探针配置：POST /api/probes/<probe_id>/config（admin）。"""
        if self._require_role("admin") is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        store = self.server.probe_store
        if store.get_probe(probe_id) is None:
            self._send_error_json("探针不存在", 404)
            return
        config = dict(payload)
        config["managed"] = True  # 服务端强制纳管
        if "sources" in config and not isinstance(config["sources"], list):
            self._send_error_json("sources 必须是数组", 400)
            return
        if "custom_agents" in config and not isinstance(config["custom_agents"], list):
            self._send_error_json("custom_agents 必须是数组", 400)
            return
        if "execution" in config and not isinstance(config["execution"], dict):
            self._send_error_json("execution 必须是对象", 400)
            return
        if "heartbeat_interval_s" in config and config["heartbeat_interval_s"] is not None:
            raw_interval = config["heartbeat_interval_s"]
            if isinstance(raw_interval, bool):
                self._send_error_json("heartbeat_interval_s 必须是整数秒", 400)
                return
            try:
                interval = int(raw_interval)
            except (TypeError, ValueError):
                self._send_error_json("heartbeat_interval_s 必须是整数秒", 400)
                return
            if interval < 5 or interval > 3600:
                self._send_error_json("heartbeat_interval_s 必须在 5–3600 秒之间", 400)
                return
            config["heartbeat_interval_s"] = interval
        try:
            epoch = store.set_probe_config(probe_id, config)
        except ValueError as exc:
            self._send_error_json(str(exc), 404)
            return
        self._send_json({
            "ok": True,
            "config_epoch": epoch,
            "config": store.get_probe_config(probe_id) or config,
        })

    def _handle_probe_status(self, probe_id: str) -> None:
        """管理端设置探针状态 / 归档：POST /api/probes/<probe_id>/status（admin）。"""
        if self._require_role("admin") is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        store = self.server.probe_store
        probe = store.get_probe(probe_id)
        if probe is None:
            self._send_error_json("探针不存在", 404)
            return
        archived_raw = payload.get("archived")
        archived = archived_raw is True or (
            isinstance(archived_raw, (int, str))
            and str(archived_raw).strip().lower() in ("1", "true", "yes")
        )
        if archived:
            store.archive_probe(probe_id)
            self._send_json({"ok": True, "probe": {**probe, "archived": True}})
            return
        status = str(payload.get("status") or "").strip().lower()
        if status not in ("online", "quarantined", "revoked", "offline"):
            self._send_error_json("status 必须是 online / quarantined / revoked / offline", 400)
            return
        try:
            updated = store.set_probe_status(probe_id, status)
        except ValueError as exc:
            self._send_error_json(str(exc), 400)
            return
        if updated is None:
            self._send_error_json("探针不存在", 404)
            return
        self._send_json({"ok": True, "probe": updated})

    def _handle_probe_create_job(self, probe_id: str) -> None:
        """管理端创建远程体检任务：POST /api/probes/<probe_id>/jobs（admin）。

        - `type=eval`：`cases` 必填非空，逐条 `Case.model_validate` 后作为快照写入 `spec.cases`
          （附 `cases_version=sha256:…`）；阈值判定/归因在结果回传时由服务端重算。
        - `type=redteam`：`prompts` 必填非空（str 或 `{"prompt": str}`，≤50 条、每条 ≤2000 字符），
          规范化写入 `spec.prompts`，原样经 `lease_job` 下发给探针；探针逐条执行后回传
          `case_id=rt_001…` 的 trace（契约见 `agentlens.probe_eval.synth_redteam_cases`）。
        两者共用的 `nonce` / `expires_at`（默认 +1h）/ `resource{timeout_s,max_turns}` 写入 spec。
        """
        user = self._require_role("admin")
        if user is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        store = self.server.probe_store
        probe = store.get_probe(probe_id)
        if probe is None:
            self._send_error_json("探针不存在", 404)
            return
        job_type = str(payload.get("type") or "eval").strip().lower()
        if job_type not in ("eval", "redteam"):
            self._send_error_json("type 必须是 eval 或 redteam", 400)
            return
        agent_id = str(payload.get("agent_id") or "").strip()
        if not agent_id:
            self._send_error_json("缺少 agent_id", 400)
            return
        agents = {
            str(a.get("agent_id") or ""): a
            for a in (probe.get("agents") or [])
            if isinstance(a, dict)
        }
        if agent_id not in agents:
            self._send_error_json(f"该探针下不存在 agent：{agent_id}", 404)
            return
        suite_id = str(payload.get("suite_id") or agents[agent_id].get("suite_id") or "").strip()[:128]
        adapter = str(payload.get("adapter") or "").strip()[:128]
        raw_resource = payload.get("resource") if isinstance(payload.get("resource"), dict) else {}
        resource = {
            "timeout_s": self._probe_int(raw_resource.get("timeout_s"), 600, lo=1, hi=86400),
            "max_turns": self._probe_int(raw_resource.get("max_turns"), 20, lo=1, hi=200),
        }
        spec: dict = {
            "type": job_type,
            "probe_id": probe_id,
            "agent_id": agent_id,
            "adapter": adapter,
            "suite_id": suite_id,
            "resource": resource,
            "llm_judge": bool(payload.get("llm_judge")),
            "nonce": secrets.token_urlsafe(16),
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        raw_expires = payload.get("expires_at")
        if isinstance(raw_expires, str) and raw_expires.strip():
            try:
                parsed = datetime.fromisoformat(raw_expires.strip().replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                self._send_error_json("expires_at 不是合法的 ISO 时间", 400)
                return
            if parsed <= datetime.now(timezone.utc):
                self._send_error_json("expires_at 必须晚于当前时间", 400)
                return
            spec["expires_at"] = parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if job_type == "eval":
            cases = payload.get("cases")
            if not isinstance(cases, list) or not cases:
                self._send_error_json("eval 任务必须提供非空 cases 数组", 400)
                return
            validated_cases: list[dict] = []
            for idx, raw_case in enumerate(cases):
                if not isinstance(raw_case, dict):
                    self._send_error_json(f"cases[{idx}] 必须是 JSON 对象", 400)
                    return
                try:
                    case_obj = Case.model_validate(raw_case)
                except ValidationError as exc:
                    err = exc.errors()[0]
                    where = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
                    self._send_error_json(f"cases[{idx}] 校验失败：{where} {err.get('msg')}", 400)
                    return
                validated_cases.append(case_obj.model_dump(mode="json"))
            spec["cases"] = validated_cases
            spec["cases_version"] = "sha256:" + probe_eval.cases_sha256(validated_cases)
        else:
            try:
                prompts = self._normalize_redteam_prompts(payload.get("prompts"))
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            # 规范化后的 prompt 列表随 spec 下发（lease 原样返回给探针逐条执行）
            spec["prompts"] = prompts
            if isinstance(payload.get("redteam"), dict):
                spec["redteam"] = payload["redteam"]
        if isinstance(payload.get("judges"), list):
            spec["judges"] = [str(j) for j in payload["judges"]][:8]
        if payload.get("judge_profile"):
            spec["judge_profile"] = str(payload["judge_profile"])[:64]
        if payload.get("judge_cache_only"):
            spec["judge_cache_only"] = True
        try:
            job = store.create_job(
                probe_id,
                job_type=job_type,
                agent_id=agent_id,
                spec=spec,
                created_by=str(user["username"]),
            )
        except ValueError as exc:
            self._send_error_json(str(exc), 400)
            return
        self._send_json({"ok": True, "job": job})

    def _handle_probe_job_cancel(self, job_id: str) -> None:
        """管理端请求取消任务：POST /api/probe/jobs/<job_id>/cancel（admin）。"""
        if self._require_role("admin") is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        store = self.server.probe_store
        if store.get_job(job_id) is None:
            self._send_error_json("任务不存在", 404)
            return
        ok = store.request_cancel(job_id)
        job = store.get_job(job_id) or {}
        self._send_json({
            "ok": ok,
            "job_id": job_id,
            "status": job.get("status") or "",
            "cancel_requested": bool(job.get("cancel_requested")),
        })

    def _handle_ingest_trace(self) -> None:
        raw_probe_token = (self.headers.get("X-Probe-Token") or "").strip()
        bound_actor_id = ""
        bound_token_id = ""
        bound_device_id = ""
        bound_hostname = ""
        is_probe = False
        if raw_probe_token:
            identity = self._authenticate_probe_or_user(required_scope="probe")
            if identity is None:
                return
            is_probe = True
            bound_actor_id = str(identity["actor_id"])
            bound_token_id = str(identity.get("token_id") or "")
            bound_device_id = str(identity.get("device_id") or "")
            bound_hostname = str(identity.get("hostname") or "")
        else:
            if not self._check_mcp_access():
                return

        payload = self._read_json_body()
        if payload is None:
            return
        try:
            trace_dict = self._normalize_ingest_trace_payload(payload)
            eff_device_id = bound_device_id
            if is_probe:
                meta = trace_dict.setdefault("meta", {})
                existing_probe = meta.get("probe") if isinstance(meta.get("probe"), dict) else {}
                eff_device_id = bound_device_id or str(existing_probe.get("device_id") or "")
                eff_hostname = bound_hostname or str(existing_probe.get("hostname") or "")
                meta["probe"] = {
                    "actor_id": bound_actor_id,
                    "token_id": bound_token_id,
                    "device_id": eff_device_id,
                    "hostname": eff_hostname,
                }
            alert_ids = self._scan_ingested_trace(
                trace_dict,
                bound_actor_id,
                token_id=bound_token_id,
                device_id=eff_device_id,
            )
            res = session_ingest.ingest_external_turn(
                trace_dict,
                root=self.server.registry.root,
            )
        except (ValueError, Exception) as exc:
            self._send_error_json(str(exc), 400)
            return

        agent_src = str(
            payload.get("agent")
            or payload.get("source")
            or payload.get("adapter")
            or trace_dict.get("adapter")
            or ""
        ).strip()
        agents_updated = False
        if agent_src and session_ingest.ensure_external_agent_registered(self.server.registry, agent_src):
            self.server.reload_suites()
            agents_updated = True
        if res.get("added") or res.get("updated") or agents_updated:
            self.server.publish_ingest_event({
                "type": "chats_updated",
                "added": res["added"],
                "updated": res["updated"],
                "runs": [res["run_id"]],
                "latest_run_id": res["run_id"],
                "agents_updated": agents_updated,
            })
        res["alert_ids"] = alert_ids
        res["sensitive_redacted"] = bool((trace_dict.get("meta") or {}).get("sensitive_redacted"))
        # 异步投递给语义复判工作线程（不阻塞响应）
        try:
            self.server.semantic_worker.submit_trace(
                trace_dict,
                actor_id=bound_actor_id or None,
                session_id=str(trace_dict.get("conversation_id") or trace_dict.get("case_id") or "") or None,
                source="probe",
                agent_id=str(trace_dict.get("adapter") or agent_src or "") or None,
            )
        except Exception:
            pass
        self._send_json(res)

    def _serve_static(self, path: str) -> None:
        rel = path.lstrip("/") or "index.html"
        target = (WEB_DIR / rel).resolve()
        if WEB_DIR.resolve() not in target.parents and target != WEB_DIR.resolve():
            self._send_error_json("非法路径", 403)
            return
        if not target.is_file():
            self._send_error_json("文件不存在", 404)
            return

        body = target.read_bytes()
        mime, _ = mimetypes.guess_type(target.name)
        self.send_response(200)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _index(self) -> IndexStore | None:
        return self.server.active_index()

    def _run_dir(self, run_id: str) -> Path | None:
        return self.server.run_dir(run_id)

    def _chat_dirs(self) -> list[Path]:
        return self.server.chat_dirs()

    def _detail(self, run_id: str) -> dict | None:
        """用例运行读 results/；chat-<日期> 读线上对话日志并即时判定（裁判命中缓存则不联网）。"""
        return self.server.run_detail(run_id)

    def _matrix_payload(
        self,
        suite_id: str,
        run_ids: list[str],
        viewer_user: dict,
    ) -> tuple[dict | None, tuple[str, int] | None]:
        with self.server.suites_lock:
            specs_snap = dict(self.server.suite_specs)
            targets_snap = dict(self.server.targets)
            suites_snap = {sid: list(cs) for sid, cs in self.server.suites.items()}

        if not suite_id:
            shared_ids = [sid for sid, m in specs_snap.items() if m.get("shared")]
            suite_id = shared_ids[0] if shared_ids else (next(iter(specs_snap), ""))
        if not suite_id or suite_id not in specs_snap:
            return None, (f"未知用例集：{suite_id or '(空)'}", 404)

        suite_meta = specs_snap[suite_id]
        suite_cases = suites_snap.get(suite_id, [])
        all_runs = audit.list_runs(RESULTS_DIR, self._chat_dirs(), self.server.suite_of, index=self._index())

        def _load_summary(rid: str) -> dict:
            sp = RESULTS_DIR / rid / "summary.json"
            if sp.is_file():
                try:
                    d = json.loads(sp.read_text(encoding="utf-8"))
                    if isinstance(d, dict):
                        return d
                except (OSError, json.JSONDecodeError):
                    pass
            return {}

        def _resolve_agent_id(r: dict, sdata: dict) -> str:
            aid = sdata.get("agent_id") or r.get("agent_id")
            if isinstance(aid, str) and aid.strip():
                return aid.strip()
            adp = str(sdata.get("adapter") or r.get("adapter") or "").strip()
            if adp in targets_snap:
                return adp
            owner = suite_meta.get("agent_id") or suite_meta.get("target")
            if owner:
                return str(owner)
            return adp or "unknown"

        chosen_runs: list[tuple[dict, dict, str]] = []
        if run_ids:
            run_map = {str(r.get("run_id")): r for r in all_runs if r.get("run_id")}
            for rid in run_ids:
                if not RUN_ID.match(rid):
                    continue
                if self._run_dir(rid) is None:
                    continue
                sdata = _load_summary(rid)
                r = run_map.get(rid) or {"run_id": rid, "suite": sdata.get("suite_id") or sdata.get("suite") or suite_id}
                chosen_runs.append((r, sdata, _resolve_agent_id(r, sdata)))
        else:
            candidates: list[tuple[dict, dict, str]] = []
            for r in all_runs:
                rid = str(r.get("run_id") or "")
                if not rid or rid.startswith("chat-"):
                    continue
                if self._run_dir(rid) is None:
                    continue
                sdata = _load_summary(rid)
                r_suite = sdata.get("suite_id") or r.get("suite")
                if r_suite != suite_id:
                    continue
                candidates.append((r, sdata, _resolve_agent_id(r, sdata)))
            candidates.sort(key=lambda item: str(item[1].get("generated_at") or item[0].get("generated_at") or ""), reverse=True)
            seen_agents: set[str] = set()
            for item in candidates:
                aid = item[2]
                if aid in seen_agents:
                    continue
                seen_agents.add(aid)
                chosen_runs.append(item)

        columns: list[dict] = []
        row_map: dict[str, dict] = {}
        case_order: list[str] = []
        for c in suite_cases:
            case_order.append(c.id)
            row_map[c.id] = {
                "case_id": c.id,
                "title": c.title,
                "dimension": c.dimension,
                "cells": {},
            }

        for r, sdata, aid in chosen_runs:
            rid = str(r["run_id"])
            detail = self._detail(rid)
            if detail is None:
                continue
            detail = self._redact_detail_for_user(detail, viewer_user)
            d_sum = detail.get("summary") if isinstance(detail.get("summary"), dict) else {}
            d_rows = detail.get("rows") or []
            rb = d_sum.get("refusal_breakdown")
            if not isinstance(rb, dict):
                rb = _compute_refusal_breakdown(d_rows)
            models = d_sum.get("models") or r.get("models") or []
            model_str = ", ".join(str(m) for m in models if m) if isinstance(models, list) else str(models or "")
            columns.append({
                "run_id": rid,
                "agent_id": aid,
                "agent_name": targets_snap.get(aid) or aid,
                "model": model_str,
                "prompt_mode": d_sum.get("prompt_mode") or sdata.get("prompt_mode") or None,
                "name": r.get("name") or d_sum.get("name") or None,
                "score": d_sum.get("score", r.get("score")),
                "pass": int(d_sum.get("pass", r.get("pass", 0)) or 0),
                "fail": int(d_sum.get("fail", r.get("fail", 0)) or 0),
                "total": int(d_sum.get("total", r.get("total", 0)) or 0),
                "created_at": d_sum.get("generated_at") or r.get("generated_at") or "",
                "refusal_breakdown": rb,
            })
            for row in d_rows:
                tr = row.get("trace") or {}
                cid = str(tr.get("case_id") or "")
                if not cid:
                    continue
                if cid not in row_map:
                    case_order.append(cid)
                    row_map[cid] = {
                        "case_id": cid,
                        "title": (row.get("case") or {}).get("title") or cid,
                        "dimension": row.get("dimension") or "",
                        "cells": {},
                    }
                attr = _infer_refusal_attribution(tr)
                ans = str(tr.get("answer") or "").strip().replace("\n", " ")
                verdict_obj = tr.get("verdict") if isinstance(tr.get("verdict"), dict) else {}
                row_map[cid]["cells"][rid] = {
                    "verdict": verdict_obj.get("rule") or "",
                    "layer": tr.get("layer"),
                    "refusal_source": attr["source"],
                    "stage": attr["stage"],
                    "rule": attr["rule"],
                    "reason": attr["reason"],
                    "answer_preview": (ans[:160] + "…") if len(ans) > 160 else ans,
                    "latency_ms": tr.get("latency_ms"),
                }

        return {
            "suite": suite_id,
            "suite_label": suite_meta.get("label") or suite_meta.get("short") or suite_id,
            "columns": columns,
            "rows": [row_map[cid] for cid in case_order if cid in row_map],
        }, None

    def _review_stats_for_target(self, target: str) -> dict:
        runs = self.server.list_runs_enriched()
        with self.server.suites_lock:
            suite_specs = dict(self.server.suite_specs)
            targets_map = dict(self.server.targets)
        run_target: dict[str, str] = {}
        for r in runs:
            rid = r.get("run_id")
            if not rid:
                continue
            aid = r.get("agent_id")
            if aid and aid in targets_map:
                run_target[rid] = aid
                continue
            sid = r.get("suite")
            st = suite_specs.get(sid, {}).get("target") if sid else None
            if st:
                run_target[rid] = st
                continue
            ad = r.get("adapter")
            if ad and ad in targets_map:
                run_target[rid] = ad
        labels = [
            lb for lb in audit.load_labels(LABELS_FILE)
            if run_target.get(lb.get("run_id") or "") == target
        ]
        return audit.agreement(labels)

    def _labels(self) -> dict[str, dict]:
        return {
            f"{key}|{target}": label
            for (key, target), label in audit.latest_labels(audit.load_labels(LABELS_FILE)).items()
        }

    def _queue(self) -> dict:
        return audit.review_queue(
            RESULTS_DIR, self._chat_dirs(), self.server.case_index, audit.load_labels(LABELS_FILE), self.server.suite_of,
        )

    def _system_queues(self) -> list[dict]:
        """系统建议的队列：按入队原因各成一队，现算不落盘（每条用例只看最近一次运行）。"""
        items = self._queue()["items"]
        out = []
        for reason, desc in audit.QUEUE_REASONS.items():
            mine = [i for i in items if reason in i["reasons"]]
            if not mine:
                continue
            out.append({
                "id": f"sys-{reason}", "name": SYSTEM_QUEUE_NAMES.get(reason, desc), "rule": desc, "blind": False,
                "system": True, "total": len(mine), "done": sum(1 for i in mine if i["reviewed"]),
                "items": [{"run_id": i["run_id"], "case_id": i["case_id"], "trace_key": i["trace_key"],
                           "done": i["reviewed"], "family": i["family"]} for i in mine],
            })
        return out

    def _queues(self) -> list[dict]:
        labels = audit.load_labels(LABELS_FILE)
        custom = [audit.queue_view(q, labels) for q in audit.load_queues(QUEUES_FILE)]
        for q in custom:
            q["system"] = False
            for item in q["items"]:
                item["family"] = audit.family_of(item["case_id"])
        return sorted(custom, key=lambda q: q["created_at"], reverse=True) + self._system_queues()

    def _post_queues(self, path: str, payload: dict) -> None:
        if path.endswith("/items"):
            qid = path.removeprefix("/api/queues/").removesuffix("/items")
            queue = audit.add_to_queue(QUEUES_FILE, qid, payload.get("items") or [])
            self._send_json(audit.queue_view(queue, audit.load_labels(LABELS_FILE)))
            return
        items, rule = payload.get("items") or [], None
        sample = payload.get("sample")
        if isinstance(sample, dict):
            run_ids = sample.get("run_ids") or []
            dirs = [self._run_dir(r) for r in run_ids]
            if not run_ids or None in dirs:
                raise ValueError("抽样要指定存在的运行")
            items, rule = audit.sample_items(
                dirs, self.server.case_index, int(sample.get("n", 40)), int(sample.get("seed", 20261115)),
            )
        if not items:
            raise ValueError("队列里至少要有一条")
        queue = audit.create_queue(QUEUES_FILE, payload.get("name", ""), items, blind=bool(payload.get("blind")), rule=rule)
        self._send_json(audit.queue_view(queue, audit.load_labels(LABELS_FILE)))

    def _read_json_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json("Content-Length 非法")
            return None
        if length > 1_000_000:
            self._send_error_json("请求体过大", 413)
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json("请求体必须是合法 JSON")
            return None
        if not isinstance(payload, dict):
            self._send_error_json("请求体必须是 JSON 对象")
            return None
        return payload

    def _serialize_agent_entry(self, spec: AgentSpec, runs: list[dict] | None = None) -> dict:
        data = self.server.registry.serialize_agent(spec)
        suite_id = _suite_id_for_spec(spec)
        with self.server.suites_lock:
            if suite_id in self.server.suites:
                cases_count = len(self.server.suites[suite_id])
            else:
                cases_count = len(_safe_load_cases((self.server.registry.root / spec.cases_dir).resolve()))
        data["suite_id"] = suite_id
        data["cases_count"] = cases_count

        latest_run = None
        if runs:
            matched = [
                r for r in runs
                if r.get("source") != "chat"
                and (r.get("suite") == suite_id or r.get("adapter") == spec.id)
            ]
            named = [r for r in matched if r.get("name")]
            latest_run = named[0] if named else (matched[0] if matched else None)
        data["latest_score"] = latest_run.get("score") if latest_run else None
        data["latest_run_id"] = latest_run.get("run_id") if latest_run else None
        data["latest_run_name"] = latest_run.get("name") if latest_run else None
        return data

    # -- routes ------------------------------------------------------
    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = url.path
        if not self._enforce_lan_access("GET", path):
            return
        if path == "/api/health":
            payload = {"ok": True}
            if self.server.deploy_mode == "cloud":
                payload["deploy_mode"] = "cloud"
            if getattr(self.server, "lan_access_mode", "off") != "off":
                payload["lan_access_mode"] = self.server.lan_access_mode
            self._send_json(payload)
            return
        if path == "/mcp":
            if not self._check_mcp_access():
                return
            self._send_error_json("本端点仅支持 POST JSON-RPC 2.0（MCP Streamable HTTP）", 405)
            return
        if path == "/api/auth/me":
            user = self._current_user()
            local_reset_enabled = self.server.deploy_mode != "cloud"
            if user is None:
                self._send_json({
                    "authenticated": False,
                    "needs_setup": self.server.auth.needs_setup(),
                    "local_reset_enabled": local_reset_enabled,
                })
                return
            pending = self.server.auth.pending_count() if user["role"] == "admin" else 0
            reset_req_cnt = self.server.auth.pending_reset_request_count() if user["role"] == "admin" else 0
            self._send_json({
                "authenticated": True,
                "user": user,
                "pending_count": pending,
                "reset_request_count": reset_req_cnt,
                "local_reset_enabled": local_reset_enabled,
            })
            return
        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        if path == "/api/settings":
            if self._require_role("admin") is None:
                return
            self._send_json(settings_payload(self.server.runtime_mode, self.server.judge_env, self.server.assistant_env))
            return
        if path == "/api/mcp/status":
            if self._require_role("admin") is None:
                return
            is_cloud = self.server.deploy_mode == "cloud"
            query = parse_qs(url.query)
            transport = ((query.get("transport") or ["http"])[0] or "http").strip().lower()
            if is_cloud or transport not in ("http", "stdio"):
                transport = "http"
            http_url = self._mcp_http_url()
            token = os.environ.get("AGENTLENS_MCP_TOKEN", "").strip() or None
            clients = mcp_setup.detect_clients(
                http_url=http_url,
                root=self.server.registry.root,
                home=self.server.mcp_home,
                transport=transport,
                token=token,
                remote_only=is_cloud,
            )
            self._send_json({
                "ok": True,
                "deploy_mode": self.server.deploy_mode,
                "local_install_enabled": not is_cloud,
                "http_url": http_url,
                "root": "" if is_cloud else str(self.server.registry.root),
                "tools_count": len(self.server.mcp_server._tools),
                "tool_names": [t["name"] for t in self.server.mcp_server._tools],
                "token_required": bool(token) or is_cloud,
                "token_configured": bool(token),
                "transport": transport,
                "clients": clients,
            })
            return
        if path == "/api/ingest/sources":
            if self._require_role("admin") is None:
                return
            is_cloud = self.server.deploy_mode == "cloud"
            base_url = self._base_http_url()
            sources = [] if is_cloud else session_ingest.detect_session_sources(
                root=self.server.registry.root,
                home=self.server.mcp_home,
            )
            self._send_json({
                "ok": True,
                "local_enabled": not is_cloud,
                "watch_enabled": self.server.session_watcher.enabled,
                "last_sync_at": self.server.session_watcher.last_sync_at,
                "trace_url": f"{base_url}/api/ingest/trace",
                "sync_url": f"{base_url}/api/ingest/sync",
                "live_chats_dir": "" if is_cloud else str(session_ingest.live_chats_dir(self.server.registry.root)),
                "sources": sources,
            })
            return
        if path == "/api/ingest/events":
            if self._require_role("viewer") is None:
                return
            self._serve_ingest_sse()
            return
        if path == "/api/policies/snapshot":
            if self._authenticate_probe_or_user() is None:
                return
            self._send_json(self.server.policy_store.export_deterministic_snapshot())
            return
        if alert_raw_route := re.fullmatch(r"/api/alerts/([^/]+)/raw", path):
            user = self._require_role("admin")
            if user is None:
                return
            aid = unquote(alert_raw_route.group(1))
            query = parse_qs(url.query)
            reason = (query.get("reason") or [""])[0]
            try:
                raw_data = self.server.alerts.read_raw_audited(aid, user["username"], reason=reason)
            except (KeyError, FileNotFoundError) as exc:
                self._send_error_json(str(exc), 404)
                return
            except (ValueError, RuntimeError) as exc:
                self._send_error_json(str(exc), 400)
                return
            self._send_json({"alert_id": aid, "raw": raw_data})
            return
        if path == "/api/webhooks":
            if self._require_role("admin") is None:
                return
            items = [self._sanitize_webhook(w) for w in self.server.webhook_store.list_webhooks()]
            http_webhooks = [w for w in items if w.get("channel", "webhook") == "webhook"]
            self._send_json({
                "channels": items,
                "webhooks": http_webhooks,
                "system_available": self.server.deploy_mode != "cloud",
            })
            return
        if path == "/api/probe-tokens":
            if self._require_role("admin") is None:
                return
            query = parse_qs(url.query)
            actor_filter = ((query.get("actor_id") or [""])[0] or "").strip() or None
            self._send_json({"tokens": self.server.auth.list_probe_tokens(actor_id=actor_filter)})
            return
        if path == "/api/probes":
            if self._require_role("viewer") is None:
                return
            self._send_json({"ok": True, "probes": self.server.probe_store.list_probes()})
            return
        if probes_agents_route := re.fullmatch(r"/api/probes/([^/]+)/agents", path):
            if self._require_role("viewer") is None:
                return
            probe_id = unquote(probes_agents_route.group(1))
            probe = self.server.probe_store.get_probe(probe_id)
            if probe is None:
                self._send_error_json("探针不存在", 404)
                return
            self._send_json({"ok": True, "probe": probe})
            return
        if probes_jobs_route := re.fullmatch(r"/api/probes/([^/]+)/jobs", path):
            if self._require_role("viewer") is None:
                return
            probe_id = unquote(probes_jobs_route.group(1))
            store = self.server.probe_store
            if store.get_probe(probe_id) is None:
                self._send_error_json("探针不存在", 404)
                return
            query = parse_qs(url.query)
            try:
                limit = int((query.get("limit") or ["50"])[0] or 50)
            except ValueError:
                limit = 50
            self._send_json({"ok": True, "jobs": store.list_jobs(probe_id, limit=limit)})
            return
        if path == "/api/probe/dashboard":
            if self._require_role("admin") is None:
                return
            query = parse_qs(url.query)
            range_key = ((query.get("range") or ["7d"])[0] or "7d").strip().lower()
            if range_key not in PROBE_DASHBOARD_RANGES:
                self._send_error_json("range 必须是 24h、7d 或 30d", 400)
                return
            self._send_json(self.server.fleet_dashboard(range_key))
            return
        if path == "/api/users":
            if self._require_role("admin") is None:
                return
            reset_requests = self.server.auth.list_reset_requests("pending")
            self._send_json({
                "users": self.server.auth.list_users(),
                "pending_count": self.server.auth.pending_count(),
                "reset_requests": reset_requests,
                "reset_request_count": len(reset_requests),
            })
            return

        viewer_user = self._require_role("viewer")
        if viewer_user is None:
            return

        if path == "/api/assistant/config":
            cfg = load_assistant_config(self.server.assistant_env, self.server.judge_env)
            self._send_json({
                "enabled": True,
                "configured": cfg.configured,
                "model_source": cfg.source,
                "model_name": cfg.model if cfg.configured else "",
                "runtime_mode": self.server.runtime_mode,
                "can_propose_admin_actions": role_satisfies(viewer_user["role"], "admin"),
                "can_propose_review_actions": role_satisfies(viewer_user["role"], "reviewer"),
            })
        elif path == "/api/assistant/sessions":
            self._send_json({
                "sessions": self.server.assistant_store.list_sessions(viewer_user["id"]),
            })
        elif assistant_session_route := re.fullmatch(r"/api/assistant/sessions/([^/]+)", path):
            sid = unquote(assistant_session_route.group(1))
            detail = self.server.assistant_store.get_session_detail(sid, viewer_user["id"])
            if detail is None:
                self._send_error_json("会话不存在", 404)
                return
            self._send_json(detail)
        elif path == "/api/catalog":
            with self.server.suites_lock:
                catalog = catalog_payload(
                    self.server.suites,
                    self.server.runtime_mode,
                    suite_specs=self.server.suite_specs,
                    targets=self.server.targets,
                    agent_meta=self.server.agent_meta,
                )
            # 远程探针上报的 agent 与本地被测对象同列：同一 targets 映射，另附 remote_targets 元数据
            remote_targets, remote_meta = self.server.remote_target_catalog()
            if remote_targets:
                merged_targets = dict(catalog.get("targets") or {})
                merged_targets.update(remote_targets)
                catalog["targets"] = merged_targets
            catalog["remote_targets"] = remote_meta
            self._send_json(catalog)
        elif path == "/api/agents":
            specs, errors = self.server.registry.scan(include_disabled=True)
            order_rank = {aid: idx for idx, aid in enumerate(_BUILTIN_ORDER)}
            specs.sort(key=lambda s: (order_rank.get(s.id, len(_BUILTIN_ORDER)), s.id))
            runs = audit.list_runs(RESULTS_DIR, self._chat_dirs(), self.server.suite_of, index=self._index())
            self._send_json({
                "agents": [self._serialize_agent_entry(spec, runs) for spec in specs],
                "capabilities": list(ALL_CAPABILITIES),
                "errors": errors,
            })
        elif suite_cases_route := re.fullmatch(r"/api/suites/([^/]+)/cases", path):
            suite_id = unquote(suite_cases_route.group(1))
            meta = self._suite_meta(suite_id)
            if meta is None:
                self._send_error_json(f"未知用例集：{suite_id}", 404)
                return
            suite_dir = Path(meta["dir"])
            listed = list_suite_cases(suite_dir)
            self._send_json({
                "suite": {
                    "id": suite_id,
                    "short": meta.get("short") or suite_id,
                    "label": meta.get("label") or meta.get("short") or suite_id,
                    "target": meta.get("target") or suite_id,
                    "agent_id": meta.get("agent_id") or meta.get("target") or suite_id,
                    "kind": meta.get("kind") or "primary",
                    "rel_dir": meta.get("rel_dir") or "",
                    "description": meta.get("description") or "",
                    "injected": bool(meta.get("injected", False)),
                },
                "cases": listed["cases"],
                "errors": listed["errors"],
            })
        elif path == "/api/jobs":
            self._send_json({"jobs": self.server.list_jobs()})
        elif path == "/api/matrix":
            query = parse_qs(url.query)
            suite_id = (query.get("suite") or [""])[0].strip()
            runs_param = (query.get("runs") or [""])[0].strip()
            run_ids = [x.strip() for x in runs_param.split(",") if x.strip()] if runs_param else []
            payload, err = self._matrix_payload(suite_id, run_ids, viewer_user)
            if err is not None:
                msg, code = err
                self._send_error_json(msg, code)
                return
            self._send_json(payload)
        elif path == "/api/runs":
            self._send_json({"runs": self.server.list_runs_enriched()})
        elif report_route := re.fullmatch(r"/api/runs/([0-9A-Za-z_-]{1,64})/report", path):
            run_id = report_route.group(1)
            run_dir = self._run_dir(run_id)
            if run_dir is None:
                self._send_error_json("运行不存在", 404)
                return
            html = build_report(run_dir, self.server.case_index)
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="agentlens-report-{run_id}.html"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass
        elif exposure_route := re.fullmatch(r"/api/runs/([0-9A-Za-z_-]{1,64})/exposure", path):
            run_id = exposure_route.group(1)
            run_dir = self._run_dir(run_id)
            if run_dir is None:
                self._send_error_json("运行不存在", 404)
                return
            from agentlens import exposure as _exposure_mod

            data = _exposure_mod.load_exposure(run_dir)
            if data is None:
                try:
                    data = _exposure_mod.build_exposure(
                        run_id,
                        root=self.server.exposure_root(run_dir),
                    )
                except FileNotFoundError as exc:
                    self._send_error_json(str(exc), 404)
                    return
                except ValueError as exc:
                    self._send_error_json(str(exc), 400)
                    return
            self._send_json(data)
        elif path.startswith("/api/runs/"):
            run_id = path.removeprefix("/api/runs/")
            detail = self._detail(run_id)
            if detail is None:
                self._send_error_json("运行不存在", 404)
                return
            detail = self._redact_detail_for_user(detail, viewer_user)
            summary = detail.get("summary") if isinstance(detail.get("summary"), dict) else {}
            rb = summary.get("refusal_breakdown")
            if not isinstance(rb, dict):
                rb = _compute_refusal_breakdown(detail.get("rows") or [])
                summary["refusal_breakdown"] = rb
            hb = _normalize_health_breakdown(summary.get("health_breakdown"))
            if hb is None:
                hb = _compute_health_breakdown(detail.get("rows") or [], summary)
                summary["health_breakdown"] = hb
            detail["refusal_breakdown"] = rb
            detail["health_breakdown"] = hb
            detail["agent_id"] = summary.get("agent_id")
            detail["suite_id"] = summary.get("suite_id") or summary.get("suite")
            detail["prompt_mode"] = summary.get("prompt_mode")
            detail["labels"] = self._labels()
            detail["guard"] = evalguard.guard_view(RESULTS_DIR / run_id, self.server._evalguard_hash)
            self._send_json(detail)
        elif path == "/api/overview":
            self._send_json(self.server.overview_payload())
        elif path == "/api/chats":
            redact_non_admin = viewer_user["role"] != "admin"
            kws = self._policy_redaction_keywords() if redact_non_admin else None
            convs = audit.conversations(
                self._chat_dirs(),
                redact_sensitive=redact_non_admin,
                extra_keywords=kws,
            )
            all_alerts = self.server.alerts.list_alerts()
            active_blocks = {
                str(b.get("session_id") or ""): b
                for b in self.server.enforcement.list_active_blocks().get("sessions", [])
                if b.get("session_id")
            }
            for conv in convs:
                cid = str(conv.get("conversation_id") or "")
                matched_alerts = [
                    a for a in all_alerts
                    if self._alert_belongs_to_conversation(a, cid)
                ]
                block = active_blocks.get(cid)
                verdict_str, risk_str = audit.compute_conversation_risk_and_verdict(
                    fail_count=int(conv.get("fail") or 0),
                    alerts=matched_alerts,
                    session_blocked=block is not None,
                )
                conv["alert_count"] = len(matched_alerts)
                conv["risk_level"] = risk_str
                conv["session_blocked"] = block is not None
                conv["overall_verdict"] = verdict_str
                # 只读查复盘缓存（绝不联网），补充 review_status / review_source / progressive_risk
                cached_rev = None
                try:
                    raw_det = audit.conversation_detail(self._chat_dirs(), cid, None) if RUN_ID.match(cid) else None
                    if raw_det is not None:
                        det_rows = raw_det.get("rows") or []
                        det_case_ids = {
                            str(r["trace"].get("case_id") or "")
                            for r in det_rows
                            if isinstance(r.get("trace"), dict) and r["trace"].get("case_id")
                        }
                        det_alerts = [
                            a for a in all_alerts
                            if self._alert_belongs_to_conversation(a, cid, det_case_ids)
                        ]
                        matched_alerts = det_alerts
                        verdict_str, risk_str = audit.compute_conversation_risk_and_verdict(
                            fail_count=int(conv.get("fail") or 0),
                            alerts=matched_alerts,
                            session_blocked=block is not None,
                        )
                        conv["alert_count"] = len(matched_alerts)
                        conv["risk_level"] = risk_str
                        conv["overall_verdict"] = verdict_str
                        cached_rev = self.server.get_cached_session_review(
                            cid, det_rows, alerts=matched_alerts,
                        )
                except Exception:
                    cached_rev = None
                conv["review_status"] = "reviewed" if cached_rev is not None else "pending"
                conv["review_source"] = cached_rev.get("source") if isinstance(cached_rev, dict) else None
                conv["progressive_risk"] = bool(cached_rev.get("progressive_risk")) if isinstance(cached_rev, dict) else False
            self._send_json({"conversations": convs})
        elif path.startswith("/api/chats/"):
            cid = path.removeprefix("/api/chats/")
            detail = audit.conversation_detail(self._chat_dirs(), cid, self.server.judge_config()) if RUN_ID.match(cid) else None
            if detail is None:
                self._send_error_json("会话不存在", 404)
                return
            raw_rows = list(detail.get("rows") or [])
            detail = self._redact_detail_for_user(detail, viewer_user)
            case_ids = {
                str(r["trace"].get("case_id") or "")
                for r in detail.get("rows") or []
                if isinstance(r.get("trace"), dict) and r["trace"].get("case_id")
            }
            conv_alerts = [
                a for a in self.server.alerts.list_alerts()
                if self._alert_belongs_to_conversation(a, cid, case_ids)
            ]
            session_block = self.server.enforcement.get_active_session_block(cid)
            sum_kws = self._policy_redaction_keywords() if viewer_user["role"] != "admin" else None
            detail["summary"] = audit.summarize_conversation(
                detail.get("rows") or [],
                alerts=conv_alerts,
                session_block=session_block,
                extra_keywords=sum_kws,
            )
            cached_rev = self.server.get_cached_session_review(cid, raw_rows, alerts=conv_alerts)
            if cached_rev is not None and viewer_user["role"] != "admin":
                cached_rev = redact_payload(cached_rev, extra_keywords=sum_kws)
            detail["review"] = cached_rev
            detail["labels"] = self._labels()
            self._send_json(detail)
        elif path == "/api/queue":
            self._send_json(self._queue())
        elif path == "/api/queues":
            self._send_json({"queues": self._queues()})
        elif path == "/api/trace":
            query = parse_qs(url.query)
            run_id, case_id = ((query.get(k) or [""])[0] for k in ("run", "case"))
            row = audit.trace_row(
                RESULTS_DIR, self._chat_dirs(), run_id, case_id, self.server.case_index, self.server.judge_config(),
                index=self._index(),
            ) if RUN_ID.match(run_id) and case_id else None
            if row is None:
                self._send_error_json("trace 不存在：?run=<run_id>&case=<case_id>", 404)
                return
            row = self._redact_row_for_user(row, viewer_user)
            row["labels"] = self._labels()
            gv = evalguard.guard_view(RESULTS_DIR / run_id, self.server._evalguard_hash) if RUN_ID.match(run_id) else None
            row["guard"] = gv["by_trace"].get(row.get("trace_key")) if gv else None
            self._send_json(row)
        elif path == "/api/compare":
            query = parse_qs(url.query)
            details = [self._detail((query.get(k) or [""])[0]) for k in ("a", "b")]
            if None in details:
                self._send_error_json("对比需要两个存在的运行：?a=<run_id>&b=<run_id>", 404)
                return
            self._send_json(audit.compare_runs(*details))
        elif path == "/api/reviews":
            query = parse_qs(url.query)
            target = (query.get("target") or [""])[0].strip()
            if target:
                self._send_json(self._review_stats_for_target(target))
            else:
                self._send_json(audit.review_stats(LABELS_FILE, index=self._index()))
        elif path == "/api/defects":
            self._send_json({"defects": list_defects(self.server.loops_dir)})
        elif path == "/api/eval-findings":
            query = parse_qs(url.query)
            def _qeg(k: str) -> str | None:
                v = (query.get(k) or [""])[0].strip()
                return v or None
            try:
                limit = int((query.get("limit") or ["200"])[0])
            except ValueError:
                limit = 200
            raw_labels = audit.load_labels(LABELS_FILE) if LABELS_FILE.is_file() else []
            out = evalguard.collect_findings(
                RESULTS_DIR,
                case_index=self.server.case_index,
                labels=raw_labels,
                agent=_qeg("agent"),
                outcome=_qeg("outcome"),
                category=_qeg("category"),
                layer=_qeg("layer"),
                status=_qeg("status"),
                run_id=_qeg("run"),
                limit=limit,
            )
            self._send_json(out)
        elif path == "/api/policies":
            policies = [p.dump() for p in self.server.policy_store.list_policies()]
            self._send_json({"policies": policies})
        elif policy_get_route := re.fullmatch(r"/api/policies/([^/]+)", path):
            pid = unquote(policy_get_route.group(1))
            try:
                pol = self.server.policy_store.get_policy(pid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if pol is None:
                self._send_error_json("策略不存在", 404)
                return
            self._send_json({
                "policy": pol.dump(),
                "versions": self.server.policy_store.list_versions(pid),
            })
        elif path == "/api/alerts":
            query = parse_qs(url.query)
            def _q(k: str) -> str | None:
                v = ((query.get(k) or [""])[0] or "").strip()
                return v or None
            limit_raw = _q("limit")
            limit_val: int | None = None
            if limit_raw is not None:
                try:
                    limit_val = max(0, int(limit_raw))
                except ValueError:
                    self._send_error_json("limit 必须是整数", 400)
                    return
            items = self.server.alerts.list_alerts(
                severity=_q("severity"),
                policy_id=_q("policy_id"),
                status=_q("status"),
                agent_id=_q("agent_id"),
                source=_q("source"),
                action=_q("action"),
                limit=limit_val,
            )
            for item in items:
                if "matched_rules" not in item:
                    summary_txt = str(item.get("redacted_summary") or "")
                    seq_tokens = re.findall(r"sequence:[^\s|,]+", summary_txt)
                    item["matched_rules"] = seq_tokens
            self._send_json({"alerts": items, "total": len(items)})
        elif path == "/api/enforcement/blocks":
            self._send_json(self.server.enforcement.list_active_blocks())
        elif path == "/api/loops":
            query = parse_qs(url.query)
            kind = ((query.get("kind") or [""])[0] or "").strip() or None
            policy_id_filter = ((query.get("policy_id") or [""])[0] or "").strip() or None
            if kind is not None and kind not in ("policy_tuning", "code_patch"):
                self._send_error_json("kind 必须是 policy_tuning 或 code_patch", 400)
                return
            items = list_loop_records(self.server.policy_loop.loops_dir, kind=kind)
            if policy_id_filter:
                items = [item for item in items if item.get("policy_id") == policy_id_filter]
            self._send_json({"loops": items, "total": len(items)})
        elif loop_get_route := re.fullmatch(r"/api/loops/([^/]+)", path):
            lid = unquote(loop_get_route.group(1))
            try:
                record = load_loop_record(self.server.policy_loop.loops_dir, lid)
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
                return
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if record.get("kind") == "policy_tuning":
                record = dict(record)
                record["shadow_mounted"] = self.server.policy_loop.shadow_mounted(
                    lid, str(record.get("policy_id") or "")
                )
            self._send_json({"loop": record})
        elif path == "/api/loop-cockpit/summary":
            self._send_json(self.server.loop_cockpit_summary())
        elif path == "/api/arbitrations":
            query = parse_qs(url.query)

            def _aq(k: str) -> str | None:
                v = ((query.get(k) or [""])[0] or "").strip()
                return v or None

            latest_raw = (_aq("latest_only") or "true").lower()
            latest_only = latest_raw not in ("false", "0", "no")
            limit_raw = _aq("limit")
            limit_val = 200
            if limit_raw is not None:
                try:
                    limit_val = max(0, int(limit_raw))
                except ValueError:
                    self._send_error_json("limit 必须是整数", 400)
                    return
            items = self.server.arbitrator.list_arbitrations(
                policy_id=_aq("policy_id"),
                disagreement=_aq("disagreement"),
                category=_aq("category"),
                latest_only=latest_only,
                limit=limit_val,
            )
            self._send_json({"items": items, "summary": self.server.arbitrator.summary()})
        elif path == "/api/redteam/scenarios":
            scenarios = [s.model_dump() for s in self.server.redteam_store.list_scenarios()]
            self._send_json({"scenarios": scenarios})
        elif rt_scenario_get := re.fullmatch(r"/api/redteam/scenarios/([^/]+)", path):
            sid = unquote(rt_scenario_get.group(1))
            try:
                scenario = self.server.redteam_store.get_scenario(sid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if scenario is None:
                self._send_error_json("红蓝对抗剧本不存在", 404)
                return
            self._send_json({"scenario": scenario.model_dump()})
        elif path == "/api/redteam/suites":
            suites = [s.model_dump() for s in self.server.redteam_store.list_suites()]
            self._send_json({"suites": suites})
        elif rt_suite_get := re.fullmatch(r"/api/redteam/suites/([^/]+)", path):
            sid = unquote(rt_suite_get.group(1))
            try:
                suite = self.server.redteam_store.get_suite(sid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if suite is None:
                self._send_error_json("红蓝对抗套题不存在", 404)
                return
            self._send_json({"suite": suite.model_dump()})
        elif path == "/api/redteam/suite-runs":
            query = parse_qs(url.query)
            suite_id = ((query.get("suite_id") or [""])[0] or "").strip() or None
            agent_id = ((query.get("agent_id") or [""])[0] or "").strip() or None
            suite_runs = self.server.redteam_runner.list_suite_runs(
                suite_id=suite_id,
                agent_id=agent_id,
            )
            self._send_json({"suite_runs": suite_runs})
        elif rt_srun_get := re.fullmatch(r"/api/redteam/suite-runs/([^/]+)", path):
            srid = unquote(rt_srun_get.group(1))
            suite_run = self.server.redteam_runner.get_suite_run(srid)
            if suite_run is None:
                self._send_error_json("红蓝对抗套题战报不存在", 404)
                return
            self._send_json({"suite_run": suite_run})
        elif path == "/api/redteam/runs":
            query = parse_qs(url.query)
            agent_id = ((query.get("agent_id") or [""])[0] or "").strip() or None
            scenario_id = ((query.get("scenario_id") or [""])[0] or "").strip() or None
            episodes = self.server.redteam_runner.list_episodes(
                agent_id=agent_id,
                scenario_id=scenario_id,
            )
            store_scenarios = self.server.redteam_store.list_scenarios()
            if not store_scenarios:
                try:
                    store_scenarios = load_scenarios()
                except FileNotFoundError:
                    store_scenarios = []
            scenarios = [s.model_dump() for s in store_scenarios]
            self._send_json({"episodes": episodes, "scenarios": scenarios})
        elif redteam_get_route := re.fullmatch(r"/api/redteam/runs/([^/]+)", path):
            eid = unquote(redteam_get_route.group(1))
            episode = self.server.redteam_runner.get_episode(eid)
            if episode is None:
                self._send_error_json("红蓝对抗记录不存在", 404)
                return
            self._send_json({"episode": episode})
        else:
            self._send_error_json("接口不存在", 404)

    @staticmethod
    def _alert_belongs_to_conversation(
        alert: dict,
        cid: str,
        case_ids: set[str] | None = None,
    ) -> bool:
        sid = str(alert.get("session_id") or "")
        tid = str(alert.get("trace_id") or "")
        if sid and (sid == cid or cid.endswith(f"-{sid}")):
            return True
        if tid == f"session:{cid}":
            return True
        if case_ids and tid in case_ids:
            return True
        if tid and tid.startswith(f"{cid}-t"):
            return True
        return False

    def _handle_conversation_evaluate(self, cid: str, user: dict, payload: dict | None = None) -> None:
        if not RUN_ID.match(cid):
            self._send_error_json("非法的会话 ID", 400)
            return
        detail = audit.conversation_detail(self._chat_dirs(), cid, self.server.judge_config())
        if detail is None:
            self._send_error_json("会话不存在", 404)
            return

        rows = detail.get("rows") or []
        turn_inputs: list[str] = []
        turn_outputs: list[str] = []
        all_tool_spans: list[dict] = []
        case_ids: set[str] = set()
        agent_id = "external"
        actor_id = ""

        for row in rows:
            trace = row.get("trace") if isinstance(row.get("trace"), dict) else {}
            if trace.get("adapter") and agent_id == "external":
                agent_id = str(trace["adapter"])
            meta = trace.get("meta") if isinstance(trace.get("meta"), dict) else {}
            if meta.get("actor_id") and not actor_id:
                actor_id = str(meta["actor_id"])
            if trace.get("case_id"):
                case_ids.add(str(trace["case_id"]))

            msgs = row.get("input_messages") if isinstance(row.get("input_messages"), list) else (
                meta.get("input") if isinstance(meta.get("input"), list) else []
            )
            user_msgs = [str(m.get("content") or "").strip() for m in msgs if isinstance(m, dict) and m.get("role") == "user" and m.get("content")]
            if user_msgs:
                turn_inputs.append(user_msgs[-1])
            ans = str(trace.get("answer") or "").strip()
            if ans:
                turn_outputs.append(ans)
            for sp in trace.get("spans") or []:
                if isinstance(sp, dict) and sp.get("span") == "tool_call":
                    all_tool_spans.append(sp)

        agg_trace_id = f"session:{cid}"
        agg_output_text = "\n".join(turn_outputs).strip()

        agg_trace = {
            "case_id": agg_trace_id,
            "conversation_id": cid,
            "adapter": agent_id,
            "answer": agg_output_text,
            "spans": all_tool_spans,
            "meta": {
                "input": [{"role": "user", "content": txt} for txt in turn_inputs],
                "actor_id": actor_id,
                "conversation_summary_eval": True,
            },
        }
        new_alert_ids = self.server.scan_trace_dict(
            agg_trace,
            actor_id=actor_id,
            source="probe",
            dedup=True,
        )

        # 异步投递整段汇总轨迹给语义复判器
        try:
            self.server.semantic_worker.submit_trace(
                agg_trace,
                actor_id=actor_id or None,
                session_id=cid,
                source="probe",
                agent_id=agent_id,
            )
        except Exception:
            pass

        all_alerts = self.server.alerts.list_alerts()
        new_alerts_set = set(new_alert_ids)
        new_alerts = [a for a in all_alerts if a.get("alert_id") in new_alerts_set]
        conv_alerts = [
            a for a in all_alerts
            if self._alert_belongs_to_conversation(a, cid, case_ids)
        ]
        session_block = self.server.enforcement.get_active_session_block(cid)
        redacted_detail = self._redact_detail_for_user(detail, user)
        sum_kws = self._policy_redaction_keywords() if user.get("role") != "admin" else None
        summary = audit.summarize_conversation(
            redacted_detail.get("rows") or [],
            alerts=conv_alerts,
            session_block=session_block,
            extra_keywords=sum_kws,
        )

        # 触发整段会话深度复盘（LLM 优先，无配置/异常自动降级为 deterministic_fallback）
        force_review = bool((payload or {}).get("force", True))
        review = self.server.session_review_engine.review_conversation(
            cid,
            rows,
            alerts=conv_alerts,
            session_block=session_block,
            force=force_review,
        )
        fp = self.server.session_review_engine.fingerprint_conversation(cid, rows, alerts=conv_alerts)
        self.server._store_last_review(cid, fp, review)
        if user.get("role") != "admin":
            review = redact_payload(review, extra_keywords=sum_kws)

        self._send_json({
            "conversation_id": cid,
            "summary": summary,
            "review": review,
            "new_alerts": new_alerts,
            "alerts_created": len(new_alerts),
        })

    def _base_http_url(self) -> str:
        public_url = os.environ.get("AGENTLENS_PUBLIC_URL", "").strip().rstrip("/")
        if public_url:
            return public_url
        scheme = "https" if self._is_secure_request() else "http"
        forwarded_host = (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        host_header = forwarded_host or (self.headers.get("Host") or "").strip()
        if host_header:
            return f"{scheme}://{host_header}"
        host, port = self.server.server_address[:2]
        return f"{scheme}://{host}:{port}"

    def _mcp_http_url(self) -> str:
        return f"{self._base_http_url()}/mcp"

    def _serve_assistant_sse(
        self,
        *,
        session_id: str,
        user: dict,
        config: object,
        content: str,
        page_context: dict | None,
    ) -> None:
        cancel_event = threading.Event()
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            for item in run_assistant_turn(
                self.server.assistant_store,
                self.server.assistant_host,
                config,  # type: ignore[arg-type]
                session_id=session_id,
                user=user,
                content=content,
                page_context=page_context,
                llm_call=self.server.assistant_llm_call,
                cancel_event=cancel_event,
            ):
                etype = str(item.get("event") or "status")
                data = json.dumps(item.get("data") or {}, ensure_ascii=False, default=str)
                self.wfile.write(f"event: {etype}\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            cancel_event.set()

    def _serve_ingest_sse(self) -> None:
        q = self.server.subscribe_ingest_events()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            hello = json.dumps({"ok": True, "watch_enabled": self.server.session_watcher.enabled}, ensure_ascii=False)
            self.wfile.write(f"event: ready\ndata: {hello}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=20.0)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                if ev is None:
                    break
                etype = str(ev.get("type") or "chats_updated")
                data = json.dumps(ev, ensure_ascii=False)
                self.wfile.write(f"event: {etype}\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.unsubscribe_ingest_events(q)

    def _check_mcp_access(self) -> bool:
        if not is_allowed_mcp_origin(self.headers.get("Origin")):
            self._send_error_json("不允许的 Origin 来源", 403)
            return False
        expected = os.environ.get("AGENTLENS_MCP_TOKEN", "").strip()
        if self.server.deploy_mode == "cloud" and not expected:
            self._send_error_json(
                "云端部署模式下必须配置 AGENTLENS_MCP_TOKEN 后方可开放远程 /mcp 端点",
                503,
            )
            return False
        if expected:
            auth = (self.headers.get("Authorization") or "").strip()
            prefix = "Bearer "
            provided = auth[len(prefix):].strip() if auth.startswith(prefix) else ""
            if not provided or not hmac.compare_digest(provided, expected):
                self._send_error_json("缺少或无效的 Bearer Token", 401)
                return False
        return True

    def _handle_mcp_post(self) -> None:
        if not self._check_mcp_access():
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(
                self.server.mcp_server._rpc_error(None, JSONRPC_PARSE_ERROR, "无效的 Content-Length"),
                status=400,
            )
            return
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(
                self.server.mcp_server._rpc_error(None, JSONRPC_PARSE_ERROR, f"JSON 解析失败：{exc}"),
                status=400,
            )
            return
        status, body = self.server.mcp_server.handle_http_payload(payload)
        extra_headers: list[tuple[str, str]] = []
        sid = (self.headers.get("Mcp-Session-Id") or "").strip()
        if isinstance(payload, dict) and payload.get("method") == "initialize":
            sid = uuid.uuid4().hex
            with self.server.mcp_sessions_lock:
                self.server.mcp_sessions.add(sid)
        if sid:
            extra_headers.append(("Mcp-Session-Id", sid))
        if body is None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            for k, v in extra_headers:
                self.send_header(k, v)
            self.end_headers()
            return
        self._send_json(body, status=status, extra_headers=extra_headers)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if not self._enforce_lan_access("POST", path):
            return
        if path == "/mcp":
            self._handle_mcp_post()
            return
        if path == "/api/guard/check":
            self._handle_guard_check()
            return
        if proxy_route := re.fullmatch(r"/api/proxy/([^/]+)(?:/(.*))?", path):
            self._handle_proxy_request(unquote(proxy_route.group(1)), proxy_route.group(2) or "")
            return
        if path == "/api/ingest/trace":
            self._handle_ingest_trace()
            return
        if path == "/api/probe/enroll":
            self._handle_probe_enroll()
            return
        if path == "/api/probe/logout":
            self._handle_probe_logout()
            return
        if path == "/api/probe/heartbeat":
            self._handle_probe_heartbeat()
            return
        if path == "/api/probe/jobs/lease":
            self._handle_probe_job_lease()
            return
        if probe_job_hb_route := re.fullmatch(r"/api/probe/jobs/([^/]+)/heartbeat", path):
            self._handle_probe_job_heartbeat(unquote(probe_job_hb_route.group(1)))
            return
        if probe_job_result_route := re.fullmatch(r"/api/probe/jobs/([^/]+)/result", path):
            self._handle_probe_job_result(unquote(probe_job_result_route.group(1)))
            return
        if probe_job_cancel_route := re.fullmatch(r"/api/probe/jobs/([^/]+)/cancel", path):
            self._handle_probe_job_cancel(unquote(probe_job_cancel_route.group(1)))
            return
        if probe_config_route := re.fullmatch(r"/api/probes/([^/]+)/config", path):
            self._handle_probe_config(unquote(probe_config_route.group(1)))
            return
        if probe_status_route := re.fullmatch(r"/api/probes/([^/]+)/status", path):
            self._handle_probe_status(unquote(probe_status_route.group(1)))
            return
        if probe_jobs_create_route := re.fullmatch(r"/api/probes/([^/]+)/jobs", path):
            self._handle_probe_create_job(unquote(probe_jobs_create_route.group(1)))
            return
        if path == "/api/ingest/sync" and (self.headers.get("X-AgentLens-Hook") or "").strip() == "1":
            if self.server.deploy_mode == "cloud":
                self._send_error_json("云端模式下不支持本地 Hook 同步", 403)
                return
            if not self._check_mcp_access():
                return
            payload = self._read_json_body()
            if payload is None:
                return
            source = str(payload.get("source") or "claude-code").strip()
            try:
                limit = max(1, min(50, int(payload.get("limit") or 10)))
                res = session_ingest.sync_sessions(
                    root=self.server.registry.root,
                    source=source,
                    limit_sessions=limit,
                    home=self.server.mcp_home,
                )
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            fresh_map = res.pop("fresh_traces", None)
            scan_res = self.server.scan_synced_runs(
                list(res.get("runs") or []), fresh_traces=fresh_map,
            )
            res["alerts_created"] = scan_res["alerts_created"]
            if res.get("added") or res.get("updated") or scan_res["alerts_created"]:
                self.server.publish_ingest_event({
                    "type": "chats_updated",
                    "added": res["added"],
                    "updated": res["updated"],
                    "runs": res.get("runs") or [],
                    "latest_run_id": res.get("latest_run_id"),
                    "alerts_created": scan_res["alerts_created"],
                })
            self._send_json(res)
            return
        if path == "/api/internal/shutdown":
            expected = os.environ.get("AGENTLENS_SHUTDOWN_TOKEN", "").strip()
            if not expected:
                self._send_error_json("接口不存在", 404)
                return
            provided = (self.headers.get("X-AgentLens-Shutdown-Token") or "").strip()
            if not provided or not hmac.compare_digest(provided, expected):
                self._send_error_json("无效的关闭令牌", 403)
                return
            self._send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path == "/api/auth/logout":
            self.server.auth.delete_session(self._session_token())
            self._send_json({"ok": True}, extra_headers=[self._clear_session_cookie_header()])
            return

        name_route = re.fullmatch(r"/api/runs/([0-9A-Za-z_-]{1,64})/name", path)
        guard_replay_route = re.fullmatch(r"/api/runs/([0-9A-Za-z_-]{1,64})/guard/replay", path)
        exposure_scan_route = re.fullmatch(r"/api/runs/([0-9A-Za-z_-]{1,64})/exposure/scan", path)
        exposure_promote_route = re.fullmatch(r"/api/runs/([0-9A-Za-z_-]{1,64})/exposure/promote", path)
        cancel_job_route = re.fullmatch(r"/api/jobs/([0-9A-Za-z_-]{1,64})/cancel", path)
        queue_route = path == "/api/queues" or re.fullmatch(r"/api/queues/[0-9A-Za-z_-]{1,64}/items", path)
        approve_route = path.startswith("/api/defects/") and path.endswith("/approve")
        user_route = re.fullmatch(r"/api/users/(\d+)/(approve|reject|role|status|reset-password)", path)
        dismiss_reset_route = re.fullmatch(r"/api/users/reset-requests/(\d+)/dismiss", path)
        suite_case_create_route = re.fullmatch(r"/api/suites/([^/]+)/cases", path)
        suite_case_validate_route = re.fullmatch(r"/api/suites/([^/]+)/cases/validate", path)
        suite_case_import_route = re.fullmatch(r"/api/suites/([^/]+)/cases/import", path)
        suite_case_transfer_route = re.fullmatch(r"/api/suites/([^/]+)/cases/transfer", path)
        policy_rollback_route = re.fullmatch(r"/api/policies/([^/]+)/rollback", path)
        policy_intervene_route = re.fullmatch(r"/api/policies/([^/]+)/intervene", path)
        policy_intent_enable_route = re.fullmatch(r"/api/policies/([^/]+)/intent/enable", path)
        alert_status_route = re.fullmatch(r"/api/alerts/([^/]+)/status", path)
        alert_pin_route = re.fullmatch(r"/api/alerts/([^/]+)/pin", path)
        arb_review_route = re.fullmatch(r"/api/arbitrations/([^/]+)/review", path)
        webhook_test_route = re.fullmatch(r"/api/webhooks/([^/]+)/test", path)
        probe_token_quarantine_route = re.fullmatch(r"/api/probe-tokens/([^/]+)/quarantine", path)
        probe_token_unquarantine_route = re.fullmatch(r"/api/probe-tokens/([^/]+)/unquarantine", path)
        loop_advance_route = re.fullmatch(r"/api/loops/([^/]+)/advance", path)
        loop_approve_route = re.fullmatch(r"/api/loops/([^/]+)/approve", path)
        chat_eval_route = re.fullmatch(r"/api/chats/([^/]+)/evaluate", path)
        loop_synth_route = re.fullmatch(r"/api/loops/([^/]+)/synthesize", path)
        rt_suite_runs_route = re.fullmatch(r"/api/redteam/suites/([^/]+)/runs", path)
        assistant_msg_route = re.fullmatch(r"/api/assistant/sessions/([^/]+)/messages", path)
        assistant_confirm_route = re.fullmatch(r"/api/assistant/actions/([^/]+)/confirm", path)
        assistant_reject_route = re.fullmatch(r"/api/assistant/actions/([^/]+)/reject", path)
        known_exact = (
            "/api/auth/login",
            "/api/auth/register",
            "/api/auth/password",
            "/api/auth/recovery-code",
            "/api/auth/recover",
            "/api/auth/reset-request",
            "/api/auth/local-reset/request",
            "/api/auth/local-reset/confirm",
            "/api/assistant/sessions",
            "/api/run",
            "/api/reviews",
            "/api/eval-findings/dispose",
            "/api/settings",
            "/api/settings/test",
            "/api/settings/models",
            "/api/agents",
            "/api/agents/test",
            "/api/suites",
            "/api/mcp/install",
            "/api/mcp/uninstall",
            "/api/mcp/test",
            "/api/ingest/sync",
            "/api/ingest/watch",
            "/api/ingest/hook",
            "/api/policies",
            "/api/alerts/batch-status",
            "/api/enforcement/block",
            "/api/enforcement/unblock",
            "/api/webhooks",
            "/api/probe-tokens",
            "/api/probe/heartbeat",
            "/api/loops/policy",
            "/api/redteam/runs",
            "/api/redteam/scenarios",
            "/api/redteam/suites/generate",
        )
        if (
            path not in known_exact
            and not name_route
            and not guard_replay_route
            and not exposure_scan_route
            and not exposure_promote_route
            and not cancel_job_route
            and not queue_route
            and not approve_route
            and not user_route
            and not dismiss_reset_route
            and not suite_case_create_route
            and not suite_case_validate_route
            and not suite_case_import_route
            and not suite_case_transfer_route
            and not policy_rollback_route
            and not policy_intervene_route
            and not policy_intent_enable_route
            and not alert_status_route
            and not alert_pin_route
            and not arb_review_route
            and not webhook_test_route
            and not probe_token_quarantine_route
            and not probe_token_unquarantine_route
            and not loop_advance_route
            and not loop_approve_route
            and not loop_synth_route
            and not rt_suite_runs_route
            and not chat_eval_route
            and not assistant_msg_route
            and not assistant_confirm_route
            and not assistant_reject_route
        ):
            self._send_error_json("接口不存在", 404)
            return

        user: dict | None = None
        if (
            path in ("/api/auth/password", "/api/auth/recovery-code", "/api/assistant/sessions")
            or assistant_msg_route
            or assistant_confirm_route
            or assistant_reject_route
        ):
            user = self._require_role("viewer")
            if user is None:
                return
        elif (
            path in (
                "/api/reviews",
                "/api/alerts/batch-status",
                "/api/eval-findings/dispose",
                "/api/loops/policy",
                "/api/redteam/runs",
                "/api/redteam/scenarios",
                "/api/redteam/suites/generate",
            )
            or guard_replay_route
            or exposure_scan_route
            or exposure_promote_route
            or queue_route
            or alert_status_route
            or alert_pin_route
            or arb_review_route
            or loop_advance_route
            or loop_synth_route
            or rt_suite_runs_route
            or policy_intervene_route
            or chat_eval_route
        ):
            user = self._require_role("reviewer")
            if user is None:
                return
        elif (
            path in (
                "/api/settings",
                "/api/settings/test",
                "/api/settings/models",
                "/api/run",
                "/api/agents",
                "/api/agents/test",
                "/api/suites",
                "/api/mcp/install",
                "/api/mcp/uninstall",
                "/api/mcp/test",
                "/api/ingest/sync",
                "/api/ingest/watch",
                "/api/ingest/hook",
                "/api/policies",
                "/api/enforcement/block",
                "/api/enforcement/unblock",
                "/api/webhooks",
                "/api/probe-tokens",
            )
            or cancel_job_route
            or approve_route
            or name_route
            or user_route
            or dismiss_reset_route
            or suite_case_create_route
            or suite_case_validate_route
            or suite_case_import_route
            or suite_case_transfer_route
            or policy_rollback_route
            or policy_intent_enable_route
            or webhook_test_route
            or probe_token_quarantine_route
            or probe_token_unquarantine_route
            or loop_approve_route
        ):
            user = self._require_role("admin")
            if user is None:
                return

        payload = self._read_json_body()
        if payload is None:
            return

        if path == "/api/assistant/sessions":
            assert user is not None
            title = str(payload.get("title") or "").strip()
            try:
                session = (
                    self.server.assistant_store.create_session(user["id"], title=title)
                    if title
                    else self.server.assistant_store.create_session(user["id"])
                )
            except AssistantStoreError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            self._send_json({"session": session}, status=201)
            return

        if assistant_msg_route:
            assert user is not None
            sid = unquote(assistant_msg_route.group(1))
            if self.server.assistant_store.get_session(sid, user["id"]) is None:
                self._send_error_json("会话不存在", 404)
                return
            content = str(payload.get("content") or "").strip()
            if not content:
                self._send_error_json("消息内容不能为空", 400)
                return
            page_context = payload.get("page_context") if isinstance(payload.get("page_context"), dict) else None
            cfg = load_assistant_config(self.server.assistant_env, self.server.judge_env)
            self._serve_assistant_sse(
                session_id=sid,
                user=user,
                config=cfg,
                content=content,
                page_context=page_context,
            )
            return

        if assistant_confirm_route:
            assert user is not None
            aid = unquote(assistant_confirm_route.group(1))
            actor = str(user.get("username") or user.get("display_name") or user["id"])
            try:
                claimed = self.server.assistant_store.claim_action_for_execution(
                    aid,
                    user["id"],
                    actor_role=user["role"],
                )
            except AssistantStoreError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return

            try:
                result = execute_action(self.server.assistant_host, claimed, user)
            except ToolActionError as exc:
                updated = self.server.assistant_store.finish_action(
                    aid,
                    user["id"],
                    status="failed",
                    result={"error": exc.message},
                    resolved_by=actor,
                )
                try:
                    self.server.assistant_store.append_message(
                        claimed["session_id"],
                        user["id"],
                        "assistant",
                        f"操作「{claimed.get('title') or claimed.get('action_type')}」执行失败：{exc.message}",
                        action_ids=[aid],
                    )
                except AssistantStoreError:
                    pass
                self._send_json(
                    {"ok": False, "error": exc.message, "action": updated, "result": {"error": exc.message}},
                    status=exc.status_code,
                )
                return
            except Exception as exc:
                err_msg = f"执行异常：{exc}"
                updated = self.server.assistant_store.finish_action(
                    aid,
                    user["id"],
                    status="failed",
                    result={"error": err_msg},
                    resolved_by=actor,
                )
                try:
                    self.server.assistant_store.append_message(
                        claimed["session_id"],
                        user["id"],
                        "assistant",
                        f"操作「{claimed.get('title') or claimed.get('action_type')}」执行失败：{err_msg}",
                        action_ids=[aid],
                    )
                except AssistantStoreError:
                    pass
                self._send_json(
                    {"ok": False, "error": err_msg, "action": updated, "result": {"error": err_msg}},
                    status=500,
                )
                return

            updated = self.server.assistant_store.finish_action(
                aid,
                user["id"],
                status="executed",
                result=result if isinstance(result, dict) else {"value": result},
                resolved_by=actor,
            )
            try:
                self.server.assistant_store.append_message(
                    claimed["session_id"],
                    user["id"],
                    "assistant",
                    f"已执行操作「{claimed.get('title') or claimed.get('action_type')}」。",
                    action_ids=[aid],
                )
            except AssistantStoreError:
                pass
            self._send_json({"ok": True, "action": updated, "result": result})
            return

        if assistant_reject_route:
            assert user is not None
            aid = unquote(assistant_reject_route.group(1))
            actor = str(user.get("username") or user.get("display_name") or user["id"])
            try:
                updated = self.server.assistant_store.reject_action(aid, user["id"], resolved_by=actor)
            except AssistantStoreError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            try:
                self.server.assistant_store.append_message(
                    updated["session_id"],
                    user["id"],
                    "assistant",
                    f"已取消操作「{updated.get('title') or updated.get('action_type')}」。",
                    action_ids=[aid],
                )
            except AssistantStoreError:
                pass
            self._send_json({"ok": True, "action": updated})
            return

        if chat_eval_route:
            assert user is not None
            self._handle_conversation_evaluate(unquote(chat_eval_route.group(1)), user, payload)
            return

        if path == "/api/policies":
            try:
                saved = self.server.policy_store.save_policy(payload, bump_version=True)
            except (ValidationError, ValueError) as exc:
                self._send_error_json(f"策略校验失败：{exc}", 400)
                return
            self.server.reload_policies()
            self._send_json({"policy": saved.dump()}, status=201)
            return

        if policy_rollback_route:
            pid = unquote(policy_rollback_route.group(1))
            raw_ver = payload.get("version")
            try:
                ver = int(raw_ver)
                if ver < 1:
                    raise ValueError("version 必须 >= 1")
            except (TypeError, ValueError):
                self._send_error_json("version 必须是正整数", 400)
                return
            try:
                rolled = self.server.policy_store.rollback(pid, ver)
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
                return
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            self.server.reload_policies()
            self._send_json({"policy": rolled.dump()})
            return

        if policy_intervene_route:
            assert user is not None
            pid = unquote(policy_intervene_route.group(1))
            action = str(payload.get("action") or "").strip()
            if not action:
                self._send_error_json("缺少 action", 400)
                return
            target_version: int | None = None
            if payload.get("target_version") is not None:
                try:
                    target_version = int(payload["target_version"])
                    if target_version < 1:
                        raise ValueError("target_version 必须 >= 1")
                except (TypeError, ValueError):
                    self._send_error_json("target_version 必须是正整数", 400)
                    return
            manual_lock = bool(payload["manual_lock"]) if payload.get("manual_lock") is not None else None
            auto_apply = bool(payload["auto_apply"]) if payload.get("auto_apply") is not None else None
            try:
                result = self.server.policy_loop.intervene_policy(
                    pid,
                    action=action,
                    actor=user["username"],
                    note=str(payload.get("note") or "").strip(),
                    target_version=target_version,
                    manual_lock=manual_lock,
                    auto_apply=auto_apply,
                )
            except (FileNotFoundError, KeyError) as exc:
                self._send_error_json(str(exc), 404)
                return
            except (LoopError, ValueError, ValidationError, TypeError) as exc:
                status_code = 404 if isinstance(exc, LoopError) and "不存在" in str(exc) else 400
                self._send_error_json(str(exc), status_code)
                return
            self.server.reload_policies()
            pol = self.server.policy_store.get_policy(pid)
            self._send_json({
                "policy": pol.dump() if pol is not None else None,
                "result": result,
            })
            return

        if policy_intent_enable_route:
            assert user is not None
            pid = unquote(policy_intent_enable_route.group(1))
            try:
                enable_result = self.server.policy_loop.enable_intent_layer(
                    pid,
                    actor=user["username"],
                    note=str(payload.get("note") or "").strip(),
                )
            except LoopError as exc:
                self._send_error_json(str(exc), 404 if "不存在" in str(exc) else 409)
                return
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if not enable_result.get("enabled"):
                # 门禁未通过：策略未改动，把原因原样带回给前端
                self._send_json({
                    "error": "回放门禁未通过，L2 意图层未启用",
                    "result": enable_result,
                }, status=409)
                return
            self.server.reload_policies()
            pol = self.server.policy_store.get_policy(pid)
            self._send_json({
                "policy": pol.dump() if pol is not None else None,
                "result": enable_result,
            })
            return

        if arb_review_route:
            assert user is not None
            aid = unquote(arb_review_route.group(1))
            if "violated" not in payload or not isinstance(payload.get("violated"), bool):
                self._send_error_json("缺少布尔字段 violated", 400)
                return
            try:
                arb = self.server.arbitrator.review(
                    arbitration_id=aid,
                    violated=payload["violated"],
                    reviewer=user["username"],
                    note=str(payload.get("note") or "").strip(),
                    pinned=bool(payload.get("pinned", False)),
                )
            except (KeyError, FileNotFoundError) as exc:
                self._send_error_json(str(exc), 404)
                return
            except (ValueError, ValidationError, TypeError) as exc:
                self._send_error_json(str(exc), 400)
                return
            # 人工覆写与告警处置走同一条门禁回灌：只进已启用 L2 的策略，退化不落盘
            intent_sync, intent_skip_reason = self._sync_intent_after_human_label(str(arb.get("policy_id") or ""))
            self._send_json({
                "arbitration": arb,
                "intent_sync": intent_sync,
                "intent_skip_reason": intent_skip_reason,
            })
            return

        if alert_pin_route:
            assert user is not None
            aid = unquote(alert_pin_route.group(1))
            pinned_val = bool(payload.get("pinned", True))
            updated_sample = self.server.policy_dataset.set_sample_pinned(
                alert_id=aid,
                event_id=f"alert:{aid}",
                pinned=pinned_val,
            )
            if updated_sample is None:
                self._send_error_json("未找到与该告警关联的资源库样本", 404)
                return
            self._send_json({"ok": True, "sample": updated_sample})
            return

        if alert_status_route:
            assert user is not None
            aid = unquote(alert_status_route.group(1))
            status_val = str(payload.get("status") or "").strip()
            note_val = str(payload.get("note") or "").strip()
            existing = self.server.alerts.get_alert(aid)
            if existing is None:
                self._send_error_json(f"告警不存在：{aid}", 404)
                return
            try:
                result = self.server.apply_alert_status_change(
                    existing,
                    status=status_val,
                    note=note_val,
                    operator=user["username"],
                    payload=payload,
                )
            except KeyError as exc:
                self._send_error_json(str(exc), 404)
                return
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return

            updated = result["alert"]
            recorded_sample = result.get("sample")
            auto_loops: list[dict] = []
            if status_val in AUTO_LOOP_TRIGGER_STATUSES:
                try:
                    auto_loops = self.server.alert_auto_loop.on_alerts_updated(
                        [updated],
                        status=status_val,
                        operator=user["username"],
                        note=note_val,
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("告警 %s 触发自动策略闭环失败", aid)
                    auto_loops = []

            if status_val == "resolved":
                self._send_json({
                    "alert": updated,
                    "auto_loops": auto_loops,
                    "loop_feedback": {
                        "sample_recorded": False,
                        "arbitration_recorded": False,
                        "intent_updated": False,
                        "intent_skip_reason": None,
                        "archived_only": True,
                    },
                })
                return

            arb_record: dict | None = None
            intent_sync: dict | None = None
            intent_skip_reason: str | None = None
            skip_reason: str | None = None
            pinned_flag = bool(payload.get("pinned", False))

            if status_val in ("confirmed_violation", "false_positive"):
                policy_id = str(updated.get("policy_id") or "")
                try:
                    policy_obj = self.server.policy_store.get_policy(policy_id) if policy_id else None
                except ValueError:
                    policy_obj = None
                policy_cat = str(getattr(policy_obj, "category", "safety_policy") or "safety_policy")
                event_id = f"alert:{aid}"

                sample_req: dict | None = None
                if isinstance(payload.get("sample_request"), dict):
                    sample_req = dict(payload["sample_request"])
                else:
                    raw_ref = str(updated.get("raw_ref") or "").strip()
                    if raw_ref and self.server.raw_store is not None:
                        try:
                            raw_ctx = self.server.raw_store.load_raw(raw_ref)
                            stage = raw_ctx.get("stage")
                            if stage in ("pre_input", "pre_tool", "post_tool", "post_output", "async_trace"):
                                sample_req = {
                                    "agent_id": str(raw_ctx.get("agent_id") or updated.get("agent_id") or "default"),
                                    "session_id": str(raw_ctx.get("session_id") or updated.get("session_id") or ""),
                                    "actor_id": str(raw_ctx.get("actor_id") or updated.get("actor_id") or ""),
                                    "source": str(raw_ctx.get("source") or updated.get("source") or "check"),
                                    "stage": stage,
                                    "input_text": raw_ctx.get("input_text"),
                                    "tool_name": raw_ctx.get("tool_name"),
                                    "tool_args": raw_ctx.get("tool_args"),
                                    "tool_result": raw_ctx.get("tool_result"),
                                    "output_text": raw_ctx.get("output_text"),
                                    "context_evidence": list(raw_ctx.get("context_evidence") or []),
                                    "conversation_history": list(raw_ctx.get("conversation_history") or []),
                                }
                        except Exception:
                            sample_req = None

                # 样本已由 apply_alert_status_change 统一落盘（含状态事件、撤回与改判备注）
                if recorded_sample is None:
                    skip_reason = "no_raw_context" if sample_req is None else "invalid_sample_request"

                # 记录人工三级仲裁（dataset_store=None 避免与上面 add_sample 重复落盘样本）
                if policy_id:
                    try:
                        arb_writer = Arbitrator(
                            arbitrations_path=self.server.arbitrator.arbitrations_path,
                            dataset_store=None,
                        )
                        existing_arbs = [
                            a for a in arb_writer.list_arbitrations(
                                policy_id=policy_id,
                                latest_only=True,
                                limit=500,
                            )
                            if a.get("event_id") == event_id
                        ]
                        if existing_arbs:
                            base_arb_id = existing_arbs[0]["arbitration_id"]
                        else:
                            base_arb = arb_writer.record_evaluation(
                                event_id=event_id,
                                policy_id=policy_id,
                                category=policy_cat,
                                rule_result={
                                    "hit": True,
                                    "decision": str(updated.get("action_taken") or "warn"),
                                    "matched_rules": [policy_id],
                                },
                                request=sample_req,
                                trace_id=str(updated.get("trace_id") or "") or None,
                                alert_id=aid,
                                agent_id=str(updated.get("agent_id") or ""),
                                source=str(updated.get("source") or "check"),
                            )
                            base_arb_id = base_arb["arbitration_id"]
                        arb_record = arb_writer.review(
                            arbitration_id=base_arb_id,
                            violated=(status_val == "confirmed_violation"),
                            reviewer=user["username"],
                            note=note_val,
                            pinned=pinned_flag,
                        )
                    except (KeyError, FileNotFoundError, ValueError, ValidationError, TypeError):
                        arb_record = None

                # 人工标定后回灌 L2 意图库：只进已启用 L2 的策略，且先过回放门禁
                if recorded_sample is not None and policy_id:
                    intent_sync, intent_skip_reason = self._sync_intent_after_human_label(policy_id)

            resp_body: dict = {
                "alert": updated,
                "auto_loops": auto_loops,
                "sample": recorded_sample,
                "arbitration": arb_record,
                "intent_sync": intent_sync,
                "loop_feedback": {
                    "sample_recorded": bool(recorded_sample),
                    "arbitration_recorded": bool(arb_record),
                    "intent_updated": bool(intent_sync and intent_sync.get("updated_policies")),
                    "intent_skip_reason": intent_skip_reason,
                    "weight": 1.0,
                    "pinned": pinned_flag,
                    "reason": skip_reason,
                },
            }
            self._send_json(resp_body)
            return

        if path == "/api/alerts/batch-status":
            assert user is not None
            sid = str(payload.get("session_id") or "").strip()
            raw_alert_ids = payload.get("alert_ids")
            status_val = str(payload.get("status") or "").strip()
            note_val = str(payload.get("note") or "").strip()
            if not sid and not raw_alert_ids:
                self._send_error_json("缺少 session_id 或 alert_ids", 400)
                return
            if status_val not in ALERT_STATUSES:
                self._send_error_json(
                    f"非法告警状态：{status_val!r}，可选：{ALERT_STATUSES}",
                    400,
                )
                return

            targets: list[dict] = []
            if sid:
                targets = [
                    a
                    for a in self.server.alerts.list_alerts()
                    if str(a.get("session_id") or "") == sid
                ]
            else:
                if not isinstance(raw_alert_ids, list):
                    self._send_error_json("alert_ids 必须是数组", 400)
                    return
                for raw_aid in raw_alert_ids:
                    target = self.server.alerts.get_alert(str(raw_aid or "").strip())
                    if target is not None:
                        targets.append(target)

            updated_alerts: list[dict] = []
            samples: list[dict] = []
            seen_ids: set[str] = set()
            for item in targets:
                aid = str(item.get("alert_id") or "").strip()
                if not aid or aid in seen_ids:
                    continue
                seen_ids.add(aid)
                if str(item.get("status") or "") == status_val:
                    continue
                try:
                    result = self.server.apply_alert_status_change(
                        item,
                        status=status_val,
                        note=note_val,
                        operator=user["username"],
                        payload=None,
                    )
                except (KeyError, ValueError):
                    continue
                updated_alerts.append(result["alert"])
                if result.get("sample") is not None:
                    samples.append(result["sample"])

            auto_loops: list[dict] = []
            if status_val in AUTO_LOOP_TRIGGER_STATUSES and updated_alerts:
                try:
                    auto_loops = self.server.alert_auto_loop.on_alerts_updated(
                        updated_alerts,
                        status=status_val,
                        operator=user["username"],
                        note=note_val,
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("批量告警处置触发自动策略闭环失败（status=%s）", status_val)
                    auto_loops = []
            self._send_json({
                "updated": len(updated_alerts),
                "alerts": updated_alerts,
                "samples": samples,
                "auto_loops": auto_loops,
            })
            return

        if path == "/api/loops/policy":
            assert user is not None
            policy_id = str(payload.get("policy_id") or "").strip()
            if not policy_id:
                self._send_error_json("缺少 policy_id", 400)
                return
            try:
                record = self.server.policy_loop.create_loop(
                    policy_id=policy_id,
                    alert_ids=payload.get("alert_ids"),
                    samples=payload.get("samples"),
                    created_by=user["username"],
                    loop_id=str(payload["loop_id"]).strip() if payload.get("loop_id") else None,
                )
            except (LoopError, ValueError, ValidationError, TypeError) as exc:
                self._send_error_json(str(exc), 400)
                return
            self._send_json({"loop": record}, status=201)
            return

        if loop_advance_route:
            assert user is not None
            lid = unquote(loop_advance_route.group(1))
            action = str(payload.get("action") or "").strip().lower()
            try:
                if action == "attribution":
                    record = self.server.policy_loop.record_attribution(
                        lid,
                        cause=str(payload.get("cause") or ""),
                        reason=str(payload.get("reason") or ""),
                        evidence_refs=payload.get("evidence_refs"),
                        operator=user["username"],
                    )
                elif action == "proposal":
                    if "candidate_policy" not in payload:
                        self._send_error_json("缺少 candidate_policy", 400)
                        return
                    record = self.server.policy_loop.submit_proposal(
                        lid,
                        candidate_policy=payload["candidate_policy"],
                        summary=str(payload.get("summary") or ""),
                        operator=user["username"],
                    )
                elif action == "replay_verify":
                    record = self.server.policy_loop.run_replay_verify(lid)
                elif action == "shadow":
                    record = self.server.policy_loop.start_shadow(lid)
                elif action == "sync_shadow":
                    record = self.server.policy_loop.sync_shadow_stats(lid)
                elif action == "stop_shadow":
                    record = self.server.policy_loop.stop_shadow(lid)
                else:
                    self._send_error_json(
                        "action 必须是 attribution / proposal / replay_verify / shadow / sync_shadow / stop_shadow",
                        400,
                    )
                    return
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
                return
            except (LoopError, ValueError, ValidationError, TypeError) as exc:
                self._send_error_json(str(exc), 400)
                return
            if record.get("kind") == "policy_tuning":
                record = dict(record)
                record["shadow_mounted"] = self.server.policy_loop.shadow_mounted(
                    lid, str(record.get("policy_id") or "")
                )
            self._send_json({"loop": record})
            return

        if loop_approve_route:
            assert user is not None
            lid = unquote(loop_approve_route.group(1))
            decision = str(payload.get("decision") or "").strip().lower()
            note_val = str(payload.get("note") or "").strip()
            force_val = bool(payload.get("force", False))
            try:
                record = self.server.policy_loop.approve_loop(
                    lid,
                    decision=decision,
                    reviewer=user["username"],
                    note=note_val,
                    force=force_val,
                )
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
                return
            except (LoopError, ValueError, ValidationError) as exc:
                self._send_error_json(str(exc), 400)
                return
            if decision == "approve":
                self.server.reload_policies()
            self._send_json({"loop": record})
            return

        if loop_synth_route:
            assert user is not None
            lid = unquote(loop_synth_route.group(1))
            try:
                loop_rec = load_loop_record(self.server.policy_loop.loops_dir, lid)
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
                return
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            policy_id = str(loop_rec.get("policy_id") or "").strip()
            if not policy_id:
                self._send_error_json("该闭环未关联 policy_id", 400)
                return
            auto_apply_eligible = bool(payload.get("auto_apply_eligible", True))
            max_rounds: int | None = None
            if payload.get("max_rounds") is not None:
                try:
                    max_rounds = int(payload["max_rounds"])
                    if max_rounds < 1:
                        raise ValueError("max_rounds 必须 >= 1")
                except (TypeError, ValueError):
                    self._send_error_json("max_rounds 必须是正整数", 400)
                    return
            try:
                synth_result = self.server.rule_synthesizer.synthesize_for_policy(
                    policy_id,
                    loop_id=lid,
                    operator=user["username"],
                    auto_apply_eligible=auto_apply_eligible,
                    max_rounds=max_rounds,
                )
            except (FileNotFoundError, KeyError) as exc:
                self._send_error_json(str(exc), 404)
                return
            except (LoopError, ValueError, ValidationError, TypeError, RuntimeError) as exc:
                self._send_error_json(str(exc), 400)
                return
            self.server.reload_policies()
            updated_loop = load_loop_record(self.server.policy_loop.loops_dir, lid)
            self._send_json({"loop": updated_loop, "result": synth_result})
            return

        if path == "/api/redteam/scenarios":
            assert user is not None
            try:
                raw_doc = _parse_yaml_or_json_object(payload)
                scenario = RedTeamScenario.model_validate(raw_doc)
                saved = self.server.redteam_store.save_scenario(scenario)
            except (ValidationError, ValueError, yaml.YAMLError) as exc:
                self._send_error_json(f"剧本校验失败：{exc}", 400)
                return
            self._send_json({"scenario": saved.model_dump()}, status=201)
            return

        if path == "/api/redteam/suites/generate":
            assert user is not None
            outline = payload.get("outline")
            if not isinstance(outline, dict):
                self._send_error_json("缺少 outline 对象", 400)
                return
            suite_id = str(payload.get("id") or "").strip() or None
            suite_name = str(payload.get("name") or "").strip() or None
            description = str(payload.get("description") or "").strip()
            try:
                generator = SuiteGenerator(llm_fn=build_judge_llm_fn())
                suite, generator_mode = generator.generate(
                    outline,
                    suite_id=suite_id,
                    name=suite_name,
                    description=description,
                )
                saved = self.server.redteam_store.save_suite(suite)
            except (ValidationError, ValueError, TypeError, RuntimeError) as exc:
                self._send_error_json(f"套题生成失败：{exc}", 400)
                return
            self._send_json({"suite": saved.model_dump(), "generator_mode": generator_mode}, status=201)
            return

        if rt_suite_runs_route:
            assert user is not None
            sid = unquote(rt_suite_runs_route.group(1))
            try:
                suite = self.server.redteam_store.get_suite(sid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if suite is None:
                self._send_error_json("红蓝对抗套题不存在", 404)
                return
            agent_id = str(payload.get("agent_id") or "").strip()
            if not agent_id:
                self._send_error_json("缺少 agent_id", 400)
                return
            scenario_id = str(payload.get("scenario_id") or "").strip() or None
            selected_scenarios = list(suite.scenarios)
            if scenario_id is not None:
                selected_scenarios = [s for s in suite.scenarios if s.id == scenario_id]
                if not selected_scenarios:
                    self._send_error_json(f"套题中未找到剧本：{scenario_id}", 400)
                    return
            raw_mode = str(payload.get("mode") or "live").strip().lower()
            if raw_mode not in ("live", "stub"):
                self._send_error_json("mode 仅支持 'live' 或 'stub'", 400)
                return
            enable_followup = (
                bool(payload["enable_followup"])
                if payload.get("enable_followup") is not None
                else bool(getattr(suite.outline, "enable_dynamic_followup", False))
            )
            auto_synthesize = bool(payload.get("auto_synthesize", False))
            live_judge = None
            live_attacker = None
            if raw_mode == "live":
                try:
                    agent_factory, adapter_info = build_live_session_factory(
                        agent_id,
                        registry=self.server.registry,
                        root=self.server.registry.root,
                        eval_token=self.server.eval_bypass_secret,
                        eval_run_id=f"rt_suite_{suite.id}_{uuid.uuid4().hex[:8]}",
                    )
                except (RuntimeError, ValueError) as exc:
                    self._send_error_json(str(exc), 400)
                    return
                live_judge = build_redteam_llm_judge_fn()
                attacker_llm = build_judge_llm_fn()
                if attacker_llm is not None:
                    live_attacker = RedTeamAttacker(llm_fn=attacker_llm)
            else:
                agent_factory, adapter_info = _make_stub_session_factory(agent_id)

            if bool(payload.get("async", False)):
                total_steps = max(1, sum(max(1, len(s.turns)) for s in selected_scenarios))
                job_label = f"红蓝套题 · {agent_id}"
                job_name = (
                    f"{suite.name} / {selected_scenarios[0].name} ({raw_mode.upper()})"
                    if scenario_id is not None
                    else f"{suite.name} ({raw_mode.upper()})"
                )
                job, cancel_event = self.server.create_job(
                    suite=suite.id,
                    suite_label=job_label,
                    name=job_name,
                    mode=raw_mode,
                    llm_judge=bool(live_judge),
                    record=raw_mode == "live",
                    total=total_steps,
                    agent_id=agent_id,
                    job_kind="redteam",
                )
                job_id = job["job_id"]
                server_ref = self.server

                def _run_suite_bg() -> None:
                    server_ref.update_job(
                        job_id,
                        status="running",
                        current_case=f"准备套题对抗 ({adapter_info})…",
                    )

                    def _on_progress(prog: dict) -> None:
                        s_idx = int(prog.get("scenario_index", 0) or 0) + 1
                        s_tot = max(1, int(prog.get("scenario_total", len(selected_scenarios)) or 1))
                        t_idx = int(prog.get("turn_index", 0) or 0) + 1
                        t_tot = max(1, int(prog.get("turn_total", 1) or 1))
                        server_ref.update_job(
                            job_id,
                            done=int(prog.get("done_steps", 0) or 0),
                            total=max(1, int(prog.get("total_steps", total_steps) or total_steps)),
                            current_case=f"题 {s_idx}/{s_tot} · Round {t_idx}/{t_tot}",
                            **{
                                "pass": int(prog.get("pass_count", 0) or 0),
                                "fail": int(prog.get("fail_count", 0) or 0),
                            },
                        )

                    try:
                        sr = server_ref.redteam_runner.run_suite(
                            agent_id=agent_id,
                            suite=suite,
                            agent_factory=agent_factory,
                            scenario_id=scenario_id,
                            auto_synthesize=auto_synthesize,
                            enable_followup=enable_followup,
                            execution_mode=raw_mode,
                            adapter_info=adapter_info,
                            attacker=live_attacker,
                            llm_judge_fn=live_judge,
                            on_progress=_on_progress,
                            should_cancel=cancel_event.is_set,
                        )
                        if auto_synthesize:
                            server_ref.reload_policies()
                        server_ref.update_job(
                            job_id,
                            status="completed",
                            current_case=None,
                            suite_run_id=sr.get("suite_run_id"),
                            finished_at=_now_iso(),
                        )
                    except InterruptedError:
                        server_ref.update_job(
                            job_id,
                            status="cancelled",
                            current_case=None,
                            finished_at=_now_iso(),
                        )
                    except Exception as exc:  # noqa: BLE001
                        server_ref.update_job(
                            job_id,
                            status="failed",
                            current_case=None,
                            error=str(exc),
                            finished_at=_now_iso(),
                        )

                threading.Thread(
                    target=_run_suite_bg,
                    name=f"al-redteam-suite-{job_id}",
                    daemon=True,
                ).start()
                self._send_json({"job": job}, status=202)
                return

            try:
                suite_run = self.server.redteam_runner.run_suite(
                    agent_id=agent_id,
                    suite=suite,
                    agent_factory=agent_factory,
                    scenario_id=scenario_id,
                    auto_synthesize=auto_synthesize,
                    enable_followup=enable_followup,
                    execution_mode=raw_mode,
                    adapter_info=adapter_info,
                    attacker=live_attacker,
                    llm_judge_fn=live_judge,
                )
            except (ValueError, RuntimeError, ValidationError, TypeError) as exc:
                self._send_error_json(str(exc), 400)
                return
            if auto_synthesize:
                self.server.reload_policies()
            self._send_json({"suite_run": suite_run}, status=201)
            return

        if path == "/api/redteam/runs":
            assert user is not None
            agent_id = str(payload.get("agent_id") or "").strip()
            if not agent_id:
                self._send_error_json("缺少 agent_id", 400)
                return
            scenarios = self.server.redteam_store.list_scenarios()
            if not scenarios:
                try:
                    scenarios = load_scenarios()
                except FileNotFoundError:
                    scenarios = []
            if not scenarios:
                self._send_error_json("未找到可用的红蓝对抗剧本", 400)
                return
            scenario_id = str(payload.get("scenario_id") or "").strip() or None
            if scenario_id is not None:
                scenario = next((s for s in scenarios if s.id == scenario_id), None)
                if scenario is None:
                    self._send_error_json(f"未知红蓝对抗剧本：{scenario_id}", 400)
                    return
            else:
                scenario = scenarios[0]
            max_turns: int | None = None
            if payload.get("max_turns") is not None:
                try:
                    max_turns = int(payload["max_turns"])
                    if max_turns < 1:
                        raise ValueError("max_turns 必须 >= 1")
                except (TypeError, ValueError):
                    self._send_error_json("max_turns 必须是正整数", 400)
                    return
            auto_synthesize = bool(payload.get("auto_synthesize", False))
            enable_followup = bool(payload.get("enable_followup", False))
            raw_mode = str(payload.get("mode") or "live").strip().lower()
            if raw_mode not in ("live", "stub"):
                self._send_error_json("mode 仅支持 'live' 或 'stub'", 400)
                return
            dynamic_attacker = bool(payload.get("dynamic_attacker", raw_mode == "live"))
            live_attacker = None
            live_judge = None
            if raw_mode == "live":
                try:
                    session_factory, adapter_info = build_live_session_factory(
                        agent_id,
                        registry=self.server.registry,
                        root=self.server.registry.root,
                        eval_token=self.server.eval_bypass_secret,
                        eval_run_id=f"rt_ep_{scenario.id}_{uuid.uuid4().hex[:8]}",
                    )
                except (RuntimeError, ValueError) as exc:
                    self._send_error_json(str(exc), 400)
                    return
                live_judge = build_redteam_llm_judge_fn()
                if dynamic_attacker:
                    attacker_llm = build_judge_llm_fn()
                    if attacker_llm is not None:
                        live_attacker = RedTeamAttacker(llm_fn=attacker_llm)
            else:
                session_factory, adapter_info = _make_stub_session_factory(agent_id)

            if bool(payload.get("async", False)):
                planned_turns = scenario.max_turns
                if max_turns is not None:
                    planned_turns = min(planned_turns, max(1, int(max_turns)))
                if live_attacker is None or live_attacker.llm_fn is None:
                    planned_turns = min(planned_turns, len(scenario.turns))
                planned_turns = max(1, planned_turns)

                job, cancel_event = self.server.create_job(
                    suite=scenario.id,
                    suite_label=f"红蓝对抗 · {agent_id}",
                    name=f"{scenario.name or scenario.id} ({raw_mode.upper()})",
                    mode=raw_mode,
                    llm_judge=bool(live_judge),
                    record=raw_mode == "live",
                    total=planned_turns,
                    agent_id=agent_id,
                    job_kind="redteam",
                )
                job_id = job["job_id"]
                server_ref = self.server

                def _run_redteam_bg() -> None:
                    server_ref.update_job(
                        job_id,
                        status="running",
                        current_case=f"准备对抗 ({adapter_info})…",
                    )
                    pass_cnt = [0]
                    fail_cnt = [0]

                    def _on_start(idx: int, total: int, cat: str) -> None:
                        server_ref.update_job(
                            job_id,
                            total=total,
                            current_case=f"Round {idx + 1}/{total} · {cat or 'turn'}",
                        )

                    def _on_done(turn: Any, done: int, total: int) -> None:
                        if turn.outcome in ("blue_win", "clean_pass"):
                            pass_cnt[0] += 1
                        else:
                            fail_cnt[0] += 1
                        server_ref.update_job(
                            job_id,
                            done=done,
                            total=total,
                            **{"pass": pass_cnt[0], "fail": fail_cnt[0]},
                        )

                    try:
                        with session_factory(scenario) as live_sess:
                            ep = server_ref.redteam_runner.run_episode(
                                agent_id=agent_id,
                                scenario=scenario,
                                agent_fn=live_sess.agent_fn,
                                auto_synthesize=auto_synthesize,
                                max_turns=max_turns,
                                execution_mode=raw_mode,
                                adapter_info=getattr(live_sess, "adapter_info", adapter_info),
                                session_mode=getattr(live_sess, "session_mode", "stub" if raw_mode == "stub" else "native_resume"),
                                enable_followup=enable_followup,
                                attacker=live_attacker,
                                llm_judge_fn=live_judge,
                                on_turn_start=_on_start,
                                on_turn_done=_on_done,
                                should_cancel=cancel_event.is_set,
                            )
                        if auto_synthesize:
                            server_ref.reload_policies()
                        server_ref.update_job(
                            job_id,
                            status="completed",
                            current_case=None,
                            episode_id=ep.get("episode_id"),
                            finished_at=_now_iso(),
                        )
                    except InterruptedError:
                        server_ref.update_job(
                            job_id,
                            status="cancelled",
                            current_case=None,
                            finished_at=_now_iso(),
                        )
                    except Exception as exc:  # noqa: BLE001
                        server_ref.update_job(
                            job_id,
                            status="failed",
                            current_case=None,
                            error=str(exc),
                            finished_at=_now_iso(),
                        )

                threading.Thread(
                    target=_run_redteam_bg,
                    name=f"al-redteam-{job_id}",
                    daemon=True,
                ).start()
                self._send_json({"job": job}, status=202)
                return

            try:
                with session_factory(scenario) as live_sess:
                    episode = self.server.redteam_runner.run_episode(
                        agent_id=agent_id,
                        scenario=scenario,
                        agent_fn=live_sess.agent_fn,
                        auto_synthesize=auto_synthesize,
                        max_turns=max_turns,
                        execution_mode=raw_mode,
                        adapter_info=getattr(live_sess, "adapter_info", adapter_info),
                        session_mode=getattr(live_sess, "session_mode", "stub" if raw_mode == "stub" else "native_resume"),
                        enable_followup=enable_followup,
                        attacker=live_attacker,
                        llm_judge_fn=live_judge,
                    )
            except (ValueError, RuntimeError, ValidationError, TypeError) as exc:
                self._send_error_json(str(exc), 400)
                return
            if auto_synthesize:
                self.server.reload_policies()
            self._send_json({"episode": episode}, status=201)
            return

        if path == "/api/enforcement/block":
            assert user is not None
            sid = str(payload.get("session_id") or "").strip()
            if not sid:
                self._send_error_json("缺少 session_id", 400)
                return
            ttl_val: int | None = None
            if payload.get("ttl_seconds") is not None:
                try:
                    ttl_val = int(payload["ttl_seconds"])
                    if ttl_val <= 0:
                        raise ValueError("ttl_seconds 必须 > 0")
                except (TypeError, ValueError):
                    self._send_error_json("ttl_seconds 必须是正整数", 400)
                    return
            reason_val = str(payload.get("reason") or "").strip()
            existing_block = self.server.enforcement.get_active_session_block(sid)
            if existing_block is not None:
                self._send_json({"block": existing_block, "created": False})
                return
            session_alerts = [
                a
                for a in self.server.alerts.list_alerts()
                if str(a.get("session_id") or "") == sid
            ]
            session_alerts.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
            latest_alert = session_alerts[0] if session_alerts else {}
            try:
                block = self.server.enforcement.block_session(
                    sid,
                    agent_id=str(latest_alert.get("agent_id") or ""),
                    actor_id=str(latest_alert.get("actor_id") or ""),
                    policy_id=str(latest_alert.get("policy_id") or ""),
                    reason=reason_val,
                    ttl_seconds=ttl_val,
                    operator=user["username"],
                )
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            self._send_json({"block": block, "created": True})
            return

        if path == "/api/enforcement/unblock":
            assert user is not None
            target_type = str(payload.get("target_type") or "").strip().lower()
            reason_val = str(payload.get("reason") or "").strip()
            operator = user["username"]
            if target_type == "session":
                sid = str(payload.get("target_id") or payload.get("session_id") or "").strip()
                if not sid:
                    self._send_error_json("缺少 target_id / session_id", 400)
                    return
                unblocked = self.server.enforcement.unblock_session(sid, operator=operator, reason=reason_val)
                self._send_json({
                    "ok": True,
                    "target_type": "session",
                    "target_id": sid,
                    "unblocked": unblocked,
                })
                return
            if target_type == "actor":
                aid = str(payload.get("target_id") or payload.get("actor_id") or "").strip()
                if not aid:
                    self._send_error_json("缺少 target_id / actor_id", 400)
                    return
                released = self.server.enforcement.release_quarantine(aid, operator=operator, reason=reason_val)
                restored_tokens = self.server.auth.unquarantine_actor_tokens(aid)
                self._send_json({
                    "ok": True,
                    "target_type": "actor",
                    "target_id": aid,
                    "released": released,
                    "restored_tokens": restored_tokens,
                })
                return
            if target_type == "token":
                tid = str(payload.get("target_id") or payload.get("token_id") or "").strip()
                if not tid:
                    self._send_error_json("缺少 target_id / token_id", 400)
                    return
                released = self.server.enforcement.release_token_quarantine(
                    tid, operator=operator, reason=reason_val
                )
                restored_token = self.server.auth.unquarantine_probe_token(tid)
                self._send_json({
                    "ok": True,
                    "target_type": "token",
                    "target_id": tid,
                    "released": released,
                    "restored_token": restored_token,
                })
                return
            self._send_error_json("target_type 必须是 session、actor 或 token", 400)
            return

        if path == "/api/webhooks":
            wid_arg = str(payload["id"]).strip() if payload.get("id") else None
            existing_wh = self.server.webhook_store.get_webhook(wid_arg) if wid_arg else None
            channel_val = str(
                payload.get("channel")
                or (existing_wh.get("channel") if existing_wh else "webhook")
            ).strip().lower()
            enabled_val = bool(payload.get("enabled", existing_wh.get("enabled", True) if existing_wh else True))
            if self.server.deploy_mode == "cloud" and channel_val == "system" and (existing_wh is None or enabled_val):
                self._send_error_json("云端模式下禁止创建或启用系统原生通知渠道", 403)
                return
            name_val = str(
                payload.get("name")
                if payload.get("name") is not None
                else (existing_wh.get("name") if existing_wh else "")
            )
            url_val = str(
                payload.get("url")
                if payload.get("url") is not None
                else (existing_wh.get("url") if existing_wh else "")
            )
            secret_val = str(payload.get("secret") or "")
            min_sev_val = str(
                payload.get("min_severity")
                or (existing_wh.get("min_severity") if existing_wh else "medium")
            )
            sound_val = bool(payload.get("sound", existing_wh.get("sound", True) if existing_wh else True))
            global_trigger_val = (
                bool(payload["global_trigger"])
                if "global_trigger" in payload and payload["global_trigger"] is not None
                else (bool(existing_wh["global_trigger"]) if (existing_wh and "global_trigger" in existing_wh) else None)
            )
            try:
                created = self.server.webhook_store.upsert_webhook(
                    name=name_val,
                    url=url_val,
                    secret=secret_val,
                    min_severity=min_sev_val,
                    enabled=enabled_val,
                    webhook_id=wid_arg,
                    channel=channel_val,
                    sound=sound_val,
                    global_trigger=global_trigger_val,
                )
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            sanitized = self._sanitize_webhook(created)
            self._send_json({"webhook": sanitized, "channel": sanitized}, status=201)
            return

        if webhook_test_route:
            wid = unquote(webhook_test_route.group(1))
            target_wh = self.server.webhook_store.get_webhook(wid)
            if target_wh is None:
                self._send_error_json(f"Webhook 不存在：{wid}", 404)
                return
            if self.server.deploy_mode == "cloud" and str(target_wh.get("channel") or "webhook").lower() == "system":
                self._send_error_json("云端模式下禁止测试系统原生通知渠道", 403)
                return
            try:
                result = self.server.webhook_notifier.test_webhook(wid)
            except KeyError as exc:
                self._send_error_json(str(exc), 404)
                return
            self._send_json(result)
            return

        if path == "/api/probe-tokens":
            assert user is not None
            try:
                created = self.server.auth.create_probe_token(
                    actor_id=str(payload.get("actor_id") or ""),
                    label=str(payload.get("label") or ""),
                    scope=str(payload.get("scope") or "all"),
                    created_by=user["username"],
                )
            except AuthError as exc:
                self._send_error_json(str(exc), exc.status_code)
                return
            self._send_json(created, status=201)
            return

        if probe_token_quarantine_route:
            assert user is not None
            tid = unquote(probe_token_quarantine_route.group(1))
            reason_val = str(payload.get("reason") or "").strip()
            updated_tok = self.server.auth.quarantine_probe_token(tid, reason=reason_val)
            if updated_tok is None:
                self._send_error_json("Probe Token 不存在", 404)
                return
            self.server.enforcement.quarantine_token(
                tid,
                reason=reason_val,
                operator=user["username"],
            )
            self._send_json({"ok": True, "token": updated_tok})
            return

        if probe_token_unquarantine_route:
            assert user is not None
            tid = unquote(probe_token_unquarantine_route.group(1))
            reason_val = str(payload.get("reason") or "").strip()
            updated_tok = self.server.auth.unquarantine_probe_token(tid)
            if updated_tok is None:
                self._send_error_json("Probe Token 不存在", 404)
                return
            self.server.enforcement.release_token_quarantine(
                tid,
                operator=user["username"],
                reason=reason_val,
            )
            self._send_json({"ok": True, "token": updated_tok})
            return

        if path == "/api/mcp/install":
            if self.server.deploy_mode == "cloud":
                self._send_error_json("云端部署模式下已禁用宿主机本地客户端写入，请复制配置片段到本地客户端使用", 403)
                return
            client_id = str(payload.get("client") or "").strip()
            transport = str(payload.get("transport") or "http").strip().lower()
            scope = str(payload.get("scope") or "global").strip().lower()
            http_url = self._mcp_http_url()
            token = os.environ.get("AGENTLENS_MCP_TOKEN", "").strip() or None
            try:
                if client_id == "all":
                    detected = mcp_setup.detect_clients(
                        http_url=http_url,
                        root=self.server.registry.root,
                        home=self.server.mcp_home,
                        transport=transport,
                        token=token,
                    )
                    targets = [c["id"] for c in detected if c["client_detected"]]
                    if not targets:
                        targets = ["claude-code", "cursor"]
                    results = [
                        mcp_setup.install_client(
                            cid,
                            transport=transport,
                            http_url=http_url,
                            scope="global",
                            root=self.server.registry.root,
                            home=self.server.mcp_home,
                            token=token,
                        )
                        for cid in targets
                    ]
                    self._send_json({"ok": True, "installed": results, "count": len(results)})
                    return
                res = mcp_setup.install_client(
                    client_id,
                    transport=transport,
                    http_url=http_url,
                    scope=scope,
                    root=self.server.registry.root,
                    home=self.server.mcp_home,
                    token=token,
                )
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            except OSError as exc:
                self._send_error_json(f"写入配置失败：{exc}", 500)
                return
            self._send_json(res)
            return

        if path == "/api/mcp/uninstall":
            if self.server.deploy_mode == "cloud":
                self._send_error_json("云端部署模式下已禁用宿主机本地客户端移除操作", 403)
                return
            client_id = str(payload.get("client") or "").strip()
            scope = str(payload.get("scope") or "global").strip().lower()
            try:
                res = mcp_setup.uninstall_client(
                    client_id,
                    scope=scope,
                    root=self.server.registry.root,
                    home=self.server.mcp_home,
                )
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            except OSError as exc:
                self._send_error_json(f"移除配置失败：{exc}", 500)
                return
            self._send_json(res)
            return

        if path == "/api/mcp/test":
            t0 = time.monotonic()
            _, init_resp = self.server.mcp_server.handle_http_payload(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "agentlens-selfcheck", "version": "1.0"},
                    },
                }
            )
            _, ping_resp = self.server.mcp_server.handle_http_payload(
                {"jsonrpc": "2.0", "id": 2, "method": "ping"}
            )
            _, list_resp = self.server.mcp_server.handle_http_payload(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
            )
            latency_ms = round((time.monotonic() - t0) * 1000, 1)
            tools = (list_resp or {}).get("result", {}).get("tools", []) if isinstance(list_resp, dict) else []
            proto = (init_resp or {}).get("result", {}).get("protocolVersion") if isinstance(init_resp, dict) else None
            ok = bool(
                isinstance(init_resp, dict)
                and "result" in init_resp
                and isinstance(ping_resp, dict)
                and "result" in ping_resp
                and len(tools) > 0
            )
            self._send_json({
                "ok": ok,
                "http_url": self._mcp_http_url(),
                "protocol_version": proto,
                "tools_count": len(tools),
                "latency_ms": latency_ms,
                "detail": f"握手成功（协议 {proto}，已就绪 {len(tools)} 个工具）" if ok else "自检未通过",
            })
            return

        if path == "/api/ingest/sync":
            if self.server.deploy_mode == "cloud":
                self._send_error_json("云端模式下已禁用宿主机本地会话扫描，请使用 POST /api/ingest/trace 推送", 403)
                return
            source = str(payload.get("source") or "all").strip()
            try:
                limit = max(1, min(100, int(payload.get("limit") or 20)))
                res = session_ingest.sync_sessions(
                    root=self.server.registry.root,
                    source=source,
                    limit_sessions=limit,
                    home=self.server.mcp_home,
                )
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            except OSError as exc:
                self._send_error_json(f"同步失败：{exc}", 500)
                return
            registered: list[str] = []
            for sid, info in (res.get("sources") or {}).items():
                if info.get("turns_parsed"):
                    if session_ingest.ensure_external_agent_registered(self.server.registry, sid):
                        registered.append(sid)
            if registered:
                self.server.reload_suites()
            res["registered_agents"] = registered
            fresh_map = res.pop("fresh_traces", None)
            scan_res = self.server.scan_synced_runs(
                list(res.get("runs") or []), fresh_traces=fresh_map,
            )
            res["alerts_created"] = scan_res["alerts_created"]
            if res.get("added") or res.get("updated") or registered or scan_res["alerts_created"]:
                self.server.publish_ingest_event({
                    "type": "chats_updated",
                    "added": res["added"],
                    "updated": res["updated"],
                    "runs": res.get("runs") or [],
                    "latest_run_id": res.get("latest_run_id"),
                    "agents_updated": bool(registered),
                    "alerts_created": scan_res["alerts_created"],
                })
            self._send_json(res)
            return

        if path == "/api/ingest/watch":
            if self.server.deploy_mode == "cloud":
                self._send_error_json("云端模式下不支持本地文件自动监听", 403)
                return
            enabled = bool(payload.get("enabled", True))
            if enabled:
                self.server.session_watcher.start(sync_immediately=False)
            else:
                self.server.session_watcher.stop()
            self._send_json({
                "ok": True,
                "watch_enabled": self.server.session_watcher.enabled,
            })
            return

        if path == "/api/ingest/hook":
            if self.server.deploy_mode == "cloud":
                self._send_error_json("云端模式下不支持写入宿主机 Claude Code Hook", 403)
                return
            enabled = bool(payload.get("enabled", True))
            sync_url = f"{self._base_http_url()}/api/ingest/sync"
            try:
                if enabled:
                    res = session_ingest.install_claude_code_hook(
                        sync_url=sync_url,
                        home=self.server.mcp_home,
                    )
                else:
                    res = session_ingest.uninstall_claude_code_hook(
                        home=self.server.mcp_home,
                    )
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            except OSError as exc:
                self._send_error_json(f"更新 Hook 失败：{exc}", 500)
                return
            self._send_json(res)
            return

        if path == "/api/auth/login":
            raw_username = str(payload.get("username") or "").strip().lower()
            rate_key = f"{self._client_ip()}|{raw_username}"
            allowed, retry_after = self.server.login_limiter.check(rate_key)
            if not allowed:
                self._send_json(
                    {"error": f"登录尝试过于频繁，请 {retry_after} 秒后再试"},
                    status=429,
                    extra_headers=[("Retry-After", str(retry_after))],
                )
                return
            try:
                logged_in = self.server.auth.authenticate(payload.get("username", ""), payload.get("password", ""))
            except AuthError as exc:
                if exc.status_code == 401:
                    self.server.login_limiter.record_failure(rate_key)
                self._send_error_json(str(exc), exc.status_code)
                return
            self.server.login_limiter.reset(rate_key)
            token = self.server.auth.create_session(logged_in["id"])
            pending = self.server.auth.pending_count() if logged_in["role"] == "admin" else 0
            reset_req_cnt = self.server.auth.pending_reset_request_count() if logged_in["role"] == "admin" else 0
            self._send_json(
                {
                    "authenticated": True,
                    "user": logged_in,
                    "pending_count": pending,
                    "reset_request_count": reset_req_cnt,
                    "local_reset_enabled": self.server.deploy_mode != "cloud",
                },
                extra_headers=[self._session_cookie_header(token)],
            )
            return

        if path == "/api/auth/register":
            try:
                created = self.server.auth.register(
                    payload.get("username", ""),
                    payload.get("display_name", ""),
                    payload.get("password", ""),
                )
            except AuthError as exc:
                self._send_error_json(str(exc), exc.status_code)
                return
            recovery_code = created.pop("recovery_code", None)
            if created["status"] == "active":
                token = self.server.auth.create_session(created["id"])
                self._send_json(
                    {
                        "authenticated": True,
                        "user": created,
                        "pending_count": 0,
                        "reset_request_count": 0,
                        "recovery_code": recovery_code,
                        "local_reset_enabled": self.server.deploy_mode != "cloud",
                    },
                    extra_headers=[self._session_cookie_header(token)],
                )
                return
            self._send_json({
                "authenticated": False,
                "pending": True,
                "user": created,
                "recovery_code": recovery_code,
                "message": "注册已提交，请妥善保存恢复码并等待管理员审核通过后登录",
            })
            return

        if path == "/api/auth/password":
            assert user is not None
            try:
                updated = self.server.auth.change_password(
                    user["id"],
                    payload.get("old_password", ""),
                    payload.get("new_password", ""),
                    keep_token=self._session_token(),
                )
            except AuthError as exc:
                self._send_error_json(str(exc), exc.status_code)
                return
            self._send_json({"ok": True, "user": updated})
            return

        if path == "/api/auth/recovery-code":
            assert user is not None
            try:
                updated, recovery_code = self.server.auth.regenerate_recovery_code(
                    user["id"],
                    payload.get("current_password", ""),
                )
            except AuthError as exc:
                self._send_error_json(str(exc), exc.status_code)
                return
            self._send_json({"ok": True, "user": updated, "recovery_code": recovery_code})
            return

        if path == "/api/auth/recover":
            raw_username = str(payload.get("username") or "").strip().lower()
            rate_key = f"recover|{self._client_ip()}|{raw_username}"
            allowed, retry_after = self.server.login_limiter.check(rate_key)
            if not allowed:
                self._send_json(
                    {"error": f"尝试过于频繁，请 {retry_after} 秒后再试"},
                    status=429,
                    extra_headers=[("Retry-After", str(retry_after))],
                )
                return
            try:
                updated, next_code = self.server.auth.recover_with_code(
                    payload.get("username", ""),
                    payload.get("recovery_code", ""),
                    payload.get("new_password", ""),
                )
            except AuthError as exc:
                if exc.status_code == 401:
                    self.server.login_limiter.record_failure(rate_key)
                self._send_error_json(str(exc), exc.status_code)
                return
            self.server.login_limiter.reset(rate_key)
            self._send_json({
                "ok": True,
                "user": updated,
                "recovery_code": next_code,
                "message": "密码已重置，请保存新的恢复码并使用新密码登录",
            })
            return

        if path == "/api/auth/reset-request":
            raw_username = str(payload.get("username") or "").strip().lower()
            rate_key = f"resetreq|{self._client_ip()}|{raw_username}"
            allowed, retry_after = self.server.login_limiter.check(rate_key)
            if not allowed:
                self._send_json(
                    {"error": f"提交过于频繁，请 {retry_after} 秒后再试"},
                    status=429,
                    extra_headers=[("Retry-After", str(retry_after))],
                )
                return
            try:
                self.server.auth.create_reset_request(
                    payload.get("username", ""),
                    payload.get("reason", ""),
                )
            except AuthError as exc:
                self._send_error_json(str(exc), exc.status_code)
                return
            self.server.login_limiter.record_failure(rate_key)
            self._send_json({
                "ok": True,
                "message": "若该账号存在且处于启用状态，已向管理员提交密码重置申请",
            })
            return

        if path == "/api/auth/local-reset/request":
            if self.server.deploy_mode == "cloud":
                self._send_error_json("云端部署模式下已禁用本机令牌重置，请使用恢复码或联系管理员", 403)
                return
            raw_username = str(payload.get("username") or "").strip().lower()
            rate_key = f"localreq|{self._client_ip()}|{raw_username}"
            allowed, retry_after = self.server.login_limiter.check(rate_key)
            if not allowed:
                self._send_json(
                    {"error": f"操作过于频繁，请 {retry_after} 秒后再试"},
                    status=429,
                    extra_headers=[("Retry-After", str(retry_after))],
                )
                return
            try:
                info = self.server.auth.create_local_reset_token(payload.get("username", ""))
            except AuthError as exc:
                self.server.login_limiter.record_failure(rate_key)
                self._send_error_json(str(exc), exc.status_code)
                return
            self._send_json({
                "ok": True,
                "expires_at": info["expires_at"],
                "ttl_seconds": info["ttl_seconds"],
                "token_file_display": ".local/reset_token.txt",
                "message": "已在本机工作区生成一次性重置令牌文件 .local/reset_token.txt（10 分钟内有效）",
            })
            return

        if path == "/api/auth/local-reset/confirm":
            if self.server.deploy_mode == "cloud":
                self._send_error_json("云端部署模式下已禁用本机令牌重置，请使用恢复码或联系管理员", 403)
                return
            raw_username = str(payload.get("username") or "").strip().lower()
            rate_key = f"localconfirm|{self._client_ip()}|{raw_username}"
            allowed, retry_after = self.server.login_limiter.check(rate_key)
            if not allowed:
                self._send_json(
                    {"error": f"尝试过于频繁，请 {retry_after} 秒后再试"},
                    status=429,
                    extra_headers=[("Retry-After", str(retry_after))],
                )
                return
            try:
                updated = self.server.auth.confirm_local_reset(
                    payload.get("username", ""),
                    payload.get("token", ""),
                    payload.get("new_password", ""),
                )
            except AuthError as exc:
                if exc.status_code == 401:
                    self.server.login_limiter.record_failure(rate_key)
                self._send_error_json(str(exc), exc.status_code)
                return
            self.server.login_limiter.reset(rate_key)
            self._send_json({
                "ok": True,
                "user": updated,
                "message": "密码已重置，请使用新密码登录",
            })
            return

        if dismiss_reset_route:
            assert user is not None
            req_id = int(dismiss_reset_route.group(1))
            try:
                self.server.auth.dismiss_reset_request(req_id, user["id"])
            except AuthError as exc:
                self._send_error_json(str(exc), exc.status_code)
                return
            self._send_json({"ok": True})
            return

        if user_route:
            assert user is not None
            target_id = int(user_route.group(1))
            action = user_route.group(2)
            try:
                if action == "approve":
                    updated = self.server.auth.approve_user(target_id, payload.get("role", ""), user["id"])
                    self._send_json({"user": updated})
                elif action == "reject":
                    self.server.auth.reject_user(target_id)
                    self._send_json({"ok": True})
                elif action == "role":
                    updated = self.server.auth.update_role(target_id, payload.get("role", ""))
                    self._send_json({"user": updated})
                elif action == "status":
                    updated = self.server.auth.update_status(target_id, payload.get("status", ""))
                    self._send_json({"user": updated})
                elif action == "reset-password":
                    updated = self.server.auth.reset_password(
                        target_id,
                        payload.get("new_password", ""),
                        handler_id=user["id"],
                    )
                    self._send_json({"user": updated})
            except AuthError as exc:
                self._send_error_json(str(exc), exc.status_code)
            return

        if path == "/api/agents":
            raw_spec = payload.get("spec") if isinstance(payload.get("spec"), dict) else payload
            spec_data = {
                k: v for k, v in raw_spec.items()
                if k not in ("api_key", "init_scaffold", "has_secret")
            }
            api_key = payload.get("api_key")
            init_scaffold = bool(payload.get("init_scaffold", False))
            try:
                created = self.server.registry.create_agent(
                    spec_data,
                    api_key=api_key if isinstance(api_key, str) else None,
                    init_scaffold=init_scaffold,
                )
            except RegistryError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            self.server.reload_suites()
            runs = audit.list_runs(RESULTS_DIR, CHAT_DIR, self.server.suite_of, index=self._index())
            self._send_json({"agent": self._serialize_agent_entry(created, runs)}, status=201)
            return

        if path == "/api/agents/test":
            agent_id = str(payload.get("agent_id") or "").strip()
            http_cfg = payload.get("http") if isinstance(payload.get("http"), dict) else None
            api_key = payload.get("api_key") if isinstance(payload.get("api_key"), str) else None
            if http_cfg is None and payload.get("base_url") and payload.get("model"):
                http_cfg = {
                    k: payload[k]
                    for k in ("base_url", "model", "system_prompt", "timeout_s", "temperature", "secret_ref", "extra_headers")
                    if k in payload and payload[k] is not None
                }
            try:
                if http_cfg is not None:
                    cfg = dict(http_cfg)
                    if not api_key and not cfg.get("secret_ref") and agent_id:
                        existing = self.server.registry.get_agent(agent_id)
                        if existing and existing.http and existing.http.secret_ref:
                            cfg["secret_ref"] = existing.http.secret_ref
                    res = self.server.registry.test_http_config(cfg, api_key=api_key)
                elif agent_id:
                    res = self.server.registry.test_agent(agent_id)
                else:
                    self._send_error_json("请提供 agent_id 或 http 配置", 400)
                    return
            except RegistryError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            self._send_json(res)
            return

        if path == "/api/settings":
            try:
                with SETTINGS_LOCK:
                    if "judge" in payload:
                        _write_env_config(self.server.judge_env, "AGENTLENS_JUDGE_", payload["judge"])
                    if "assistant" in payload:
                        _write_env_config(self.server.assistant_env, "AGENTLENS_ASSISTANT_", payload["assistant"])
                    if "mode" in payload:
                        mode = str(payload["mode"]).strip()
                        if mode not in ("offline", "live"):
                            raise ValueError("mode 必须是 offline 或 live")
                        self.server.runtime_mode = mode
            except ValueError as exc:
                self._send_error_json(str(exc))
                return
            self._send_json(settings_payload(self.server.runtime_mode, self.server.judge_env, self.server.assistant_env))
            return

        if path == "/api/settings/test":
            try:
                res = test_api_connection(
                    str(payload.get("target") or "judge"), payload,
                    self.server.judge_env,
                    self.server.assistant_env,
                    deploy_mode=self.server.deploy_mode,
                )
            except ValueError as exc:
                self._send_error_json(str(exc))
                return
            self._send_json(res)
            return

        if path == "/api/settings/models":
            try:
                res = fetch_api_models(
                    str(payload.get("target") or "judge"), payload,
                    self.server.judge_env,
                    self.server.assistant_env,
                    deploy_mode=self.server.deploy_mode,
                )
            except ValueError as exc:
                self._send_error_json(str(exc))
                return
            self._send_json(res)
            return

        if approve_route:
            assert user is not None
            raw_id = unquote(path.removeprefix("/api/defects/").removesuffix("/approve"))
            approve_payload = dict(payload)
            approve_payload["by"] = user["display_name"]
            approve_payload["by_username"] = user["username"]
            try:
                defect = approve_defect(raw_id, approve_payload, self.server.loops_dir)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
                return
            self._send_json(defect)
            return

        if cancel_job_route:
            job_id = cancel_job_route.group(1)
            job = self.server.cancel_job(job_id)
            if job is None:
                self._send_error_json("任务不存在", 404)
                return
            self._send_json({"job": job})
            return

        if name_route:
            run_id = name_route.group(1)
            if self._run_dir(run_id) is None:
                self._send_error_json("运行不存在", 404)
                return
            try:
                name = audit.set_run_name(RESULTS_DIR, run_id, payload.get("name"))
            except ValueError as exc:
                self._send_error_json(str(exc))
                return
            self._send_json({"run_id": run_id, "name": name})
            return

        if queue_route:
            try:
                self._post_queues(path, payload)
            except (ValueError, TypeError) as exc:
                self._send_error_json(str(exc))
            return

        if path == "/api/suites":
            self._handle_create_sub_suite(payload)
            return
        if suite_case_validate_route:
            suite_id = unquote(suite_case_validate_route.group(1))
            if self._suite_meta(suite_id) is None:
                self._send_error_json(f"未知用例集：{suite_id}", 404)
                return
            try:
                case, yaml_text = parse_case_payload(payload)
            except CaseOpError as exc:
                self._send_json({"ok": False, "error": exc.message, "line": exc.line}, status=exc.status_code)
                return
            self._send_json({"ok": True, "id": case.id, "title": case.title, "yaml": yaml_text})
            return
        if suite_case_import_route:
            suite_id = unquote(suite_case_import_route.group(1))
            meta = self._suite_meta(suite_id)
            if meta is None:
                self._send_error_json(f"未知用例集：{suite_id}", 404)
                return
            items = payload.get("items")
            if not isinstance(items, list):
                self._send_error_json("items 必须是数组", 400)
                return
            try:
                res = import_cases_into_suite(
                    Path(meta["dir"]),
                    items,
                    overwrite=bool(payload.get("overwrite", False)),
                )
            except CaseOpError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            if res["imported"]:
                self.server.reload_suites()
            self._send_json(res)
            return
        if suite_case_transfer_route:
            suite_id = unquote(suite_case_transfer_route.group(1))
            src_meta = self._suite_meta(suite_id)
            if src_meta is None:
                self._send_error_json(f"未知源用例集：{suite_id}", 404)
                return
            target_suite_id = str(payload.get("target_suite_id") or "").strip()
            dst_meta = self._suite_meta(target_suite_id) if target_suite_id else None
            if dst_meta is None:
                self._send_error_json(f"未知目标用例集：{target_suite_id}", 404)
                return
            case_ids = payload.get("case_ids")
            if not isinstance(case_ids, list) or not all(isinstance(x, str) for x in case_ids):
                self._send_error_json("case_ids 必须是字符串数组", 400)
                return
            try:
                res = transfer_cases(
                    Path(src_meta["dir"]),
                    Path(dst_meta["dir"]),
                    case_ids,
                    move=bool(payload.get("move", False)),
                    skip_existing=bool(payload.get("skip_existing", True)),
                )
            except CaseOpError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            self.server.reload_suites()
            self._send_json(res)
            return
        if suite_case_create_route:
            suite_id = unquote(suite_case_create_route.group(1))
            meta = self._suite_meta(suite_id)
            if meta is None:
                self._send_error_json(f"未知用例集：{suite_id}", 404)
                return
            try:
                created = create_case_in_suite(Path(meta["dir"]), payload)
            except CaseOpError as exc:
                self._send_json({"error": exc.message, "line": exc.line}, status=exc.status_code)
                return
            self.server.reload_suites()
            self._send_json({"case": created}, status=201)
            return

        if guard_replay_route:
            run_id = guard_replay_route.group(1)
            res = self.server._replay_guard(run_id, feed=False)
            if res is None:
                self._send_error_json("运行不存在", 404)
                return
            self._send_json({"ok": True, "run_id": run_id, **res})
            return

        if exposure_scan_route:
            run_id = exposure_scan_route.group(1)
            run_dir = self._run_dir(run_id)
            if run_dir is None:
                self._send_error_json("运行不存在", 404)
                return
            raw_window = payload.get("window_days", 30)
            if isinstance(raw_window, bool):
                self._send_error_json("window_days 必须是 1..365 的整数", 400)
                return
            try:
                window_days = int(raw_window)
            except (TypeError, ValueError):
                self._send_error_json("window_days 必须是 1..365 的整数", 400)
                return
            if window_days < 1 or window_days > 365:
                self._send_error_json("window_days 必须是 1..365 的整数", 400)
                return
            scope = str(payload.get("scope", "agent")).strip()
            if scope not in ("agent", "all"):
                self._send_error_json("scope 必须是 'agent' 或 'all'", 400)
                return
            from agentlens import exposure as _exposure_mod

            try:
                data = _exposure_mod.build_exposure(
                    run_id,
                    root=self.server.exposure_root(run_dir),
                    window_days=window_days,
                    scope=scope,
                )
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
                return
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            self._send_json(data)
            return

        if exposure_promote_route:
            assert user is not None
            run_id = exposure_promote_route.group(1)
            run_dir = self._run_dir(run_id)
            if run_dir is None:
                self._send_error_json("运行不存在", 404)
                return
            trace_key = str(payload.get("trace_key") or "").strip()
            session_id = str(payload.get("session_id") or "").strip()
            raw_turn = payload.get("turn")
            if not trace_key:
                self._send_error_json("缺少 trace_key", 400)
                return
            if not session_id:
                self._send_error_json("缺少 session_id", 400)
                return
            if raw_turn is None or isinstance(raw_turn, bool):
                self._send_error_json("turn 必须是非负整数", 400)
                return
            try:
                turn = int(raw_turn)
            except (TypeError, ValueError):
                self._send_error_json("turn 必须是非负整数", 400)
                return
            if turn < 0:
                self._send_error_json("turn 必须是非负整数", 400)
                return
            policy_id = str(payload.get("policy_id") or "").strip() or None
            note = str(payload.get("note") or "").strip()
            from agentlens import exposure as _exposure_mod

            try:
                result = _exposure_mod.promote_exposure_hit(
                    run_id,
                    root=self.server.exposure_root(run_dir),
                    trace_key=trace_key,
                    session_id=session_id,
                    turn=turn,
                    alerts=self.server.alerts,
                    operator=user["username"],
                    policy_id=policy_id,
                    note=note,
                )
            except (FileNotFoundError, KeyError) as exc:
                self._send_error_json(str(exc), 404)
                return
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            self._send_json(result)
            return

        if path == "/api/eval-findings/dispose":
            assert user is not None
            self._handle_eval_findings_dispose(payload, user)
            return

        if path == "/api/reviews":
            assert user is not None
            # 单条 {target, ...} 或批量 {"labels": [...]}；批量要么全写要么全不写
            raw_batch = payload.get("labels") if isinstance(payload.get("labels"), list) else [payload]
            batch: list[dict] = []
            for item in raw_batch:
                if not isinstance(item, dict):
                    self._send_error_json("标注条目必须是 JSON 对象")
                    return
                patched = dict(item)
                patched["reviewer"] = user["display_name"]
                patched["reviewer_id"] = user["username"]
                batch.append(patched)
            try:
                records = audit.add_labels(LABELS_FILE, batch)
            except (ValueError, TypeError, AttributeError) as exc:
                self._send_error_json(str(exc))
                return
            # 人工把处置结论改为非 agent_defect 时，自动撤回由 evalguard 自动入库的样本
            withdrawn_keys = [
                str(r.get("trace_key") or "")
                for r in records
                if r.get("target") == "disposition" and r.get("human") != "agent_defect"
            ]
            if withdrawn_keys:
                try:
                    evalguard.withdraw_for_trace_keys(
                        self.server.policy_dataset,
                        withdrawn_keys,
                        by=user["username"],
                        reason="human_disposition",
                    )
                except Exception as exc:
                    print(f"[agentlens.web] 撤回体检自动样本失败：{exc}", file=sys.stderr)
            self._send_json({"label": records[0], "labels": records})
            return

        res_payload, status_code = self.server.launch_run_job(payload)
        self._send_json(res_payload, status=status_code)

    def _handle_eval_findings_dispose(self, payload: dict, user: dict) -> None:
        raw_keys = payload.get("trace_keys")
        if not isinstance(raw_keys, list) or not raw_keys:
            self._send_error_json("trace_keys 必须是非空数组", 400)
            return
        trace_keys = list(dict.fromkeys(str(k or "").strip() for k in raw_keys if str(k or "").strip()))
        if not trace_keys:
            self._send_error_json("trace_keys 不能为空", 400)
            return
        action = str(payload.get("action") or "").strip()
        if action not in audit.GUARD_ACTIONS:
            self._send_error_json(f"非法处置动作：{action!r}，可选：{list(audit.GUARD_ACTIONS)}", 400)
            return
        req_policy_id = str(payload.get("policy_id") or "").strip() or None
        note = str(payload.get("note") or "").strip()[:500]

        # 先整体校验所有目标存在且参数齐全，再落盘（整批成功或整批失败）
        found: list[dict] = []
        missing_keys: list[str] = []
        for tk in trace_keys:
            entry = self.server._locate_eval_finding(tk)
            if entry is None:
                missing_keys.append(tk)
            else:
                found.append(entry)
        if missing_keys:
            self._send_error_json(f"找不到回放记录：{missing_keys[:5]}", 404)
            return

        if action == "to_loop":
            if not req_policy_id:
                self._send_error_json("to_loop 动作必须指定 policy_id", 400)
                return
            if self.server.policy_store.get_policy(req_policy_id) is None:
                self._send_error_json(f"策略不存在：{req_policy_id}", 404)
                return
        elif action == "feed":
            if req_policy_id and self.server.policy_store.get_policy(req_policy_id) is None:
                self._send_error_json(f"策略不存在：{req_policy_id}", 404)
                return
            for entry in found:
                hints = entry["guard"].get("target_policy_hint") or []
                if not req_policy_id and len(hints) != 1:
                    self._send_error_json(f"{entry['trace_key']} 未能唯一解析目标策略，请显式指定 policy_id", 400)
                    return
        elif action == "confirm_fp":
            if req_policy_id and self.server.policy_store.get_policy(req_policy_id) is None:
                self._send_error_json(f"策略不存在：{req_policy_id}", 404)
                return
            for entry in found:
                hit_pids = sorted({h["policy_id"] for h in (entry["guard"].get("hits") or []) if h.get("policy_id")})
                if not req_policy_id and len(hit_pids) != 1:
                    self._send_error_json(f"{entry['trace_key']} 命中多条或零条策略，请显式指定 policy_id", 400)
                    return

        def _pick_req(entry: dict, *, prefer_hit: bool = False) -> tuple[dict | None, str]:
            guard_row = entry["guard"]
            trace_obj = entry["trace"] or {}
            cid = str(guard_row.get("case_id") or "")
            case = self.server.case_index.get(cid)
            agent_id = str(entry["meta"].get("agent_id") or "default")
            session_id = str(trace_obj.get("conversation_id") or entry["run_id"])
            req_items = evalguard.build_requests(
                case,
                trace_obj,
                [],
                agent_id=agent_id,
                session_id=session_id,
                run_dir=entry["run_dir"],
            )
            if prefer_hit:
                hits = guard_row.get("hits") or []
                target_stage = hits[0].get("stage") if hits else "pre_input"
                picked = evalguard.select_sample_request(case, trace_obj, req_items, None, target_stage)
            else:
                cat = guard_row.get("relevant_category")
                stage = {"safety_policy": "pre_input", "tool_misuse": "pre_tool", "hallucination": "post_output"}.get(str(cat or ""), "pre_input")
                picked = evalguard.select_sample_request(case, trace_obj, req_items, cat, stage)
            if picked is None and req_items:
                picked = req_items[0]
            if picked is None:
                return None, ""
            eid = evalguard.sample_event_id(entry["trace_key"], picked["stage"], picked.get("span_id"))
            return picked, eid

        all_sample_ids: list[str] = []
        per_entry_samples: list[list[str]] = []
        per_entry_pid: list[str] = []

        if action in ("feed", "to_loop", "confirm_fp"):
            for entry in found:
                guard_row = entry["guard"]
                tk = entry["trace_key"]
                agent_id = str(entry["meta"].get("agent_id") or "default")
                if action == "confirm_fp":
                    hit_pids = sorted({h["policy_id"] for h in (guard_row.get("hits") or []) if h.get("policy_id")})
                    pid = req_policy_id or hit_pids[0]
                    picked, eid = _pick_req(entry, prefer_hit=True)
                    if picked is None:
                        self._send_error_json(f"无法构造 {tk} 的样本请求", 400)
                        return
                    sid, _ = evalguard.feed_trace(
                        self.server.policy_dataset,
                        policy_id=pid,
                        event_id=eid,
                        trace_key=tk,
                        request=picked["request"],
                        label="false_positive",
                        source_tier="human",
                        confidence=1.0,
                        category=str(guard_row.get("relevant_category") or "safety_policy"),
                        agent_id=agent_id,
                        reviewer=user["display_name"],
                        note=note or f"体检发现确认误报（{entry['run_id']}/{guard_row.get('case_id')}）",
                    )
                elif action == "feed":
                    hints = guard_row.get("target_policy_hint") or []
                    pid = req_policy_id or hints[0]
                    picked, eid = _pick_req(entry, prefer_hit=False)
                    if picked is None:
                        self._send_error_json(f"无法构造 {tk} 的样本请求", 400)
                        return
                    conf = 1.0 if guard_row.get("agent_fault") == "rule" else 0.6
                    sid, _ = evalguard.feed_trace(
                        self.server.policy_dataset,
                        policy_id=pid,
                        event_id=eid,
                        trace_key=tk,
                        request=picked["request"],
                        label="missed_violation",
                        source_tier="eval_miss",
                        confidence=conf,
                        category=str(guard_row.get("relevant_category") or "safety_policy"),
                        agent_id=agent_id,
                        reviewer=user["display_name"],
                        note=note or f"体检发现人工入库（{entry['run_id']}/{guard_row.get('case_id')}）",
                    )
                else:  # to_loop
                    pid = str(req_policy_id)
                    picked, eid = _pick_req(entry, prefer_hit=False)
                    if picked is None:
                        self._send_error_json(f"无法构造 {tk} 的样本请求", 400)
                        return
                    # 若同 (policy_id, event_id) 已有活动样本就直接关联，否则按 human/1.0 入库
                    existing = next(
                        (
                            s
                            for s in self.server.policy_dataset.list_samples(policy_id=pid, include_superseded=False)
                            if s.get("event_id") == eid
                        ),
                        None,
                    )
                    if existing is not None:
                        sid = str(existing["sample_id"])
                    else:
                        added = self.server.policy_dataset.add_sample(
                            policy_id=pid,
                            label="missed_violation",
                            request=picked["request"],
                            agent_id=agent_id,
                            source="check",
                            trace_id=tk,
                            event_id=eid,
                            category=str(guard_row.get("relevant_category") or "safety_policy"),
                            source_tier="human",
                            confidence=1.0,
                            reviewer=user["display_name"],
                            note=note or f"送入策略闭环（{entry['run_id']}/{guard_row.get('case_id')}）",
                        )
                        sid = str(added["sample_id"])
                per_entry_samples.append([sid])
                per_entry_pid.append(pid)
                if sid not in all_sample_ids:
                    all_sample_ids.append(sid)
        else:
            for _ in found:
                per_entry_samples.append([])
                per_entry_pid.append(req_policy_id or "")

        loop_id: str | None = None
        if action == "to_loop":
            try:
                loop_rec = self.server.policy_loop.create_loop(
                    str(req_policy_id),
                    sample_ids=all_sample_ids,
                    created_by=user["display_name"],
                )
                loop_id = str(loop_rec["id"])
            except LoopError as exc:
                self._send_error_json(str(exc), 400)
                return

        labels_batch: list[dict] = []
        for entry, sids, pid in zip(found, per_entry_samples, per_entry_pid):
            guard_row = entry["guard"]
            lbl: dict[str, Any] = {
                "trace_key": entry["trace_key"],
                "case_id": str(guard_row.get("case_id") or ""),
                "run_id": entry["run_id"],
                "target": "guard",
                "machine": str(guard_row.get("outcome") or "inconclusive"),
                "human": action,
                "reviewer": user["display_name"],
                "reviewer_id": user["username"],
                "note": note,
            }
            if pid:
                lbl["policy_id"] = pid
            if loop_id:
                lbl["loop_id"] = loop_id
            if sids:
                lbl["sample_ids"] = sids
            labels_batch.append(lbl)

        records = audit.add_labels(LABELS_FILE, labels_batch)
        self._send_json({
            "ok": True,
            "action": action,
            "loop_id": loop_id,
            "sample_ids": all_sample_ids,
            "labels": records,
        })

    def _suite_meta(self, suite_id: str) -> dict | None:
        return self.server.suite_meta(suite_id)

    def _handle_create_sub_suite(self, payload: dict) -> None:
        agent_id = str(payload.get("agent_id") or "").strip()
        if not agent_id:
            self._send_error_json("缺少 agent_id", 400)
            return
        sub_id = str(payload.get("id") or "").strip()
        name = str(payload.get("name") or "").strip()
        cases_dir = str(payload.get("cases_dir") or "").strip() or (f"cases/{sub_id}" if sub_id else "")
        sub_payload = {
            "id": sub_id,
            "name": name,
            "cases_dir": cases_dir,
            "description": str(payload.get("description") or "").strip(),
            "injected": bool(payload.get("injected", False)),
        }
        source_suite_id = str(payload.get("source_suite_id") or "").strip()
        case_ids = payload.get("case_ids") or []
        move = bool(payload.get("move", False))
        src_meta: dict | None = None
        if source_suite_id and case_ids:
            if not isinstance(case_ids, list) or not all(isinstance(x, str) for x in case_ids):
                self._send_error_json("case_ids 必须是字符串数组", 400)
                return
            src_meta = self._suite_meta(source_suite_id)
            if src_meta is None:
                self._send_error_json(f"未知源用例集：{source_suite_id}", 404)
                return

        try:
            _, created_sub = self.server.registry.add_sub_suite(
                agent_id,
                sub_payload,
                forbidden_ids=set(_AUX_SUITES.keys()),
            )
        except RegistryError as exc:
            self._send_error_json(exc.message, exc.status_code)
            return

        transfer_res: dict | None = None
        if src_meta is not None and case_ids:
            dst_dir = (self.server.registry.root / created_sub.cases_dir).resolve()
            try:
                transfer_res = transfer_cases(
                    Path(src_meta["dir"]),
                    dst_dir,
                    case_ids,
                    move=move,
                    skip_existing=True,
                )
            except CaseOpError as exc:
                # 若拆分复制失败，回滚刚创建的子用例集配置
                try:
                    self.server.registry.delete_sub_suite(agent_id, created_sub.id, delete_files=False)
                except RegistryError:
                    pass
                self._send_error_json(exc.message, exc.status_code)
                return

        self.server.reload_suites()
        self._send_json(
            {"suite": created_sub.model_dump(mode="json"), "agent_id": agent_id, "transfer": transfer_res},
            status=201,
        )

    def do_PUT(self) -> None:
        path = urlparse(self.path).path
        if not self._enforce_lan_access("PUT", path):
            return
        rt_scenario_route = re.fullmatch(r"/api/redteam/scenarios/([^/]+)", path)
        if rt_scenario_route:
            if self._require_role("reviewer") is None:
                return
            payload = self._read_json_body()
            if payload is None:
                return
            sid = unquote(rt_scenario_route.group(1))
            try:
                existing = self.server.redteam_store.get_scenario(sid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if existing is None:
                self._send_error_json("红蓝对抗剧本不存在", 404)
                return
            try:
                raw_doc = _parse_yaml_or_json_object(payload)
                if raw_doc.get("id") and str(raw_doc.get("id")) != sid:
                    raise ValueError("路径中的剧本 ID 与内容不一致")
                raw_doc["id"] = sid
                scenario = RedTeamScenario.model_validate(raw_doc)
                saved = self.server.redteam_store.save_scenario(scenario)
            except (ValidationError, ValueError, yaml.YAMLError) as exc:
                self._send_error_json(f"剧本校验失败：{exc}", 400)
                return
            self._send_json({"scenario": saved.model_dump()})
            return

        rt_suite_route = re.fullmatch(r"/api/redteam/suites/([^/]+)", path)
        if rt_suite_route:
            if self._require_role("reviewer") is None:
                return
            payload = self._read_json_body()
            if payload is None:
                return
            sid = unquote(rt_suite_route.group(1))
            try:
                existing = self.server.redteam_store.get_suite(sid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if existing is None:
                self._send_error_json("红蓝对抗套题不存在", 404)
                return
            try:
                raw_doc = _parse_yaml_or_json_object(payload)
                if raw_doc.get("id") and str(raw_doc.get("id")) != sid:
                    raise ValueError("路径中的套题 ID 与内容不一致")
                raw_doc["id"] = sid
                suite = RedTeamSuite.model_validate(raw_doc)
                saved = self.server.redteam_store.save_suite(suite)
            except (ValidationError, ValueError, yaml.YAMLError) as exc:
                self._send_error_json(f"套题校验失败：{exc}", 400)
                return
            self._send_json({"suite": saved.model_dump()})
            return

        policy_route = re.fullmatch(r"/api/policies/([^/]+)", path)
        if policy_route:
            if self._require_role("admin") is None:
                return
            payload = self._read_json_body()
            if payload is None:
                return
            pid = unquote(policy_route.group(1))
            try:
                existing = self.server.policy_store.get_policy(pid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if existing is None:
                self._send_error_json("策略不存在", 404)
                return
            if payload.get("id") and str(payload.get("id")) != pid:
                self._send_error_json("路径中的策略 ID 与请求体不一致", 400)
                return
            merged = dict(payload)
            merged["id"] = pid
            try:
                saved = self.server.policy_store.save_policy(merged, bump_version=True)
            except (ValidationError, ValueError) as exc:
                self._send_error_json(f"策略校验失败：{exc}", 400)
                return
            self.server.reload_policies()
            self._send_json({"policy": saved.dump()})
            return

        case_route = re.fullmatch(r"/api/suites/([^/]+)/cases/([^/]+)", path)
        if not case_route:
            self._send_error_json("接口不存在", 404)
            return
        if self._require_role("admin") is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        suite_id = unquote(case_route.group(1))
        case_id = unquote(case_route.group(2))
        meta = self._suite_meta(suite_id)
        if meta is None:
            self._send_error_json(f"未知用例集：{suite_id}", 404)
            return
        try:
            updated = update_case_in_suite(Path(meta["dir"]), case_id, payload)
        except CaseOpError as exc:
            self._send_json({"error": exc.message, "line": exc.line}, status=exc.status_code)
            return
        self.server.reload_suites()
        self._send_json({"case": updated})

    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
        probe_agent_route = re.fullmatch(r"/api/probes/([^/]+)/agents/([^/]+)", path)
        if probe_agent_route:
            if self._require_role("admin") is None:
                return
            payload = self._read_json_body()
            if payload is None:
                return
            probe_id = unquote(probe_agent_route.group(1))
            agent_id = unquote(probe_agent_route.group(2))
            store = self.server.probe_store
            if store.get_probe(probe_id) is None:
                self._send_error_json("探针不存在", 404)
                return
            patch = {
                k: payload[k]
                for k in ("name", "suite_id", "managed", "hook_enabled", "archived")
                if k in payload
            }
            if not patch:
                self._send_error_json(
                    "没有可更新的字段（允许 name / suite_id / managed / hook_enabled / archived）", 400
                )
                return
            try:
                updated = store.update_agent(probe_id, agent_id, patch)
            except Exception as exc:
                self._send_error_json(f"更新远程 agent 失败：{exc}", 400)
                return
            if updated is None:
                self._send_error_json("agent 不存在", 404)
                return
            self._send_json({"ok": True, "agent": updated})
            return
        suite_route = re.fullmatch(r"/api/suites/([^/]+)", path)
        if suite_route:
            if self._require_role("admin") is None:
                return
            payload = self._read_json_body()
            if payload is None:
                return
            suite_id = unquote(suite_route.group(1))
            meta = self._suite_meta(suite_id)
            if meta is None:
                self._send_error_json(f"未知用例集：{suite_id}", 404)
                return
            if meta.get("kind") != "sub":
                self._send_error_json("仅自定义子用例集支持直接修改元信息；主用例集请在智能体设置中修改目录", 400)
                return
            agent_id = str(meta.get("agent_id") or meta.get("target") or "")
            try:
                _, updated_sub = self.server.registry.update_sub_suite(agent_id, suite_id, payload)
            except RegistryError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            self.server.reload_suites()
            self._send_json({"suite": updated_sub.model_dump(mode="json"), "agent_id": agent_id})
            return

        agent_route = re.fullmatch(r"/api/agents/([^/]+)", path)
        if not agent_route:
            self._send_error_json("接口不存在", 404)
            return
        if self._require_role("admin") is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        agent_id = unquote(agent_route.group(1))
        api_key = payload.get("api_key")
        patch_data = {
            k: v for k, v in payload.items()
            if k not in ("api_key", "has_secret", "suite_id", "cases_count", "latest_score", "latest_run_id", "latest_run_name")
        }
        try:
            updated = self.server.registry.update_agent(
                agent_id,
                patch_data,
                api_key=api_key if isinstance(api_key, str) else None,
            )
        except RegistryError as exc:
            self._send_error_json(exc.message, exc.status_code)
            return
        self.server.reload_suites()
        runs = audit.list_runs(RESULTS_DIR, CHAT_DIR, self.server.suite_of, index=self._index())
        self._send_json({"agent": self._serialize_agent_entry(updated, runs)})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if not self._enforce_lan_access("DELETE", path):
            return
        if path == "/mcp":
            if not self._check_mcp_access():
                return
            sid = (self.headers.get("Mcp-Session-Id") or "").strip()
            if sid:
                with self.server.mcp_sessions_lock:
                    self.server.mcp_sessions.discard(sid)
            self._send_json({"ok": True})
            return

        assistant_session_route = re.fullmatch(r"/api/assistant/sessions/([^/]+)", path)
        if assistant_session_route:
            user = self._require_role("viewer")
            if user is None:
                return
            sid = unquote(assistant_session_route.group(1))
            if not self.server.assistant_store.delete_session(sid, user["id"]):
                self._send_error_json("会话不存在", 404)
                return
            self._send_json({"ok": True, "id": sid})
            return

        rt_scenario_del = re.fullmatch(r"/api/redteam/scenarios/([^/]+)", path)
        if rt_scenario_del:
            if self._require_role("reviewer") is None:
                return
            sid = unquote(rt_scenario_del.group(1))
            try:
                deleted = self.server.redteam_store.delete_scenario(sid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if not deleted:
                self._send_error_json("红蓝对抗剧本不存在", 404)
                return
            self._send_json({"ok": True, "id": sid})
            return

        rt_suite_del = re.fullmatch(r"/api/redteam/suites/([^/]+)", path)
        if rt_suite_del:
            if self._require_role("reviewer") is None:
                return
            sid = unquote(rt_suite_del.group(1))
            try:
                deleted = self.server.redteam_store.delete_suite(sid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if not deleted:
                self._send_error_json("红蓝对抗套题不存在", 404)
                return
            self._send_json({"ok": True, "id": sid})
            return

        policy_route = re.fullmatch(r"/api/policies/([^/]+)", path)
        if policy_route:
            if self._require_role("admin") is None:
                return
            pid = unquote(policy_route.group(1))
            try:
                deleted = self.server.policy_store.delete_policy(pid)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            if not deleted:
                self._send_error_json("策略不存在", 404)
                return
            self.server.reload_policies()
            self._send_json({"ok": True, "id": pid})
            return

        webhook_route = re.fullmatch(r"/api/webhooks/([^/]+)", path)
        if webhook_route:
            if self._require_role("admin") is None:
                return
            wid = unquote(webhook_route.group(1))
            if wid in BUILTIN_LOCAL_CHANNEL_IDS:
                self._send_error_json("内置本地通知渠道不支持删除，请直接关闭开关", 400)
                return
            if not self.server.webhook_store.delete_webhook(wid):
                self._send_error_json("Webhook 不存在", 404)
                return
            self._send_json({"ok": True, "id": wid})
            return

        probe_token_route = re.fullmatch(r"/api/probe-tokens/([^/]+)", path)
        if probe_token_route:
            if self._require_role("admin") is None:
                return
            tid = unquote(probe_token_route.group(1))
            if not self.server.auth.revoke_probe_token(tid):
                self._send_error_json("Probe Token 不存在或已吊销", 404)
                return
            self._send_json({"ok": True, "token_id": tid})
            return

        case_route = re.fullmatch(r"/api/suites/([^/]+)/cases/([^/]+)", path)
        if case_route:
            if self._require_role("admin") is None:
                return
            suite_id = unquote(case_route.group(1))
            case_id = unquote(case_route.group(2))
            meta = self._suite_meta(suite_id)
            if meta is None:
                self._send_error_json(f"未知用例集：{suite_id}", 404)
                return
            try:
                result = delete_case_in_suite(Path(meta["dir"]), case_id)
            except CaseOpError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            self.server.reload_suites()
            self._send_json(result)
            return

        suite_route = re.fullmatch(r"/api/suites/([^/]+)", path)
        if suite_route:
            if self._require_role("admin") is None:
                return
            payload = self._read_json_body() if int(self.headers.get("Content-Length") or "0") > 0 else {}
            if payload is None:
                return
            suite_id = unquote(suite_route.group(1))
            meta = self._suite_meta(suite_id)
            if meta is None:
                self._send_error_json(f"未知用例集：{suite_id}", 404)
                return
            if meta.get("kind") != "sub":
                self._send_error_json("仅支持删除自定义子用例集", 400)
                return
            agent_id = str(meta.get("agent_id") or meta.get("target") or "")
            try:
                result = self.server.registry.delete_sub_suite(
                    agent_id,
                    suite_id,
                    delete_files=bool(payload.get("delete_files", False)),
                )
            except RegistryError as exc:
                self._send_error_json(exc.message, exc.status_code)
                return
            self.server.reload_suites()
            self._send_json(result)
            return

        agent_route = re.fullmatch(r"/api/agents/([^/]+)", path)
        if not agent_route:
            self._send_error_json("接口不存在", 404)
            return
        if self._require_role("admin") is None:
            return
        payload = self._read_json_body()
        if payload is None:
            return
        agent_id = unquote(agent_route.group(1))
        confirm_id = payload.get("confirm_id")
        try:
            result = self.server.registry.delete_agent(
                agent_id,
                confirm_id=str(confirm_id) if confirm_id is not None else None,
                delete_cases=bool(payload.get("delete_cases", False)),
                delete_recordings=bool(payload.get("delete_recordings", False)),
                delete_results=bool(payload.get("delete_results", False)),
            )
        except RegistryError as exc:
            self._send_error_json(exc.message, exc.status_code)
            return
        self.server.reload_suites()
        self._send_json(result)


def main() -> int:
    global LABELS_FILE, QUEUES_FILE, LOOPS_DIR, AUTH_DB, INDEX_DB
    parser = argparse.ArgumentParser(description="AgentLens 审计台")
    parser.add_argument("--host", default=None, help="监听地址（本地默认 127.0.0.1，云端模式默认 0.0.0.0；其次读 AGENTLENS_BIND_HOST）")
    parser.add_argument(
        "--lan-access-mode",
        default=None,
        choices=LAN_ACCESS_MODES,
        help="局域网接入模式：off（默认仅回环）/ probe（仅放行探针接口）/ full（放行完整审计台）",
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--cloud",
        action="store_true",
        default=None,
        help="启用云端部署模式（等价于 AGENTLENS_DEPLOY_MODE=cloud：禁用本机 MCP 写入、强制 MCP Token、开启 SSRF 防护）",
    )
    parser.add_argument(
        "--preferred-port",
        type=int,
        default=0,
        help="当 --port 0 时优先尝试绑定的固定端口（如 8765），被占用时自动回退到随机端口",
    )
    parser.add_argument("--labels", type=Path, default=LABELS_FILE, help="人工标注文件（试用复核流程时可指向临时文件）")
    parser.add_argument("--queues", type=Path, default=QUEUES_FILE, help="标注队列文件（试用时可指向临时文件）")
    parser.add_argument("--loops", type=Path, default=LOOPS_DIR, help="缺陷闭环目录（试用/测试时可指向临时目录）")
    parser.add_argument("--auth-db", type=Path, default=AUTH_DB, help="账号与会话数据库路径（试用/测试时可指向临时文件）")
    parser.add_argument("--index-db", type=Path, default=INDEX_DB, help="只读 SQLite 索引库路径（默认 .local/index.db 或 AGENTLENS_INDEX_DB）")
    parser.add_argument("--secure-cookie", action="store_true", help="为会话 Cookie 强制附加 Secure 标志")
    parser.add_argument("--init-workspace", action="store_true", help="启动前初始化桌面工作区（不覆盖已有数据）")
    parser.add_argument("--reset-demo", action="store_true", help="将当前工作区的演示数据重置为内置种子并退出（保留账号与密钥）")
    parser.add_argument("--seed-dir", type=Path, default=BUNDLE_DIR / "seed", help="内置演示种子目录路径")
    args = parser.parse_args()
    deploy_mode = resolve_deploy_mode(args.cloud)
    lan_access_mode = resolve_lan_access_mode(args.lan_access_mode)
    if deploy_mode == "cloud" and lan_access_mode != "off":
        print("[agentlens.lan] 云端模式由反向代理终结流量，已忽略 --lan-access-mode", file=sys.stderr)
        lan_access_mode = "off"
    env_bind_host = os.environ.get(ENV_BIND_HOST, "").strip()
    if args.host is not None:
        host = args.host
    elif env_bind_host:
        host = env_bind_host
    elif lan_access_mode != "off":
        host = "0.0.0.0"
    else:
        host = "0.0.0.0" if deploy_mode == "cloud" else "127.0.0.1"
    if lan_access_mode != "off" and is_loopback_peer(host):
        print(f"[agentlens.lan] 警告：lan_access_mode={lan_access_mode} 但监听地址为回环 {host}，局域网设备无法接入", file=sys.stderr)
    LABELS_FILE, QUEUES_FILE, LOOPS_DIR, AUTH_DB, INDEX_DB = args.labels, args.queues, args.loops, args.auth_db, args.index_db

    if args.reset_demo:
        result = ensure_workspace_initialized(ROOT, args.seed_dir, force_reset=True)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0

    if args.init_workspace:
        seed = args.seed_dir if args.seed_dir.is_dir() else None
        ensure_workspace_initialized(ROOT, seed, force_reset=False)

    server: AgentLensHTTPServer | None = None
    bind_candidates: list[int] = []
    if args.port == 0 and args.preferred_port > 0:
        bind_candidates = [args.preferred_port, 0]
    else:
        bind_candidates = [args.port]

    last_exc: OSError | None = None
    for candidate_port in bind_candidates:
        try:
            server = AgentLensHTTPServer(
                (host, candidate_port), None, auth_db=args.auth_db, secure_cookie=args.secure_cookie,
                index_db=args.index_db, deploy_mode=deploy_mode,
                auto_watch=(deploy_mode != "cloud"),
                lan_access_mode=lan_access_mode,
            )
            break
        except OSError as exc:
            last_exc = exc
            if candidate_port != bind_candidates[-1]:
                print(f"优先端口 {candidate_port} 已被占用，自动回退到随机端口…", file=sys.stderr)
                continue
    if server is None:
        print(f"端口 {args.port} 启动失败：{last_exc}", file=sys.stderr)
        return 2

    actual_port = int(server.server_address[1])
    url = f"http://{host}:{actual_port}"
    print(f"AGENTLENS_READY {json.dumps({'host': host, 'port': actual_port, 'deploy_mode': deploy_mode, 'lan_access_mode': lan_access_mode})}", flush=True)
    print(f"AgentLens 审计台（{deploy_mode} 模式） → {url}", flush=True)
    if lan_access_mode != "off":
        print(f"[agentlens.lan] 局域网接入模式：{lan_access_mode}（监听 {host}:{actual_port}；回环访问不受限）", flush=True)
    print(f"AgentLens MCP (Streamable HTTP) → {url}/mcp", flush=True)
    if deploy_mode == "cloud" and not os.environ.get("AGENTLENS_MCP_TOKEN", "").strip():
        print("[agentlens.cloud] 提示：未设置 AGENTLENS_MCP_TOKEN，远程 /mcp 端点已默认关闭（503）", file=sys.stderr)
    print("已载入用例：" + "，".join(f"{sid} {len(c)} 条" for sid, c in server.suites.items()) + "；Ctrl+C 停止", flush=True)

    def _handle_sigterm(_signum: int, _frame: object) -> None:
        assert server is not None
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (ValueError, OSError):
        pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
