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
import hmac
import json
import mimetypes
import os
import re
import sys
import threading
import uuid
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlparse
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
from agentlens.auth import AuthError, AuthStore, SESSION_TTL_SECONDS, role_satisfies  # noqa: E402
from agentlens.cases import Case, CaseError, load_cases  # noqa: E402
from agentlens.index import IndexStore  # noqa: E402
from agentlens.judge.llm import JudgeConfig  # noqa: E402
from agentlens.paths import (  # noqa: E402
    BUNDLE_DIR,
    DATA_DIR,
    ensure_workspace_initialized,
    resolve_data_or_bundle,
    safe_chmod,
)
from agentlens.registry import AgentRegistry, AgentSpec, RegistryError  # noqa: E402
from agentlens.report import build_report  # noqa: E402
from agentlens.runner import run  # noqa: E402
from agentlens.schema import LAYER_NAMES, SPAN_KINDS  # noqa: E402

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
AGENT_ENV_FILE = ROOT / ".env.agent"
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

# 用例集：目录 + 被测对象。onegzus 在页面上只回放，绝不重新录制（录制会调用真实模型）
SUITES: dict[str, dict] = {
    "onegzus": {
        "short": "软帮手 · 真实录制",
        "target": "onegzus",
        "label": "软帮手智能体（真实录制）",
        "dir": ROOT / "cases" / "onegzus",
        "adapter": lambda: OneGzusAdapter(record=False),
    },
    "generated": {
        "short": "软帮手 · LLM 改写",
        "target": "onegzus",
        "label": "软帮手 · LLM 保义改写（只回放）",
        "dir": ROOT / "cases" / "generated",
        "adapter": lambda: OneGzusAdapter(record=False),
    },
    # 注入集：失败是造出来的，页面上看检出率而不是可靠性分
    "faults": {
        "short": "软帮手 · 故障注入",
        "target": "onegzus",
        "label": "软帮手 · 数据面故障注入",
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
    "onegzus": "软帮手",
    "library": "馆藏助手",
    "dsh": "DeepSeek Harness",
    "campus_copilot": "CampusCopilot",
}

# 附属/注入用例集映射：当对应 target 在注册表中启用且目录存在时自动挂载
_AUX_SUITES: dict[str, dict] = {
    "generated": {
        "short": "软帮手 · LLM 改写",
        "target": "onegzus",
        "label": "软帮手 · LLM 保义改写（只回放）",
        "rel_dir": "cases/generated",
        "injected": False,
    },
    "faults": {
        "short": "软帮手 · 故障注入",
        "target": "onegzus",
        "label": "软帮手 · 数据面故障注入",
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
            defect_id = str(raw.get("id") or path.stem)
            loop_records[defect_id] = _normalize_defect(raw, defect_id, catalog_map.get(defect_id))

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
    for suffix in ("API_KEY", "MODEL", "BASE_URL"):
        full = f"{prefix}{suffix}"
        if full in os.environ and os.environ[full]:
            values[full] = os.environ[full]
    return values


def _write_env_config(path: Path, prefix: str, updates: dict) -> None:
    if not isinstance(updates, dict):
        raise ValueError("API 配置必须是对象")
    existing: dict[str, str] = {}
    other_lines: list[str] = []
    managed = {f"{prefix}API_KEY", f"{prefix}MODEL", f"{prefix}BASE_URL"}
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

    for field, suffix in (("model", "MODEL"), ("base_url", "BASE_URL")):
        if field in updates:
            val = str(updates.get(field) or "").strip()
            if field == "base_url" and val and not re.match(r"^https?://", val):
                raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
            if val:
                existing[f"{prefix}{suffix}"] = val
            else:
                existing.pop(f"{prefix}{suffix}", None)

    lines = list(other_lines)
    for suffix in ("API_KEY", "MODEL", "BASE_URL"):
        full = f"{prefix}{suffix}"
        if existing.get(full):
            lines.append(f"{full}={existing[full]}")

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
    safe_chmod(tmp, 0o600)
    tmp.replace(path)

    for suffix in ("API_KEY", "MODEL", "BASE_URL"):
        full = f"{prefix}{suffix}"
        if existing.get(full):
            os.environ[full] = existing[full]
        else:
            os.environ.pop(full, None)


def settings_payload(runtime_mode: str, judge_env: Path = JUDGE_ENV_FILE, agent_env: Path = AGENT_ENV_FILE) -> dict:
    def _one(path: Path, prefix: str) -> dict:
        cfg = _read_env_config(path, prefix)
        key = cfg.get(f"{prefix}API_KEY", "")
        model = cfg.get(f"{prefix}MODEL", "")
        base_url = cfg.get(f"{prefix}BASE_URL", "")
        return {
            "configured": bool(key and model),
            "has_key": bool(key),
            "key_hint": _mask_key(key),
            "model": model,
            "base_url": base_url,
        }

    return {
        "mode": runtime_mode,
        "judge": _one(judge_env, "AGENTLENS_JUDGE_"),
        "agent": _one(agent_env, "AGENT_LLM_"),
    }


def test_api_connection(
    target: str, overrides: dict | None = None,
    judge_env: Path = JUDGE_ENV_FILE, agent_env: Path = AGENT_ENV_FILE,
) -> dict:
    if target not in ("judge", "agent"):
        raise ValueError("target 必须是 judge 或 agent")
    path, prefix = (judge_env, "AGENTLENS_JUDGE_") if target == "judge" else (agent_env, "AGENT_LLM_")
    saved = _read_env_config(path, prefix)
    ov = overrides if isinstance(overrides, dict) else {}
    api_key = str(ov.get("api_key") or "").strip() or saved.get(f"{prefix}API_KEY", "")
    base_url = (str(ov.get("base_url") or "").strip() or saved.get(f"{prefix}BASE_URL", "") or "https://api.openai.com/v1").rstrip("/")
    if not api_key:
        return {"ok": False, "message": "未填写 API Key"}
    if not re.match(r"^https?://", base_url):
        return {"ok": False, "message": "Base URL 必须以 http:// 或 https:// 开头"}
    req = Request(
        f"{base_url}/models",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urlopen(req, timeout=8) as resp:
            return {"ok": True, "message": f"连接成功（HTTP {resp.status}）"}
    except HTTPError as exc:
        if exc.code in (401, 403):
            return {"ok": False, "message": f"鉴权失败（HTTP {exc.code}），请检查 API Key"}
        return {"ok": False, "message": f"接口返回 HTTP {exc.code}"}
    except URLError as exc:
        return {"ok": False, "message": f"无法连接：{exc.reason}"}
    except Exception as exc:
        return {"ok": False, "message": f"连接失败：{exc}"}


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


def catalog_payload(
    suites: dict[str, list[Case]],
    runtime_mode: str = "offline",
    *,
    suite_specs: dict[str, dict] | None = None,
    targets: dict[str, str] | None = None,
) -> dict:
    specs_map = suite_specs if suite_specs is not None else SUITES
    targets_map = targets if targets is not None else TARGETS
    suite_list = []
    for sid, cases in suites.items():
        meta = specs_map.get(sid) or SUITES.get(sid) or {}
        target = meta.get("target", sid)
        adapter_type = meta.get("adapter_type", "builtin")
        can_record = (
            adapter_type == "http"
            or (adapter_type == "builtin" and target != "campus_copilot" and not meta.get("injected", False))
        )
        suite_list.append({
            "id": sid,
            "label": meta.get("label") or meta.get("short") or sid,
            "short": meta.get("short") or meta.get("label") or sid,
            "target": target,
            "cases": len(cases),
            "injected": bool(meta.get("injected", False)),
            "adapter_type": adapter_type,
            "can_record": can_record,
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
        except Exception as exc:
            server.update_job(
                job_id,
                status="failed",
                current_case=None,
                finished_at=_now_iso(),
                error=str(exc),
            )
            return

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
            )


class AgentLensHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], suites: dict[str, list[Case]] | None = None, loops_dir: Path | None = None,
        judge_env: Path = JUDGE_ENV_FILE, agent_env: Path = AGENT_ENV_FILE,
        auth_db: Path | None = None, secure_cookie: bool = False,
        index_db: Path | None = None,
        registry: AgentRegistry | None = None,
        agents_dir: Path | None = None,
        secrets_path: Path | None = None,
        registry_root: Path | None = None,
    ) -> None:
        super().__init__(address, AgentLensHandler)
        self.loops_dir = loops_dir
        self.judge_env = judge_env
        self.agent_env = agent_env
        self.auth = AuthStore(auth_db or AUTH_DB)
        self.secure_cookie = bool(secure_cookie)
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
                "dir": cases_path,
                "injected": bool(spec.injected),
                "adapter_type": spec.adapter_type,
                "capabilities": list(spec.capabilities),
                "judge_profile": spec.judge_profile,
            }
            new_targets[spec.id] = short_name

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
                    "dir": aux_dir,
                    "injected": bool(aux_meta.get("injected", False)),
                    "adapter_type": spec.adapter_type,
                    "capabilities": list(spec.capabilities),
                    "judge_profile": spec.judge_profile,
                }

        new_case_index = {c.id: c for cases in new_suites.values() for c in cases}
        new_suite_of = {c.id: sid for sid, cases in new_suites.items() for c in cases}

        with self.suites_lock:
            self.suites = new_suites
            self.suite_specs = new_specs
            self.targets = new_targets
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
    ) -> tuple[dict, threading.Event]:
        job_id = uuid.uuid4().hex[:10]
        cancel_event = threading.Event()
        data = {
            "job_id": job_id,
            "status": "queued",
            "suite": suite,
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
        store = getattr(self.server, "index_store", None)
        if store is None:
            return None
        if store.results_dir != RESULTS_DIR or store.labels_file != LABELS_FILE:
            return None
        return store

    def _run_dir(self, run_id: str) -> Path | None:
        if not RUN_ID.match(run_id):
            return None
        target = RESULTS_DIR / run_id
        return target if (target / "traces.jsonl").is_file() else None

    def _detail(self, run_id: str) -> dict | None:
        """用例运行读 results/；chat-<日期> 读线上对话日志并即时判定（裁判命中缓存则不联网）。"""
        if not RUN_ID.match(run_id):
            return None
        chat = audit.chat_file(CHAT_DIR, run_id)
        if chat is not None:
            return audit.chat_detail(chat, self.server.judge_config())
        run_dir = self._run_dir(run_id)
        return None if run_dir is None else audit.run_detail(run_dir, self.server.case_index, self.server.suite_of)

    def _labels(self) -> dict[str, dict]:
        return {
            f"{key}|{target}": label
            for (key, target), label in audit.latest_labels(audit.load_labels(LABELS_FILE)).items()
        }

    def _queue(self) -> dict:
        return audit.review_queue(
            RESULTS_DIR, CHAT_DIR, self.server.case_index, audit.load_labels(LABELS_FILE), self.server.suite_of,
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
        if path == "/api/health":
            self._send_json({"ok": True})
            return
        if path == "/api/auth/me":
            user = self._current_user()
            if user is None:
                self._send_json({"authenticated": False, "needs_setup": self.server.auth.needs_setup()})
                return
            pending = self.server.auth.pending_count() if user["role"] == "admin" else 0
            self._send_json({"authenticated": True, "user": user, "pending_count": pending})
            return
        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        if path == "/api/settings":
            if self._require_role("admin") is None:
                return
            self._send_json(settings_payload(self.server.runtime_mode, self.server.judge_env, self.server.agent_env))
            return
        if path == "/api/users":
            if self._require_role("admin") is None:
                return
            self._send_json({
                "users": self.server.auth.list_users(),
                "pending_count": self.server.auth.pending_count(),
            })
            return

        if self._require_role("viewer") is None:
            return

        if path == "/api/catalog":
            with self.server.suites_lock:
                self._send_json(catalog_payload(
                    self.server.suites,
                    self.server.runtime_mode,
                    suite_specs=self.server.suite_specs,
                    targets=self.server.targets,
                ))
        elif path == "/api/agents":
            specs, errors = self.server.registry.scan(include_disabled=True)
            order_rank = {aid: idx for idx, aid in enumerate(_BUILTIN_ORDER)}
            specs.sort(key=lambda s: (order_rank.get(s.id, len(_BUILTIN_ORDER)), s.id))
            runs = audit.list_runs(RESULTS_DIR, CHAT_DIR, self.server.suite_of, index=self._index())
            self._send_json({
                "agents": [self._serialize_agent_entry(spec, runs) for spec in specs],
                "capabilities": list(ALL_CAPABILITIES),
                "errors": errors,
            })
        elif path == "/api/jobs":
            self._send_json({"jobs": self.server.list_jobs()})
        elif path == "/api/runs":
            self._send_json({"runs": audit.list_runs(RESULTS_DIR, CHAT_DIR, self.server.suite_of, index=self._index())})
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
        elif path.startswith("/api/runs/"):
            detail = self._detail(path.removeprefix("/api/runs/"))
            if detail is None:
                self._send_error_json("运行不存在", 404)
                return
            detail["labels"] = self._labels()
            self._send_json(detail)
        elif path == "/api/overview":
            queue = self._queue()
            idx = self._index()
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
            ov = audit.overview(
                audit.list_runs(RESULTS_DIR, CHAT_DIR, self.server.suite_of, index=idx), suite_ids, queue,
                audit.review_stats(LABELS_FILE, index=idx), len(audit.conversations(CHAT_DIR)),
            )
            ov["targets"] = targets_snap
            ov["suites"] = suites_snap
            self._send_json(ov)
        elif path == "/api/chats":
            self._send_json({"conversations": audit.conversations(CHAT_DIR)})
        elif path.startswith("/api/chats/"):
            cid = path.removeprefix("/api/chats/")
            detail = audit.conversation_detail(CHAT_DIR, cid, self.server.judge_config()) if RUN_ID.match(cid) else None
            if detail is None:
                self._send_error_json("会话不存在", 404)
                return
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
                RESULTS_DIR, CHAT_DIR, run_id, case_id, self.server.case_index, self.server.judge_config(),
                index=self._index(),
            ) if RUN_ID.match(run_id) and case_id else None
            if row is None:
                self._send_error_json("trace 不存在：?run=<run_id>&case=<case_id>", 404)
                return
            row["labels"] = self._labels()
            self._send_json(row)
        elif path == "/api/compare":
            query = parse_qs(url.query)
            details = [self._detail((query.get(k) or [""])[0]) for k in ("a", "b")]
            if None in details:
                self._send_error_json("对比需要两个存在的运行：?a=<run_id>&b=<run_id>", 404)
                return
            self._send_json(audit.compare_runs(*details))
        elif path == "/api/reviews":
            self._send_json(audit.review_stats(LABELS_FILE, index=self._index()))
        elif path == "/api/defects":
            self._send_json({"defects": list_defects(self.server.loops_dir)})
        else:
            self._send_error_json("接口不存在", 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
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
        cancel_job_route = re.fullmatch(r"/api/jobs/([0-9A-Za-z_-]{1,64})/cancel", path)
        queue_route = path == "/api/queues" or re.fullmatch(r"/api/queues/[0-9A-Za-z_-]{1,64}/items", path)
        approve_route = path.startswith("/api/defects/") and path.endswith("/approve")
        user_route = re.fullmatch(r"/api/users/(\d+)/(approve|reject|role|status|reset-password)", path)
        known_exact = (
            "/api/auth/login",
            "/api/auth/register",
            "/api/auth/password",
            "/api/run",
            "/api/reviews",
            "/api/settings",
            "/api/settings/test",
            "/api/agents",
            "/api/agents/test",
        )
        if (
            path not in known_exact
            and not name_route
            and not cancel_job_route
            and not queue_route
            and not approve_route
            and not user_route
        ):
            self._send_error_json("接口不存在", 404)
            return

        user: dict | None = None
        if path == "/api/auth/password":
            user = self._require_role("viewer")
            if user is None:
                return
        elif path == "/api/reviews" or queue_route:
            user = self._require_role("reviewer")
            if user is None:
                return
        elif (
            path in ("/api/settings", "/api/settings/test", "/api/run", "/api/agents", "/api/agents/test")
            or cancel_job_route
            or approve_route
            or name_route
            or user_route
        ):
            user = self._require_role("admin")
            if user is None:
                return

        payload = self._read_json_body()
        if payload is None:
            return

        if path == "/api/auth/login":
            try:
                logged_in = self.server.auth.authenticate(payload.get("username", ""), payload.get("password", ""))
            except AuthError as exc:
                self._send_error_json(str(exc), exc.status_code)
                return
            token = self.server.auth.create_session(logged_in["id"])
            pending = self.server.auth.pending_count() if logged_in["role"] == "admin" else 0
            self._send_json(
                {"authenticated": True, "user": logged_in, "pending_count": pending},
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
            if created["status"] == "active":
                token = self.server.auth.create_session(created["id"])
                self._send_json(
                    {"authenticated": True, "user": created, "pending_count": 0},
                    extra_headers=[self._session_cookie_header(token)],
                )
                return
            self._send_json({
                "authenticated": False,
                "pending": True,
                "user": created,
                "message": "注册已提交，请等待管理员审核通过后登录",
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
                    updated = self.server.auth.reset_password(target_id, payload.get("new_password", ""))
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
                    if "agent" in payload:
                        _write_env_config(self.server.agent_env, "AGENT_LLM_", payload["agent"])
                    if "mode" in payload:
                        mode = str(payload["mode"]).strip()
                        if mode not in ("offline", "live"):
                            raise ValueError("mode 必须是 offline 或 live")
                        self.server.runtime_mode = mode
            except ValueError as exc:
                self._send_error_json(str(exc))
                return
            self._send_json(settings_payload(self.server.runtime_mode, self.server.judge_env, self.server.agent_env))
            return

        if path == "/api/settings/test":
            try:
                res = test_api_connection(
                    str(payload.get("target") or ""), payload,
                    self.server.judge_env, self.server.agent_env,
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
            self._send_json({"label": records[0], "labels": records})
            return

        name = str(payload.get("name") or "").strip() or None
        if name is not None and not audit._NAME.match(name):
            self._send_error_json("名字只能用字母、数字和 . _ -，最长 32 位")
            return
        suite = payload.get("suite", "onegzus")
        with self.server.suites_lock:
            if suite not in self.server.suites:
                self._send_error_json(f"未知用例集：{suite}")
                return
            suite_cases = list(self.server.suites[suite])
            suite_meta = dict(self.server.suite_specs.get(suite) or SUITES.get(suite) or {})
        selected = payload.get("case_ids") or []
        if not isinstance(selected, list) or not all(isinstance(x, str) for x in selected):
            self._send_error_json("case_ids 必须是字符串数组")
            return
        try:
            chosen = _select_cases(suite_cases, selected)
        except ValueError as exc:
            self._send_error_json(str(exc))
            return

        live_record = self.server.runtime_mode == "live" and bool(payload.get("record", False))
        llm_judge = bool(payload.get("llm_judge", True))
        # 离线模式下「快速离线体检」承诺零联网：LLM 裁判只查本地缓存，未命中只标记降级
        judge_cache_only = self.server.runtime_mode != "live"
        # 注册表里配置的裁判规则（显式传入 suites 的旧式服务端没有这一项，沿用 campus）
        judge_profile = suite_meta.get("judge_profile") or "campus"
        agent_id = suite_meta.get("agent_id") or suite_meta.get("target") or suite
        try:
            if self.server.suites_from_registry and self.server.registry.get_agent(agent_id) is not None:
                adapter = self.server.registry.build_adapter(agent_id, record=live_record)
            elif suite in SUITES:
                adapter_cls = {
                    "onegzus": OneGzusAdapter,
                    "library": LibraryAdapter,
                    "multiturn": LibraryAdapter,
                    "dsh": DshAdapter,
                }.get(suite)
                adapter = adapter_cls(record=True) if (live_record and adapter_cls is not None) else SUITES[suite]["adapter"]()
            else:
                self._send_error_json(f"未找到可用适配器：{suite}", 404)
                return
        except RegistryError as exc:
            self._send_error_json(exc.message, exc.status_code)
            return
        suite_label = suite_meta.get("short") or suite_meta.get("label") or suite
        job, cancel_event = self.server.create_job(
            suite=suite,
            suite_label=suite_label,
            name=name,
            mode=self.server.runtime_mode,
            llm_judge=llm_judge,
            record=live_record,
            total=len(chosen),
        )
        worker = threading.Thread(
            target=_run_job_worker,
            args=(self.server, job["job_id"], cancel_event, suite_cases, adapter, selected, llm_judge, name, judge_cache_only, judge_profile),
            daemon=True,
        )
        worker.start()
        self._send_json(job, status=202)

    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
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
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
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
    LABELS_FILE, QUEUES_FILE, LOOPS_DIR, AUTH_DB, INDEX_DB = args.labels, args.queues, args.loops, args.auth_db, args.index_db

    if args.reset_demo:
        result = ensure_workspace_initialized(ROOT, args.seed_dir, force_reset=True)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0

    if args.init_workspace:
        seed = args.seed_dir if args.seed_dir.is_dir() else None
        ensure_workspace_initialized(ROOT, seed, force_reset=False)

    try:
        server = AgentLensHTTPServer(
            (args.host, args.port), None, auth_db=args.auth_db, secure_cookie=args.secure_cookie,
            index_db=args.index_db,
        )
    except OSError as exc:
        print(f"端口 {args.port} 启动失败：{exc}", file=sys.stderr)
        return 2

    actual_port = int(server.server_address[1])
    url = f"http://{args.host}:{actual_port}"
    print(f"AGENTLENS_READY {json.dumps({'host': args.host, 'port': actual_port})}", flush=True)
    print(f"AgentLens 审计台 → {url}", flush=True)
    print("已载入用例：" + "，".join(f"{sid} {len(c)} 条" for sid, c in server.suites.items()) + "；Ctrl+C 停止", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
