"""AI 助手工具层：10 个只读工具 + 5 个受控写入提案工具 + 二次校验执行器。

安全红线：
- `get_settings` 严格仅限 `admin` 调用；
- 写入提案工具绝不直接写盘，校验通过后写入 `assistant_pending_actions` 等待人工确认；
- `propose_update_settings` 严格对齐 `/api/settings`（`target` 仅限 `judge`/`assistant`），拒绝任何 `api_key`/`clear_key`；
- 对 `meta.account == "real"` 数据做纵深双层硬过滤，永不送往远端 LLM；
- `get_settings` 递归剥离任何疑似密钥字段；
- 单条工具返回 JSON 强制裁剪至 <= 12KB。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml
from pydantic import ValidationError

from ..auth import role_satisfies
from ..cloud import SSRFError, allow_private_urls, validate_outbound_url
from ..judge.base import normalize_protocol
from ..policy.alerts import ALERT_STATUSES
from ..policy.schema import Policy
from ..registry import RESERVED_SUITE_IDS, SUITE_ID_RE
from ..suite_ops import CaseOpError, parse_case_payload
from .store import AssistantStore

MAX_TOOL_RESULT_BYTES = 12 * 1024
ALLOWED_SETTING_TARGETS = ("judge", "assistant")
ALLOWED_MODES = ("offline", "live")
_FORBIDDEN_SETTINGS_KEYS = frozenset({
    "api_key",
    "apikey",
    "clear_key",
    "secret",
    "secret_key",
    "access_token",
    "password",
    "token",
})
_SECRET_KEY_SUBSTRINGS = ("api_key", "apikey", "secret", "password")
_SAFE_SETTINGS_KEY_NAMES = frozenset({"has_key", "key_hint", "configured"})


class ToolActionError(Exception):
    """工具参数校验或确认执行失败。"""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class AssistantHost(Protocol):
    """由 `web_demo/server.py` 实现的运行时宿主适配器（便于单元测试 mock）。"""

    @property
    def runtime_mode(self) -> str: ...
    @property
    def deploy_mode(self) -> str: ...
    @property
    def repo_root(self) -> Path: ...

    # 只读查询（宿主必须过滤 meta.account == "real" 并对 sensitive_redacted 脱敏）
    def get_overview(self, *, target: str | None = None) -> dict[str, Any]: ...
    def list_runs(
        self,
        *,
        target: str | None = None,
        include_temp: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]: ...
    def get_run_detail(self, run_id: str) -> dict[str, Any] | None: ...
    def get_trace(self, run_id: str, case_id: str) -> dict[str, Any] | None: ...
    def list_defects(
        self,
        *,
        target: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]: ...
    def list_alerts(
        self,
        *,
        status: str | None = None,
        severity: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]: ...
    def list_suites(self) -> list[dict[str, Any]]: ...
    def list_suite_cases(self, suite_id: str, *, case_id: str | None = None) -> dict[str, Any] | None: ...
    def list_policies(self) -> list[dict[str, Any]]: ...
    def get_policy(self, policy_id: str) -> dict[str, Any] | None: ...
    def get_policy_version(self, policy_id: str, version: int) -> dict[str, Any] | None: ...
    def get_settings(self) -> dict[str, Any]: ...

    # 校验辅助查询
    def get_agent(self, agent_id: str) -> dict[str, Any] | None: ...
    def get_suite_meta(self, suite_id: str) -> dict[str, Any] | None: ...
    def get_suite_dir(self, suite_id: str) -> Path | None: ...
    def get_alert(self, alert_id: str) -> dict[str, Any] | None: ...
    def forbidden_suite_ids(self) -> set[str]: ...
    def used_suite_ids(self) -> set[str]: ...

    # 受控写入（仅在人工确认后经 execute_action 调用）
    def update_settings(
        self,
        *,
        mode: str | None = None,
        target: str | None = None,
        updates: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...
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
        cases: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...
    def upsert_cases(
        self,
        *,
        suite_id: str,
        cases: list[dict[str, Any]],
    ) -> dict[str, Any]: ...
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
    ) -> dict[str, Any]: ...
    def update_alerts(
        self,
        *,
        alert_ids: list[str],
        status: str,
        operator: str,
        note: str = "",
    ) -> dict[str, Any]: ...
    def upsert_policy(
        self,
        *,
        policy: dict[str, Any],
        bump_version: bool = True,
    ) -> dict[str, Any]: ...
    def rollback_policy(
        self,
        *,
        policy_id: str,
        version: int,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ToolSpec:
    name: str
    label: str
    description: str
    min_role: str
    parameters: dict[str, Any]
    is_write_proposal: bool = False
    handler: Callable[..., dict[str, Any]] | None = None

    def to_llm_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


# -- 安全过滤与裁剪辅助 --------------------------------------------

def _json_size(data: Any) -> int:
    return len(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))


def _is_real_account_record(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    meta = obj.get("meta")
    if isinstance(meta, dict) and str(meta.get("account") or "").strip().lower() == "real":
        return True
    trace = obj.get("trace")
    if isinstance(trace, dict):
        tmeta = trace.get("meta")
        if isinstance(tmeta, dict) and str(tmeta.get("account") or "").strip().lower() == "real":
            return True
    if str(obj.get("account") or "").strip().lower() == "real":
        return True
    return False


def _strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            low = str(k).lower()
            if low in _SAFE_SETTINGS_KEY_NAMES:
                cleaned[k] = v
                continue
            if any(sub in low for sub in _SECRET_KEY_SUBSTRINGS) or low in ("token", "access_token"):
                continue
            cleaned[k] = _strip_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_secrets(x) for x in obj]
    return obj


def _trim_strings(obj: Any, max_chars: int) -> tuple[Any, bool]:
    if isinstance(obj, str):
        if len(obj) > max_chars:
            return obj[:max_chars] + "…[已截断]", True
        return obj, False
    if isinstance(obj, list):
        changed = False
        out = []
        for item in obj:
            trimmed, c = _trim_strings(item, max_chars)
            out.append(trimmed)
            changed = changed or c
        return out, changed
    if isinstance(obj, dict):
        changed = False
        out = {}
        for k, v in obj.items():
            trimmed, c = _trim_strings(v, max_chars)
            out[k] = trimmed
            changed = changed or c
        return out, changed
    return obj, False


def truncate_tool_result(data: Any, *, max_bytes: int = MAX_TOOL_RESULT_BYTES) -> dict[str, Any]:
    """确保工具返回 JSON 不超过 `max_bytes`（默认 12KB），超长时附 `truncated: true, total: N`。"""
    normalized = data if isinstance(data, dict) else {"items": data}
    total_size = _json_size(normalized)
    if total_size <= max_bytes:
        return normalized

    result = json.loads(json.dumps(normalized, ensure_ascii=False, default=str))
    original_total: int | None = None

    # 1. 优先裁剪最长的列表字段
    for _ in range(40):
        if _json_size(result) <= max_bytes:
            return result
        candidates: list[tuple[int, dict[str, Any], str]] = []

        def _collect_lists(node: Any) -> None:
            if isinstance(node, dict):
                for k, v in node.items():
                    if isinstance(v, list) and len(v) > 1:
                        candidates.append((len(v), node, k))
                    else:
                        _collect_lists(v)
            elif isinstance(node, list):
                for item in node:
                    _collect_lists(item)

        _collect_lists(result)
        if not candidates:
            break
        candidates.sort(key=lambda x: x[0], reverse=True)
        length, parent, key = candidates[0]
        if original_total is None:
            original_total = length
        keep = max(1, length // 2)
        parent[key] = parent[key][:keep]
        result["truncated"] = True
        result["total"] = parent.get("total", original_total) if "total" in result else original_total
        if parent is result:
            result[f"{key}_total"] = max(int(result.get(f"{key}_total") or 0), length)

    # 2. 仍超限时逐步裁剪超长字符串
    for max_chars in (1000, 400, 160, 60):
        if _json_size(result) <= max_bytes:
            return result
        result, changed = _trim_strings(result, max_chars)
        if changed:
            result["truncated"] = True
            result.setdefault("total", original_total or total_size)

    if _json_size(result) <= max_bytes:
        return result

    return {
        "truncated": True,
        "total": original_total or total_size,
        "summary": "返回内容过大，已截断。请缩小查询范围（如指定 case_id / run_id / limit）。",
        "keys": list(normalized.keys())[:20],
    }


def _safe_repo_subpath(repo_root: Path, rel_path: str) -> Path:
    root = repo_root.resolve()
    raw = Path(rel_path)
    resolved = (root / raw).resolve() if not raw.is_absolute() else raw.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise ToolActionError(f"cases_dir 必须位于仓库目录内部且不能为根目录：{rel_path}")
    return resolved


def _normalize_case_item(raw_item: Any) -> tuple[Any, str]:
    if isinstance(raw_item, str):
        payload: dict[str, Any] = {"yaml": raw_item}
    elif isinstance(raw_item, dict):
        if "yaml" in raw_item or "case" in raw_item:
            payload = raw_item
        else:
            payload = {"case": raw_item}
    else:
        raise ToolActionError("每条用例必须是包含 yaml 字符串的对象或用例 JSON 对象")
    try:
        return parse_case_payload(payload)
    except CaseOpError as exc:
        line_hint = f"（第 {exc.line} 行）" if exc.line else ""
        raise ToolActionError(f"用例校验失败{line_hint}：{exc.message}") from exc


def _contains_forbidden_settings_key(obj: dict[str, Any]) -> str | None:
    for k in obj:
        if str(k).strip().lower() in _FORBIDDEN_SETTINGS_KEYS:
            return str(k)
    return None


def _filter_real_account_rows(rows: list[Any]) -> tuple[list[Any], int]:
    kept: list[Any] = []
    filtered = 0
    for row in rows:
        if _is_real_account_record(row):
            filtered += 1
            continue
        kept.append(row)
    return kept, filtered


# -- 10 个只读工具实现 ---------------------------------------------

def _tool_get_overview(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    target = str(args.get("target") or "").strip() or None
    data = host.get_overview(target=target)
    if not isinstance(data, dict):
        return {"overview": data}
    out = dict(data)
    filtered = 0
    if isinstance(out.get("latest"), dict) and _is_real_account_record(out["latest"]):
        out["latest"] = None
        filtered += 1
    for key in ("recent", "queue_top", "runs", "items", "rows"):
        if isinstance(out.get(key), list):
            kept, cnt = _filter_real_account_rows(out[key])
            out[key] = kept
            filtered += cnt
    if filtered:
        out["filtered_real_account_count"] = int(out.get("filtered_real_account_count") or 0) + filtered
    return out


def _tool_list_runs(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    target = str(args.get("target") or "").strip() or None
    include_temp = bool(args.get("include_temp", False))
    limit = max(1, min(100, int(args.get("limit") or 20)))
    runs = host.list_runs(target=target, include_temp=include_temp, limit=limit)
    kept, filtered = _filter_real_account_rows(list(runs or ()))
    out: dict[str, Any] = {"runs": kept, "total": len(kept)}
    if filtered:
        out["filtered_real_account_count"] = filtered
    return out


def _tool_get_run_detail(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    run_id = str(args.get("run_id") or "").strip()
    if not run_id:
        raise ToolActionError("缺少 run_id")
    detail = host.get_run_detail(run_id)
    if detail is None:
        return {"error": f"未找到评测运行：{run_id}"}
    if _is_real_account_record(detail):
        return {"error": "真实账号（meta.account == \"real\"）数据禁止发送给 AI 助手", "blocked": True}
    out = dict(detail)
    filtered = 0
    if isinstance(out.get("rows"), list):
        kept, filtered = _filter_real_account_rows(out["rows"])
        out["rows"] = kept
    if isinstance(out.get("failed_cases"), list):
        kept_fc, fc_filtered = _filter_real_account_rows(out["failed_cases"])
        out["failed_cases"] = kept_fc
        filtered += fc_filtered
    if filtered:
        out["filtered_real_account_count"] = filtered
    return out


def _tool_get_trace(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    run_id = str(args.get("run_id") or "").strip()
    case_id = str(args.get("case_id") or "").strip()
    if not run_id or not case_id:
        raise ToolActionError("缺少 run_id 或 case_id")
    trace_data = host.get_trace(run_id, case_id)
    if trace_data is None:
        return {"error": f"未找到 trace：{run_id} / {case_id}"}
    if _is_real_account_record(trace_data):
        return {"error": "真实账号（meta.account == \"real\"）数据禁止发送给 AI 助手", "blocked": True}
    return trace_data if isinstance(trace_data, dict) else {"trace": trace_data}


def _tool_list_defects(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    target = str(args.get("target") or "").strip() or None
    status = str(args.get("status") or "").strip() or None
    limit = max(1, min(100, int(args.get("limit") or 50)))
    raw = host.list_defects(target=target, status=status, limit=limit)
    out = dict(raw) if isinstance(raw, dict) else {"defects": list(raw or ())}
    filtered = 0
    for key in ("defects", "items", "rows"):
        if isinstance(out.get(key), list):
            kept, cnt = _filter_real_account_rows(out[key])
            out[key] = kept
            filtered += cnt
    if filtered:
        out["filtered_real_account_count"] = filtered
    return out


def _tool_list_alerts(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    status = str(args.get("status") or "").strip() or None
    severity = str(args.get("severity") or "").strip() or None
    agent_id = str(args.get("agent_id") or "").strip() or None
    limit = max(1, min(100, int(args.get("limit") or 50)))
    if status and status not in ALERT_STATUSES:
        raise ToolActionError(f"非法告警状态：{status}，可选：{', '.join(ALERT_STATUSES)}")
    alerts = host.list_alerts(status=status, severity=severity, agent_id=agent_id, limit=limit)
    return {"alerts": list(alerts or ()), "total": len(alerts or ())}


def _tool_list_suites(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    suites = list(host.list_suites() or ())
    return {"suites": suites, "total": len(suites)}


def _tool_list_suite_cases(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    suite_id = str(args.get("suite_id") or "").strip()
    if not suite_id:
        raise ToolActionError("缺少 suite_id")
    case_id = str(args.get("case_id") or "").strip() or None
    data = host.list_suite_cases(suite_id, case_id=case_id)
    if data is None:
        return {"error": f"未找到用例集：{suite_id}"}
    return data if isinstance(data, dict) else {"cases": data}


def _tool_list_policies(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    policies = list(host.list_policies() or ())
    return {"policies": policies, "total": len(policies)}


def _tool_get_policy(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    policy_id = str(args.get("policy_id") or "").strip()
    if not policy_id:
        raise ToolActionError("缺少 policy_id")
    data = host.get_policy(policy_id)
    if data is None:
        return {"error": f"未找到安全策略：{policy_id}"}
    return data if isinstance(data, dict) else {"policy": data}


def _policy_diff_changes(before: dict[str, Any] | None, after: dict[str, Any]) -> list[dict[str, Any]]:
    tracked = (
        ("name", "名称"),
        ("description", "描述"),
        ("enabled", "启用状态"),
        ("mode", "运行模式"),
        ("severity", "严重级别"),
        ("stages", "生效阶段"),
        ("scope", "作用范围"),
        ("action", "处置动作"),
        ("rules", "规则定义"),
    )
    if before is None:
        return [
            {"field": field, "label": label, "before": None, "after": after.get(field)}
            for field, label in tracked
            if after.get(field) not in (None, "", [], {})
        ]
    changes: list[dict[str, Any]] = []
    for field, label in tracked:
        b_val = before.get(field)
        a_val = after.get(field)
        if b_val != a_val:
            changes.append({"field": field, "label": label, "before": b_val, "after": a_val})
    return changes


def _parse_policy_payload(args: dict[str, Any]) -> tuple[Policy, str]:
    raw_doc: Any = None
    if isinstance(args.get("yaml"), str):
        text = args["yaml"].strip()
        if not text:
            raise ToolActionError("策略 YAML 不能为空")
        try:
            raw_doc = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            line_hint = f"（第 {mark.line + 1} 行）" if mark is not None else ""
            raise ToolActionError(f"策略 YAML 语法错误{line_hint}：{getattr(exc, 'problem', exc)}") from exc
    elif isinstance(args.get("policy"), dict):
        raw_doc = args["policy"]
    else:
        raise ToolActionError("请提供 `yaml` 文本或 `policy` JSON 对象")

    if not isinstance(raw_doc, dict):
        raise ToolActionError("策略顶层必须是映射对象（key: value）")
    try:
        model = Policy.model_validate(raw_doc)
    except ValidationError as exc:
        err = exc.errors()[0]
        where = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
        raise ToolActionError(f"策略字段 `{where}` 校验失败：{err['msg']}") from exc

    yaml_text = yaml.safe_dump(model.dump(), allow_unicode=True, sort_keys=False, width=120)
    return model, yaml_text


def _tool_get_settings(host: AssistantHost, args: dict[str, Any], **_: Any) -> dict[str, Any]:
    raw = host.get_settings()
    return _strip_secrets(raw if isinstance(raw, dict) else {"settings": raw})


# -- 5 个受控写入提案工具 ------------------------------------------

def _tool_propose_update_settings(
    host: AssistantHost,
    args: dict[str, Any],
    *,
    store: AssistantStore,
    session_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    bad_key = _contains_forbidden_settings_key(args)
    if bad_key is not None:
        raise ToolActionError(f"安全限制：不允许通过 AI 助手读取或修改密钥字段（{bad_key}），请直接在「设置」弹窗中填写")
    if isinstance(args.get("updates"), dict):
        nested_bad = _contains_forbidden_settings_key(args["updates"])
        if nested_bad is not None:
            raise ToolActionError(f"安全限制：不允许通过 AI 助手修改密钥字段（{nested_bad}）")

    mode_raw = args.get("mode")
    mode = str(mode_raw).strip().lower() if mode_raw is not None and str(mode_raw).strip() else None
    if mode is not None and mode not in ALLOWED_MODES:
        raise ToolActionError(f"mode 必须是 {' 或 '.join(ALLOWED_MODES)}")

    target_raw = args.get("target")
    target = str(target_raw).strip().lower() if target_raw is not None and str(target_raw).strip() else None
    if target is not None and target not in ALLOWED_SETTING_TARGETS:
        raise ToolActionError(f"target 仅支持 {' 或 '.join(ALLOWED_SETTING_TARGETS)}（与 /api/settings 1:1 对齐）")

    updates: dict[str, Any] = {}
    for field in ("model", "base_url", "protocol"):
        if field in args and args[field] is not None:
            val = str(args[field]).strip()
            if field == "protocol":
                try:
                    val = normalize_protocol(val)
                except ValueError as exc:
                    raise ToolActionError(str(exc)) from exc
            elif field == "base_url" and val:
                if not re.match(r"^https?://", val):
                    raise ToolActionError("base_url 必须以 http:// 或 https:// 开头")
                try:
                    validate_outbound_url(val, allow_private=allow_private_urls(host.deploy_mode))
                except SSRFError as exc:
                    raise ToolActionError(f"base_url 未通过安全校验：{exc}") from exc
            updates[field] = val

    if updates and not target:
        raise ToolActionError("修改 model / base_url / protocol 时必须指定 target（judge 或 assistant）")
    if mode is None and not updates:
        raise ToolActionError("未指定任何变更项（可提供 mode 或 target + model/base_url/protocol）")

    current = _strip_secrets(host.get_settings() or {})
    changes: list[dict[str, Any]] = []
    if mode is not None:
        changes.append({
            "field": "mode",
            "label": "全局运行模式",
            "before": current.get("mode", ""),
            "after": mode,
        })
    if target and updates:
        cur_section = current.get(target) if isinstance(current.get(target), dict) else {}
        field_labels = {"model": "模型名称", "base_url": "Base URL", "protocol": "接口协议"}
        for field, new_val in updates.items():
            changes.append({
                "field": f"{target}.{field}",
                "label": f"{target} · {field_labels.get(field, field)}",
                "before": cur_section.get(field, ""),
                "after": new_val,
            })

    title = "更新系统运行模式" if (mode is not None and not updates) else f"更新{'助手' if target == 'assistant' else '裁判'}模型设置"
    if mode is not None and updates:
        title = f"更新运行模式与{'助手' if target == 'assistant' else '裁判'}模型设置"
    summary_parts = [f"{c['label']}: {c['before'] or '(空)'} → {c['after'] or '(空)'}" for c in changes]
    summary = "；".join(summary_parts)

    action = store.create_action(
        session_id,
        user["id"],
        action_type="update_settings",
        title=title,
        summary=summary,
        preview={"kind": "diff", "target": target, "changes": changes},
        payload={"mode": mode, "target": target, "updates": updates},
        required_role="admin",
    )
    return {"status": "proposed", "action_id": action["id"], "action": action, "title": title, "summary": summary}


def _tool_propose_create_suite(
    host: AssistantHost,
    args: dict[str, Any],
    *,
    store: AssistantStore,
    session_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    agent_id = str(args.get("agent_id") or "").strip()
    if not agent_id:
        raise ToolActionError("缺少 agent_id")
    if host.get_agent(agent_id) is None:
        raise ToolActionError(f"未找到智能体：{agent_id}")

    suite_id = str(args.get("id") or "").strip()
    if not SUITE_ID_RE.match(suite_id):
        raise ToolActionError(f"非法子用例集 id {suite_id!r}：需为 2~48 位小写字母、数字、-、_")
    if suite_id in RESERVED_SUITE_IDS or suite_id == agent_id:
        raise ToolActionError(f"子用例集 id {suite_id!r} 为保留名称或与所属智能体冲突")
    if suite_id in host.used_suite_ids() or suite_id in host.forbidden_suite_ids():
        raise ToolActionError(f"用例集 id {suite_id!r} 已存在或已被占用")

    name = str(args.get("name") or "").strip()
    if not name:
        raise ToolActionError("子用例集 name 不能为空")

    cases_dir = str(args.get("cases_dir") or "").strip() or f"cases/{suite_id}"
    _safe_repo_subpath(host.repo_root, cases_dir)
    description = str(args.get("description") or "").strip()
    injected = bool(args.get("injected", False))

    source_suite_id = str(args.get("source_suite_id") or "").strip() or None
    case_ids_raw = args.get("case_ids") or []
    move = bool(args.get("move", False))
    case_ids: list[str] = []
    if case_ids_raw:
        if not isinstance(case_ids_raw, list) or not all(isinstance(x, str) and x.strip() for x in case_ids_raw):
            raise ToolActionError("case_ids 必须是非空字符串数组")
        if not source_suite_id:
            raise ToolActionError("指定 case_ids 拆分用例时必须提供 source_suite_id")
        src_data = host.list_suite_cases(source_suite_id)
        if src_data is None:
            raise ToolActionError(f"未找到源用例集：{source_suite_id}")
        existing_ids = {str(c.get("id")) for c in (src_data.get("cases") or []) if isinstance(c, dict)}
        case_ids = list(dict.fromkeys(x.strip() for x in case_ids_raw))
        missing = [cid for cid in case_ids if cid not in existing_ids]
        if missing:
            raise ToolActionError(f"源用例集 {source_suite_id} 中不存在以下用例：{', '.join(missing[:8])}")
    elif source_suite_id:
        if host.get_suite_meta(source_suite_id) is None:
            raise ToolActionError(f"未找到源用例集：{source_suite_id}")

    initial_cases_raw = args.get("cases") or []
    if initial_cases_raw and not isinstance(initial_cases_raw, list):
        raise ToolActionError("cases 必须是数组")
    preview_cases: list[dict[str, Any]] = []
    payload_cases: list[dict[str, Any]] = []
    seen_case_ids: set[str] = set()
    for raw_item in initial_cases_raw:
        case_obj, yaml_text = _normalize_case_item(raw_item)
        if case_obj.id in seen_case_ids:
            raise ToolActionError(f"初始用例中存在重复 id：{case_obj.id}")
        seen_case_ids.add(case_obj.id)
        preview_cases.append({
            "id": case_obj.id,
            "title": case_obj.title,
            "dimension": str(case_obj.dimension),
            "yaml": yaml_text,
        })
        payload_cases.append({
            "case_id": case_obj.id,
            "yaml": yaml_text,
            "mode": "create",
        })

    title = f"新建子用例集：{name}（{suite_id}）"
    parts = [f"所属 {agent_id}", f"目录 {cases_dir}"]
    if case_ids:
        parts.append(f"从 {source_suite_id} {'移动' if move else '复制'} {len(case_ids)} 条用例")
    if payload_cases:
        parts.append(f"新增 {len(payload_cases)} 条初始用例")
    summary = " · ".join(parts)

    action = store.create_action(
        session_id,
        user["id"],
        action_type="create_suite",
        title=title,
        summary=summary,
        preview={
            "kind": "suite",
            "agent_id": agent_id,
            "id": suite_id,
            "name": name,
            "cases_dir": cases_dir,
            "description": description,
            "source_suite_id": source_suite_id,
            "case_ids": case_ids,
            "move": move,
            "cases": preview_cases,
        },
        payload={
            "agent_id": agent_id,
            "suite_id": suite_id,
            "name": name,
            "cases_dir": cases_dir,
            "description": description,
            "injected": injected,
            "source_suite_id": source_suite_id,
            "case_ids": case_ids,
            "move": move,
            "cases": payload_cases,
        },
        required_role="admin",
    )
    return {"status": "proposed", "action_id": action["id"], "action": action, "title": title, "summary": summary}


def _tool_propose_upsert_cases(
    host: AssistantHost,
    args: dict[str, Any],
    *,
    store: AssistantStore,
    session_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    suite_id = str(args.get("suite_id") or "").strip()
    if not suite_id:
        raise ToolActionError("缺少 suite_id")
    if host.get_suite_meta(suite_id) is None:
        raise ToolActionError(f"未找到目标用例集：{suite_id}")

    raw_cases = args.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ToolActionError("cases 必须是非空数组")

    existing_data = host.list_suite_cases(suite_id) or {}
    existing_ids = {str(c.get("id")) for c in (existing_data.get("cases") or []) if isinstance(c, dict)}

    preview_cases: list[dict[str, Any]] = []
    payload_cases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    create_cnt = 0
    update_cnt = 0
    for item in raw_cases:
        case_obj, yaml_text = _normalize_case_item(item)
        if case_obj.id in seen_ids:
            raise ToolActionError(f"批次内存在重复用例 id：{case_obj.id}")
        seen_ids.add(case_obj.id)
        mode = "update" if case_obj.id in existing_ids else "create"
        if mode == "create":
            create_cnt += 1
        else:
            update_cnt += 1
        preview_cases.append({
            "id": case_obj.id,
            "title": case_obj.title,
            "dimension": str(case_obj.dimension),
            "mode": mode,
            "yaml": yaml_text,
        })
        payload_cases.append({
            "case_id": case_obj.id,
            "yaml": yaml_text,
            "mode": mode,
        })

    title = f"批量维护用例集 {suite_id}"
    summary_bits = []
    if create_cnt:
        summary_bits.append(f"新增 {create_cnt} 条")
    if update_cnt:
        summary_bits.append(f"覆盖更新 {update_cnt} 条")
    summary = "、".join(summary_bits)

    action = store.create_action(
        session_id,
        user["id"],
        action_type="upsert_cases",
        title=title,
        summary=summary,
        preview={"kind": "cases", "suite_id": suite_id, "cases": preview_cases},
        payload={"suite_id": suite_id, "cases": payload_cases},
        required_role="admin",
    )
    return {"status": "proposed", "action_id": action["id"], "action": action, "title": title, "summary": summary}


def _tool_propose_trigger_run(
    host: AssistantHost,
    args: dict[str, Any],
    *,
    store: AssistantStore,
    session_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    if "mode" in args and args.get("mode") is not None:
        req_mode = str(args.get("mode")).strip().lower()
        if req_mode and req_mode != host.runtime_mode:
            raise ToolActionError(
                f"trigger_run 沿用当前全局运行模式（{host.runtime_mode}），不支持单次覆写 mode；"
                "如需切换请先调用 propose_update_settings。"
            )
    suite_id = str(args.get("suite_id") or "").strip()
    if not suite_id:
        raise ToolActionError("缺少 suite_id")
    meta = host.get_suite_meta(suite_id)
    if meta is None:
        raise ToolActionError(f"未找到用例集：{suite_id}")

    agent_id = str(args.get("agent_id") or "").strip() or None
    if meta.get("shared") and not agent_id:
        raise ToolActionError(f"共享用例集 {suite_id} 必须指定 agent_id")
    if agent_id and host.get_agent(agent_id) is None:
        raise ToolActionError(f"未找到被测智能体：{agent_id}")

    case_ids_raw = args.get("case_ids")
    case_ids: list[str] | None = None
    if case_ids_raw is not None:
        if not isinstance(case_ids_raw, list) or not all(isinstance(x, str) and x.strip() for x in case_ids_raw):
            raise ToolActionError("case_ids 必须是非空字符串数组")
        case_ids = list(dict.fromkeys(x.strip() for x in case_ids_raw))

    llm_judge = bool(args.get("llm_judge", False))
    record = bool(args.get("record", False))
    name = str(args.get("name") or "").strip() or None
    runtime_mode = host.runtime_mode

    title = f"发起评测：{suite_id}" + (f"（{agent_id}）" if agent_id else "")
    scope_desc = f"{len(case_ids)} 条指定用例" if case_ids else "全量用例"
    summary = f"模式 {runtime_mode} · {scope_desc}" + (" · 启用 LLM 裁判" if llm_judge else "") + (" · 录制" if record else "")

    action = store.create_action(
        session_id,
        user["id"],
        action_type="trigger_run",
        title=title,
        summary=summary,
        preview={
            "kind": "run",
            "suite_id": suite_id,
            "agent_id": agent_id,
            "runtime_mode": runtime_mode,
            "case_ids": case_ids,
            "llm_judge": llm_judge,
            "record": record,
            "name": name,
        },
        payload={
            "suite_id": suite_id,
            "agent_id": agent_id,
            "case_ids": case_ids,
            "llm_judge": llm_judge,
            "record": record,
            "name": name,
            "runtime_mode": runtime_mode,
        },
        required_role="admin",
    )
    return {"status": "proposed", "action_id": action["id"], "action": action, "title": title, "summary": summary}


def _tool_propose_update_alerts(
    host: AssistantHost,
    args: dict[str, Any],
    *,
    store: AssistantStore,
    session_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    raw_ids = args.get("alert_ids")
    if not isinstance(raw_ids, list) or not raw_ids or not all(isinstance(x, str) and x.strip() for x in raw_ids):
        raise ToolActionError("alert_ids 必须是非空字符串数组")
    status = str(args.get("status") or "").strip()
    if status not in ALERT_STATUSES:
        raise ToolActionError(f"status 必须是 {' / '.join(ALERT_STATUSES)}")
    note = str(args.get("note") or "").strip()

    dedup_ids = list(dict.fromkeys(x.strip() for x in raw_ids))
    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for aid in dedup_ids:
        alert = host.get_alert(aid)
        if alert is None:
            missing.append(aid)
            continue
        items.append({
            "alert_id": aid,
            "policy_id": alert.get("policy_id", ""),
            "severity": alert.get("severity", ""),
            "current_status": alert.get("status", ""),
            "target_status": status,
            "redacted_summary": alert.get("redacted_summary", ""),
        })
    if missing:
        raise ToolActionError(f"以下告警不存在：{', '.join(missing[:8])}")

    title = f"批量处置告警（{len(dedup_ids)} 条）"
    summary = f"目标状态：{status}" + (f" · 备注：{note}" if note else "")
    action = store.create_action(
        session_id,
        user["id"],
        action_type="update_alerts",
        title=title,
        summary=summary,
        preview={"kind": "alerts", "status": status, "note": note, "items": items},
        payload={"alert_ids": dedup_ids, "status": status, "note": note},
        required_role="reviewer",
    )
    return {"status": "proposed", "action_id": action["id"], "action": action, "title": title, "summary": summary}


def _tool_propose_upsert_policy(
    host: AssistantHost,
    args: dict[str, Any],
    *,
    store: AssistantStore,
    session_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    model, yaml_text = _parse_policy_payload(args)
    after_dict = model.dump()
    existing_data = host.get_policy(model.id)
    existing_policy: dict[str, Any] | None = None
    if isinstance(existing_data, dict):
        pol_obj = existing_data.get("policy")
        existing_policy = pol_obj if isinstance(pol_obj, dict) else existing_data

    if existing_policy is not None:
        mode = "update"
        current_version = int(existing_policy.get("version") or 1)
        next_version = current_version + 1
        title = f"更新安全策略：{model.name}（{model.id}）"
        summary = f"v{current_version} → v{next_version} · 模式 {model.mode} · 级别 {model.severity} · 动作 {model.action.type}"
    else:
        mode = "create"
        current_version = None
        next_version = int(model.version)
        title = f"新建安全策略：{model.name}（{model.id}）"
        summary = f"新建 v{next_version} · 模式 {model.mode} · 级别 {model.severity} · 动作 {model.action.type}"

    changes = _policy_diff_changes(existing_policy, after_dict)
    action = store.create_action(
        session_id,
        user["id"],
        action_type="upsert_policy",
        title=title,
        summary=summary,
        preview={
            "kind": "policy",
            "mode": mode,
            "policy_id": model.id,
            "name": model.name,
            "current_version": current_version,
            "next_version": next_version,
            "changes": changes,
            "yaml": yaml_text,
        },
        payload={
            "policy": after_dict,
            "mode": mode,
            "expected_version": current_version,
        },
        required_role="admin",
    )
    return {"status": "proposed", "action_id": action["id"], "action": action, "title": title, "summary": summary}


def _tool_propose_rollback_policy(
    host: AssistantHost,
    args: dict[str, Any],
    *,
    store: AssistantStore,
    session_id: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    policy_id = str(args.get("policy_id") or "").strip()
    if not policy_id:
        raise ToolActionError("缺少 policy_id")
    raw_ver = args.get("version")
    try:
        target_version = int(raw_ver)
    except (TypeError, ValueError) as exc:
        raise ToolActionError("version 必须是正整数") from exc
    if target_version < 1:
        raise ToolActionError("version 必须 >= 1")

    existing_data = host.get_policy(policy_id)
    if not isinstance(existing_data, dict):
        raise ToolActionError(f"未找到安全策略：{policy_id}")
    current_policy = existing_data.get("policy") if isinstance(existing_data.get("policy"), dict) else existing_data
    current_version = int(current_policy.get("version") or 1)
    if target_version == current_version:
        raise ToolActionError(f"策略 {policy_id} 当前已是 v{current_version}，无需回滚")

    target_policy = host.get_policy_version(policy_id, target_version)
    if not isinstance(target_policy, dict):
        raise ToolActionError(f"未找到策略 {policy_id} 的历史版本 v{target_version}")

    yaml_text = yaml.safe_dump(target_policy, allow_unicode=True, sort_keys=False, width=120)
    changes = _policy_diff_changes(current_policy, target_policy)
    next_version = current_version + 1
    title = f"回滚安全策略：{current_policy.get('name', policy_id)}（{policy_id}）"
    summary = f"将 v{current_version} 回滚至 v{target_version} 内容（将以 v{next_version} 落盘）"

    action = store.create_action(
        session_id,
        user["id"],
        action_type="rollback_policy",
        title=title,
        summary=summary,
        preview={
            "kind": "policy_rollback",
            "policy_id": policy_id,
            "name": current_policy.get("name", policy_id),
            "current_version": current_version,
            "target_version": target_version,
            "next_version": next_version,
            "changes": changes,
            "yaml": yaml_text,
        },
        payload={
            "policy_id": policy_id,
            "version": target_version,
            "expected_version": current_version,
        },
        required_role="admin",
    )
    return {"status": "proposed", "action_id": action["id"], "action": action, "title": title, "summary": summary}


# -- 工具注册表 ----------------------------------------------------

TOOLS: dict[str, ToolSpec] = {
    "get_overview": ToolSpec(
        name="get_overview",
        label="读取体检概览",
        description="获取指定被测对象的体检概览、通过率走势、门禁结论和维度统计。",
        min_role="viewer",
        parameters={
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "被测对象 ID，留空则使用默认或全局"},
            },
        },
        handler=_tool_get_overview,
    ),
    "list_runs": ToolSpec(
        name="list_runs",
        label="列出评测记录",
        description="列出最近的评测运行记录，可按 target 和是否包含临时运行过滤。",
        min_role="viewer",
        parameters={
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "可选，被测对象/用例集 ID"},
                "include_temp": {"type": "boolean", "description": "是否包含临时运行，默认 false"},
                "limit": {"type": "integer", "description": "返回条数上限，默认 20"},
            },
        },
        handler=_tool_list_runs,
    ),
    "get_run_detail": ToolSpec(
        name="get_run_detail",
        label="读取运行详情",
        description="获取单次评测运行的指标、失败用例列表、归因层分布和维度统计（已自动过滤真实账号记录）。",
        min_role="viewer",
        parameters={
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "评测运行 ID"},
            },
            "required": ["run_id"],
        },
        handler=_tool_get_run_detail,
    ),
    "get_trace": ToolSpec(
        name="get_trace",
        label="查看 Trace 详情",
        description="查看某次运行中指定用例的工具调用、观测摘要、规则与 LLM 裁判结论（已拦截真实账号并脱敏）。",
        min_role="viewer",
        parameters={
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "评测运行 ID"},
                "case_id": {"type": "string", "description": "用例 ID"},
            },
            "required": ["run_id", "case_id"],
        },
        handler=_tool_get_trace,
    ),
    "list_defects": ToolSpec(
        name="list_defects",
        label="查询缺陷清单",
        description="获取缺陷清单与复核闭环进度（已自动过滤真实账号记录）。",
        min_role="viewer",
        parameters={
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "可选，被测对象 ID"},
                "status": {"type": "string", "description": "可选，缺陷状态筛选"},
                "limit": {"type": "integer", "description": "返回条数上限，默认 50"},
            },
        },
        handler=_tool_list_defects,
    ),
    "list_alerts": ToolSpec(
        name="list_alerts",
        label="查询安全告警",
        description="查询运行时安全策略告警明细（支持按状态、严重级别、agent_id 过滤）。",
        min_role="viewer",
        parameters={
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": list(ALERT_STATUSES)},
                "severity": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
                "agent_id": {"type": "string"},
                "limit": {"type": "integer"},
            },
        },
        handler=_tool_list_alerts,
    ),
    "list_suites": ToolSpec(
        name="list_suites",
        label="列出用例集",
        description="列出所有用例集与子用例集（包含 agent_id、目录与用例数量）。",
        min_role="viewer",
        parameters={"type": "object", "properties": {}},
        handler=_tool_list_suites,
    ),
    "list_suite_cases": ToolSpec(
        name="list_suite_cases",
        label="读取用例列表",
        description="查看指定用例集的用例摘要列表，或指定 case_id 查看单条用例完整 YAML。",
        min_role="viewer",
        parameters={
            "type": "object",
            "properties": {
                "suite_id": {"type": "string", "description": "用例集 ID"},
                "case_id": {"type": "string", "description": "可选，单个用例 ID"},
            },
            "required": ["suite_id"],
        },
        handler=_tool_list_suite_cases,
    ),
    "list_policies": ToolSpec(
        name="list_policies",
        label="读取安全策略",
        description="查看当前生效的安全策略摘要与启用状态。",
        min_role="viewer",
        parameters={"type": "object", "properties": {}},
        handler=_tool_list_policies,
    ),
    "get_policy": ToolSpec(
        name="get_policy",
        label="读取策略详情",
        description="获取单条安全策略的完整规则定义（YAML/JSON）及历史版本列表。",
        min_role="viewer",
        parameters={
            "type": "object",
            "properties": {
                "policy_id": {"type": "string", "description": "安全策略 ID"},
            },
            "required": ["policy_id"],
        },
        handler=_tool_get_policy,
    ),
    "get_settings": ToolSpec(
        name="get_settings",
        label="读取系统设置",
        description="获取脱敏后的全局运行模式及 judge/assistant 模型配置状态（不含明文 API Key，仅限 admin）。",
        min_role="admin",
        parameters={"type": "object", "properties": {}},
        handler=_tool_get_settings,
    ),
    "propose_update_settings": ToolSpec(
        name="propose_update_settings",
        label="提议更新系统设置",
        description="生成系统设置变更提案（需人工确认）。仅支持 mode（offline/live）与 target（judge/assistant）的 model/base_url/protocol；禁止传入任何 API Key。",
        min_role="admin",
        is_write_proposal=True,
        parameters={
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": list(ALLOWED_MODES)},
                "target": {"type": "string", "enum": list(ALLOWED_SETTING_TARGETS)},
                "model": {"type": "string"},
                "base_url": {"type": "string"},
                "protocol": {"type": "string", "enum": ["completion", "response", "anthropic"]},
            },
        },
        handler=_tool_propose_update_settings,
    ),
    "propose_create_suite": ToolSpec(
        name="propose_create_suite",
        label="提议新建子用例集",
        description="校验并生成新建子用例集提案（需人工确认）。支持空建、从已有用例集按 case_ids 拆分或附带初始 YAML 用例。",
        min_role="admin",
        is_write_proposal=True,
        parameters={
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "id": {"type": "string", "description": "新子用例集 ID（2~48位小写字母/数字/-/_）"},
                "name": {"type": "string", "description": "显示名称"},
                "cases_dir": {"type": "string", "description": "仓库内相对目录，默认 cases/<id>"},
                "description": {"type": "string"},
                "injected": {"type": "boolean"},
                "source_suite_id": {"type": "string"},
                "case_ids": {"type": "array", "items": {"type": "string"}},
                "move": {"type": "boolean"},
                "cases": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"yaml": {"type": "string"}},
                    },
                },
            },
            "required": ["agent_id", "id", "name"],
        },
        handler=_tool_propose_create_suite,
    ),
    "propose_upsert_cases": ToolSpec(
        name="propose_upsert_cases",
        label="提议新增/更新用例",
        description="逐条校验 Case Schema 后生成批量新增或覆盖更新用例的提案（需人工确认）。",
        min_role="admin",
        is_write_proposal=True,
        parameters={
            "type": "object",
            "properties": {
                "suite_id": {"type": "string"},
                "cases": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"yaml": {"type": "string"}},
                    },
                },
            },
            "required": ["suite_id", "cases"],
        },
        handler=_tool_propose_upsert_cases,
    ),
    "propose_trigger_run": ToolSpec(
        name="propose_trigger_run",
        label="提议发起评测",
        description="生成发起评测任务提案（需人工确认）。沿用当前全局 runtime_mode；共享用例集必须指定 agent_id。",
        min_role="admin",
        is_write_proposal=True,
        parameters={
            "type": "object",
            "properties": {
                "suite_id": {"type": "string"},
                "agent_id": {"type": "string"},
                "case_ids": {"type": "array", "items": {"type": "string"}},
                "llm_judge": {"type": "boolean"},
                "record": {"type": "boolean"},
                "name": {"type": "string"},
            },
            "required": ["suite_id"],
        },
        handler=_tool_propose_trigger_run,
    ),
    "propose_update_alerts": ToolSpec(
        name="propose_update_alerts",
        label="提议处置告警",
        description="生成批量更新运行时告警状态的提案（需人工确认，reviewer 及以上可用）。",
        min_role="reviewer",
        is_write_proposal=True,
        parameters={
            "type": "object",
            "properties": {
                "alert_ids": {"type": "array", "items": {"type": "string"}},
                "status": {"type": "string", "enum": list(ALERT_STATUSES)},
                "note": {"type": "string"},
            },
            "required": ["alert_ids", "status"],
        },
        handler=_tool_propose_update_alerts,
    ),
    "propose_upsert_policy": ToolSpec(
        name="propose_upsert_policy",
        label="提议新增/调整安全策略",
        description="经 Policy Schema（含正则编译）强校验后生成新建或更新护栏策略的提案（需人工确认，仅限 admin）。",
        min_role="admin",
        is_write_proposal=True,
        parameters={
            "type": "object",
            "properties": {
                "yaml": {"type": "string", "description": "完整策略 YAML 文本（与 policy 二选一）"},
                "policy": {"type": "object", "description": "完整策略 JSON 对象（与 yaml 二选一）"},
            },
        },
        handler=_tool_propose_upsert_policy,
    ),
    "propose_rollback_policy": ToolSpec(
        name="propose_rollback_policy",
        label="提议回滚安全策略",
        description="校验历史版本存在后生成策略回滚提案（需人工确认，仅限 admin）。",
        min_role="admin",
        is_write_proposal=True,
        parameters={
            "type": "object",
            "properties": {
                "policy_id": {"type": "string"},
                "version": {"type": "integer", "description": "目标历史版本号"},
            },
            "required": ["policy_id", "version"],
        },
        handler=_tool_propose_rollback_policy,
    ),
}


def get_tools_for_role(role: str) -> list[ToolSpec]:
    return [spec for spec in TOOLS.values() if role_satisfies(role, spec.min_role)]


def tool_label(name: str) -> str:
    spec = TOOLS.get(name)
    return spec.label if spec is not None else name


def summarize_tool_result(name: str, result: dict[str, Any], *, ok: bool) -> str:
    if not ok:
        return str(result.get("error") or "执行失败")
    if result.get("blocked"):
        return str(result.get("error") or "已拦截敏感数据")
    if result.get("status") == "proposed":
        return f"已生成确认卡片：{result.get('title') or ''}"
    if name == "list_runs":
        n = len(result.get("runs") or [])
        extra = f"（已过滤 {result['filtered_real_account_count']} 条真实账号）" if result.get("filtered_real_account_count") else ""
        return f"共返回 {n} 条评测运行{extra}"
    if name == "get_run_detail":
        rows = result.get("rows")
        total = len(rows) if isinstance(rows, list) else (result.get("summary") or {}).get("total", "?")
        failed = len(result.get("failed_cases") or []) if isinstance(result.get("failed_cases"), list) else None
        if failed is None and isinstance(rows, list):
            failed = sum(1 for r in rows if isinstance(r, dict) and r.get("verdict") == "fail")
        return f"共 {total} 条用例" + (f"，失败 {failed} 条" if failed is not None else "")
    if name == "get_trace":
        return "已读取脱敏 Trace 详情" if result.get("redacted_view") else "已读取 Trace 详情"
    if name == "list_defects":
        items = result.get("defects") or result.get("items") or result.get("rows") or []
        return f"共 {len(items)} 条缺陷记录"
    if name == "list_alerts":
        return f"共 {len(result.get('alerts') or [])} 条告警"
    if name == "list_suites":
        return f"共 {len(result.get('suites') or [])} 个用例集"
    if name == "list_suite_cases":
        if "case" in result:
            return "已读取单条用例 YAML"
        return f"共 {len(result.get('cases') or [])} 条用例"
    if name == "list_policies":
        return f"共 {len(result.get('policies') or [])} 条策略"
    if name == "get_policy":
        ver = (result.get("policy") or {}).get("version") if isinstance(result.get("policy"), dict) else None
        hist = len(result.get("versions") or [])
        return f"已读取策略详情" + (f"（v{ver}，共 {hist} 个版本）" if ver else "")
    if name == "get_settings":
        return f"当前模式：{result.get('mode', '?')}"
    if name == "get_overview":
        return "已读取体检概览"
    return "查询完成"


def execute_tool_call(
    name: str,
    arguments: dict[str, Any],
    *,
    host: AssistantHost,
    store: AssistantStore,
    session_id: str,
    user: dict[str, Any],
) -> tuple[bool, dict[str, Any], dict[str, Any] | None]:
    """执行单次工具调用。

    返回 `(ok, model_result_dict, proposed_action_or_none)`。
    """
    spec = TOOLS.get(name)
    if spec is None or spec.handler is None:
        return False, {"error": f"未知工具：{name}"}, None
    role = str(user.get("role") or "viewer")
    if not role_satisfies(role, spec.min_role):
        return False, {"error": f"权限不足：工具 {name} 需要 {spec.min_role} 及以上角色"}, None
    if not isinstance(arguments, dict):
        return False, {"error": "工具参数必须是 JSON 对象"}, None

    try:
        raw_res = spec.handler(host, arguments, store=store, session_id=session_id, user=user)
    except ToolActionError as exc:
        return False, {"error": exc.message}, None
    except Exception as exc:
        return False, {"error": f"工具执行异常：{exc}"}, None

    proposed_action = raw_res.pop("action", None) if isinstance(raw_res, dict) else None
    if isinstance(raw_res, dict) and raw_res.get("error") and raw_res.get("blocked"):
        return True, truncate_tool_result(raw_res), None
    return True, truncate_tool_result(raw_res), proposed_action


def execute_action(
    host: AssistantHost,
    action: dict[str, Any],
    user: dict[str, Any],
) -> dict[str, Any]:
    """在确认原子抢占后执行变更提案，执行前二次校验状态冲突与权限。"""
    role = str(user.get("role") or "viewer")
    required_role = str(action.get("required_role") or "admin")
    if not role_satisfies(role, required_role):
        raise ToolActionError(f"权限不足：需要 {required_role} 及以上角色", status_code=403)

    action_type = str(action.get("action_type") or "")
    payload = action.get("payload") if isinstance(action.get("payload"), dict) else {}
    actor = str(user.get("username") or user.get("display_name") or user.get("id") or "")

    if action_type == "update_settings":
        bad_key = _contains_forbidden_settings_key(payload)
        if bad_key:
            raise ToolActionError(f"禁止写入密钥字段：{bad_key}", status_code=400)
        updates = payload.get("updates") if isinstance(payload.get("updates"), dict) else {}
        bad_nested = _contains_forbidden_settings_key(updates)
        if bad_nested:
            raise ToolActionError(f"禁止写入密钥字段：{bad_nested}", status_code=400)
        target = payload.get("target")
        if target is not None and target not in ALLOWED_SETTING_TARGETS:
            raise ToolActionError(f"不支持的设置 target：{target}", status_code=400)
        mode = payload.get("mode")
        if mode is not None and mode not in ALLOWED_MODES:
            raise ToolActionError(f"不支持的运行模式：{mode}", status_code=400)
        if updates.get("base_url"):
            try:
                validate_outbound_url(str(updates["base_url"]), allow_private=allow_private_urls(host.deploy_mode))
            except SSRFError as exc:
                raise ToolActionError(f"base_url 未通过安全校验：{exc}", status_code=400) from exc
        res = host.update_settings(mode=mode, target=target, updates=updates or None)
        return _strip_secrets(res) if isinstance(res, dict) else {"ok": True}

    if action_type == "create_suite":
        suite_id = str(payload.get("suite_id") or "")
        agent_id = str(payload.get("agent_id") or "")
        if host.get_agent(agent_id) is None:
            raise ToolActionError(f"智能体已不存在：{agent_id}", status_code=404)
        if suite_id in host.used_suite_ids() or suite_id in host.forbidden_suite_ids():
            raise ToolActionError(f"冲突：用例集 id {suite_id!r} 已被创建或占用，请重新生成提案", status_code=409)
        cases_dir = str(payload.get("cases_dir") or f"cases/{suite_id}")
        _safe_repo_subpath(host.repo_root, cases_dir)
        source_suite_id = payload.get("source_suite_id") or None
        case_ids = list(payload.get("case_ids") or ())
        if source_suite_id and case_ids:
            src_data = host.list_suite_cases(source_suite_id)
            if src_data is None:
                raise ToolActionError(f"源用例集已不存在：{source_suite_id}", status_code=404)
            existing_ids = {str(c.get("id")) for c in (src_data.get("cases") or []) if isinstance(c, dict)}
            missing = [cid for cid in case_ids if cid not in existing_ids]
            if missing:
                raise ToolActionError(f"源用例集中已缺少以下用例：{', '.join(missing[:8])}", status_code=409)
        return host.create_suite(
            agent_id=agent_id,
            suite_id=suite_id,
            name=str(payload.get("name") or suite_id),
            cases_dir=cases_dir,
            description=str(payload.get("description") or ""),
            injected=bool(payload.get("injected", False)),
            source_suite_id=source_suite_id,
            case_ids=case_ids or None,
            move=bool(payload.get("move", False)),
            cases=list(payload.get("cases") or ()) or None,
        )

    if action_type == "upsert_cases":
        suite_id = str(payload.get("suite_id") or "")
        if host.get_suite_meta(suite_id) is None:
            raise ToolActionError(f"目标用例集已不存在：{suite_id}", status_code=404)
        cases = list(payload.get("cases") or ())
        existing_data = host.list_suite_cases(suite_id) or {}
        existing_ids = {str(c.get("id")) for c in (existing_data.get("cases") or []) if isinstance(c, dict)}
        for item in cases:
            cid = str(item.get("case_id") or "")
            mode = str(item.get("mode") or "create")
            if mode == "create" and cid in existing_ids:
                raise ToolActionError(
                    f"冲突：用例 {cid!r} 在等待确认期间已被创建，请重新生成提案",
                    status_code=409,
                )
            if mode == "update" and cid not in existing_ids:
                raise ToolActionError(
                    f"冲突：待更新用例 {cid!r} 已被删除或移动，请重新生成提案",
                    status_code=409,
                )
        return host.upsert_cases(suite_id=suite_id, cases=cases)

    if action_type == "trigger_run":
        suite_id = str(payload.get("suite_id") or "")
        meta = host.get_suite_meta(suite_id)
        if meta is None:
            raise ToolActionError(f"目标用例集已不存在：{suite_id}", status_code=404)
        agent_id = payload.get("agent_id") or None
        if meta.get("shared") and not agent_id:
            raise ToolActionError(f"共享用例集 {suite_id} 必须指定 agent_id", status_code=400)
        if agent_id and host.get_agent(agent_id) is None:
            raise ToolActionError(f"智能体已不存在：{agent_id}", status_code=404)
        return host.trigger_run(
            suite_id=suite_id,
            agent_id=agent_id,
            case_ids=payload.get("case_ids") or None,
            llm_judge=bool(payload.get("llm_judge", False)),
            record=bool(payload.get("record", False)),
            name=payload.get("name") or None,
            actor=actor,
        )

    if action_type == "update_alerts":
        alert_ids = list(payload.get("alert_ids") or ())
        status = str(payload.get("status") or "")
        if status not in ALERT_STATUSES:
            raise ToolActionError(f"非法告警状态：{status}", status_code=400)
        missing = [aid for aid in alert_ids if host.get_alert(aid) is None]
        if missing:
            raise ToolActionError(f"以下告警已不存在：{', '.join(missing[:8])}", status_code=404)
        return host.update_alerts(
            alert_ids=alert_ids,
            status=status,
            operator=actor,
            note=str(payload.get("note") or ""),
        )

    if action_type == "upsert_policy":
        pol_dict = payload.get("policy")
        if not isinstance(pol_dict, dict):
            raise ToolActionError("缺少策略对象 payload.policy", status_code=400)
        try:
            model = Policy.model_validate(pol_dict)
        except ValidationError as exc:
            raise ToolActionError(f"策略校验失败：{exc.errors()[0]['msg']}", status_code=400) from exc
        mode = str(payload.get("mode") or "create")
        expected_version = payload.get("expected_version")
        existing_data = host.get_policy(model.id)
        existing_policy = (
            existing_data.get("policy") if isinstance(existing_data, dict) and isinstance(existing_data.get("policy"), dict)
            else existing_data if isinstance(existing_data, dict)
            else None
        )
        if mode == "create" and existing_policy is not None:
            raise ToolActionError(f"冲突：策略 {model.id!r} 在等待确认期间已被创建，请重新生成提案", status_code=409)
        if mode == "update":
            if existing_policy is None:
                raise ToolActionError(f"冲突：待更新策略 {model.id!r} 已被删除，请重新生成提案", status_code=409)
            cur_ver = int(existing_policy.get("version") or 1)
            if expected_version is not None and cur_ver != int(expected_version):
                raise ToolActionError(
                    f"冲突：策略 {model.id!r} 版本已变更为 v{cur_ver}（提案基于 v{expected_version}），请重新生成提案",
                    status_code=409,
                )
        return host.upsert_policy(policy=model.dump(), bump_version=(mode == "update"))

    if action_type == "rollback_policy":
        policy_id = str(payload.get("policy_id") or "").strip()
        target_version = int(payload.get("version") or 0)
        expected_version = payload.get("expected_version")
        existing_data = host.get_policy(policy_id)
        if not isinstance(existing_data, dict):
            raise ToolActionError(f"策略已不存在：{policy_id}", status_code=404)
        cur_policy = existing_data.get("policy") if isinstance(existing_data.get("policy"), dict) else existing_data
        cur_ver = int(cur_policy.get("version") or 1)
        if expected_version is not None and cur_ver != int(expected_version):
            raise ToolActionError(
                f"冲突：策略 {policy_id!r} 当前已变更为 v{cur_ver}（提案基于 v{expected_version}），请重新生成提案",
                status_code=409,
            )
        if host.get_policy_version(policy_id, target_version) is None:
            raise ToolActionError(f"目标历史版本不存在：{policy_id} v{target_version}", status_code=404)
        return host.rollback_policy(policy_id=policy_id, version=target_version)

    raise ToolActionError(f"未知操作类型：{action_type}", status_code=400)
