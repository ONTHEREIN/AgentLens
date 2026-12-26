"""告警存储、状态流转与隔离原文受控查看审计（纯标准库，零新增依赖）。

- 追加写入 `reviews/alerts.jsonl`（与现有 `reviews/labels.jsonl` 风格一致）；
- 字段严格对齐设计文档 §5.4，不依赖 `agentlens/policy/schema.py` 内部类，使用纯 dict 接口；
- 支持 `create_alert`、`list_alerts`、`get_alert`、`update_status` 与 `read_raw_audited`（记录原文查看审计日志）。
"""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .redaction import RawPayloadStore, redact_text

ALERT_STATUSES = ("open", "confirmed_violation", "false_positive", "resolved")
ALERT_SOURCES = ("proxy", "check", "hook", "probe")
ALERT_SEVERITIES = ("low", "medium", "high", "critical")
POLICY_MODES = ("shadow", "enforce")


def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class AlertStore:
    """线程安全的 JSONL 告警中心存储。"""

    def __init__(
        self,
        alerts_jsonl_path: Path | str,
        raw_store: RawPayloadStore | None = None,
        *,
        audit_log_path: Path | str | None = None,
    ) -> None:
        self.alerts_path = Path(alerts_jsonl_path)
        self.raw_store = raw_store
        self.audit_log_path = (
            Path(audit_log_path)
            if audit_log_path is not None
            else self.alerts_path.parent / "alert_raw_audit.jsonl"
        )
        self._lock = threading.RLock()

    def _append_jsonl_locked(self, path: Path, record: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line)

    def _load_all_locked(self) -> dict[str, dict[str, Any]]:
        if not self.alerts_path.is_file():
            return {}
        alerts: dict[str, dict[str, Any]] = {}
        with self.alerts_path.open("r", encoding="utf-8") as fp:
            for raw_line in fp:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                event_type = entry.get("_event")
                aid = str(entry.get("alert_id") or "").strip()
                if not aid:
                    continue
                if event_type == "status_update":
                    existing = alerts.get(aid)
                    if existing is not None:
                        existing["status"] = entry.get("status", existing["status"])
                        existing["updated_at"] = entry.get("updated_at", existing.get("updated_at"))
                        existing["updated_by"] = entry.get("operator", existing.get("updated_by", ""))
                        existing["note"] = entry.get("note", existing.get("note", ""))
                else:
                    entry.setdefault("token_id", "")
                    entry.setdefault("device_id", "")
                    alerts[aid] = entry
        return alerts

    def create_alert(
        self,
        *,
        agent_id: str,
        source: str,
        policy_id: str,
        severity: str,
        action_taken: str,
        redacted_summary: str = "",
        session_id: str = "",
        actor_id: str = "",
        token_id: str = "",
        device_id: str = "",
        trace_id: str = "",
        span_id: str = "",
        policy_version: int = 1,
        policy_mode: str = "enforce",
        raw_ref: str = "",
        raw_payload: dict[str, Any] | None = None,
        extra_keywords: Sequence[str] | None = None,
        matched_rules: Sequence[str] | None = None,
        auto_redact: bool = True,
        status: str = "open",
        alert_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """创建并追加一条告警记录；若提供 `raw_payload` 且配置了 `raw_store`，自动隔离保存原文。

        `matched_rules` 记录命中的规则名（如 `deterministic:input_keywords`、`intent:tfidf_ngram`），供驾驶舱按层级计数。
        """
        if status not in ALERT_STATUSES:
            raise ValueError(f"非法告警状态：{status!r}，可选：{ALERT_STATUSES}")
        if severity not in ALERT_SEVERITIES:
            raise ValueError(f"非法严重度：{severity!r}，可选：{ALERT_SEVERITIES}")
        if policy_mode not in POLICY_MODES:
            raise ValueError(f"非法策略模式：{policy_mode!r}，可选：{POLICY_MODES}")

        aid = str(alert_id or f"alrt_{secrets.token_hex(8)}").strip()
        ts = str(created_at or _iso_utc_now())

        summary_text = str(redacted_summary or "")
        if auto_redact and summary_text:
            summary_text = redact_text(summary_text, extra_keywords=extra_keywords)

        resolved_raw_ref = str(raw_ref or "")
        if raw_payload is not None and self.raw_store is not None:
            resolved_raw_ref = self.raw_store.save_raw(aid, raw_payload)

        record: dict[str, Any] = {
            "alert_id": aid,
            "created_at": ts,
            "agent_id": str(agent_id or ""),
            "source": str(source or ""),
            "session_id": str(session_id or ""),
            "actor_id": str(actor_id or ""),
            "token_id": str(token_id or ""),
            "device_id": str(device_id or ""),
            "trace_id": str(trace_id or ""),
            "span_id": str(span_id or ""),
            "policy_id": str(policy_id or ""),
            "policy_version": int(policy_version),
            "policy_mode": str(policy_mode),
            "severity": str(severity),
            "action_taken": str(action_taken or ""),
            "matched_rules": [str(r) for r in (matched_rules or [])],
            "redacted_summary": summary_text,
            "raw_ref": resolved_raw_ref,
            "status": status,
        }

        with self._lock:
            self._append_jsonl_locked(self.alerts_path, record)
        return dict(record)

    def get_alert(self, alert_id: str) -> dict[str, Any] | None:
        aid = str(alert_id or "").strip()
        if not aid:
            return None
        with self._lock:
            alerts = self._load_all_locked()
        item = alerts.get(aid)
        return dict(item) if item is not None else None

    def list_alerts(
        self,
        *,
        severity: str | None = None,
        policy_id: str | None = None,
        status: str | None = None,
        agent_id: str | None = None,
        source: str | None = None,
        action: str | None = None,
        token_id: str | None = None,
        device_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """按多维条件筛选告警，默认按创建时间倒序返回。"""
        with self._lock:
            alerts = list(self._load_all_locked().values())

        results: list[dict[str, Any]] = []
        for item in alerts:
            if severity and item.get("severity") != severity:
                continue
            if policy_id and item.get("policy_id") != policy_id:
                continue
            if status and item.get("status") != status:
                continue
            if agent_id and item.get("agent_id") != agent_id:
                continue
            if source and item.get("source") != source:
                continue
            if action and item.get("action_taken") != action:
                continue
            if token_id and item.get("token_id") != token_id:
                continue
            if device_id and item.get("device_id") != device_id:
                continue
            results.append(dict(item))

        results.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        if limit is not None and limit >= 0:
            return results[: int(limit)]
        return results

    def update_status(
        self,
        alert_id: str,
        status: str,
        operator: str,
        note: str = "",
    ) -> dict[str, Any]:
        """更新告警状态（open / confirmed_violation / false_positive / resolved），以追加事件持久化。"""
        if status not in ALERT_STATUSES:
            raise ValueError(f"非法告警状态：{status!r}，可选：{ALERT_STATUSES}")
        aid = str(alert_id or "").strip()
        op = str(operator or "").strip() or "admin"
        ts = _iso_utc_now()

        with self._lock:
            alerts = self._load_all_locked()
            existing = alerts.get(aid)
            if existing is None:
                raise KeyError(f"告警不存在：{aid}")
            event = {
                "_event": "status_update",
                "alert_id": aid,
                "status": status,
                "operator": op,
                "note": str(note or ""),
                "updated_at": ts,
            }
            self._append_jsonl_locked(self.alerts_path, event)
            updated = dict(existing)
            updated["status"] = status
            updated["updated_at"] = ts
            updated["updated_by"] = op
            updated["note"] = str(note or "")
            return updated

    def read_raw_audited(
        self,
        alert_id: str,
        operator: str,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        """读取告警隔离原文并强制写入原文查看审计日志。"""
        aid = str(alert_id or "").strip()
        op = str(operator or "").strip()
        if not op:
            raise ValueError("查看原文必须提供操作人 operator")
        if self.raw_store is None:
            raise RuntimeError("未配置 RawPayloadStore，无法读取隔离原文")

        alert = self.get_alert(aid)
        if alert is None:
            raise KeyError(f"告警不存在：{aid}")
        raw_ref = str(alert.get("raw_ref") or "").strip()
        if not raw_ref:
            raise FileNotFoundError(f"告警 {aid} 未关联隔离原文")

        payload = self.raw_store.load_raw(raw_ref)

        audit_entry = {
            "event": "read_raw_alert",
            "alert_id": aid,
            "raw_ref": raw_ref,
            "operator": op,
            "reason": str(reason or ""),
            "accessed_at": _iso_utc_now(),
        }
        with self._lock:
            self._append_jsonl_locked(self.audit_log_path, audit_entry)

        return payload

    def list_raw_access_logs(
        self,
        *,
        alert_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """读取原文查看审计日志（倒序）。"""
        if not self.audit_log_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        with self._lock:
            with self.audit_log_path.open("r", encoding="utf-8") as fp:
                for raw_line in fp:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    if alert_id and item.get("alert_id") != alert_id:
                        continue
                    entries.append(item)
        entries.reverse()
        return entries[: max(1, int(limit))]
