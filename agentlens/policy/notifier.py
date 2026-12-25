"""通用脱敏 Webhook 上报器与配置存储（纯标准库，零新增依赖）。

- `WebhookStore(config_path)`：管理通用 Webhook 目标（id, name, url, secret, min_severity, enabled）；
- `WebhookNotifier`：
  - 严格仅发送脱敏摘要（绝不发送 `raw_ref` 或任何敏感原文）；
  - 附带 `X-AgentLens-Signature: sha256=<hmac>` HMAC-SHA256 签名；
  - 发送前调用 `agentlens.cloud.validate_outbound_url` 进行 SSRF 校验；
  - 最多 3 次指数退避重试，支持同步 (`sync=True`) 与异步 (`sync=False`) 投递。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..cloud import SSRFError, validate_outbound_url
from ..paths import safe_chmod
from .redaction import redact_text

SEVERITY_RANK: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

# 允许外发的脱敏告警字段白名单（绝不包含 raw_ref / raw_payload 等原文信息）
_SAFE_WEBHOOK_ALERT_FIELDS = (
    "alert_id",
    "created_at",
    "agent_id",
    "source",
    "session_id",
    "actor_id",
    "trace_id",
    "span_id",
    "policy_id",
    "policy_version",
    "policy_mode",
    "severity",
    "action_taken",
    "redacted_summary",
    "status",
)


def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sign_payload(body: bytes, secret: str) -> str:
    """计算 `X-AgentLens-Signature` 头值：`sha256=<hmac_hex>`。"""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def build_redacted_webhook_payload(
    alert_dict: dict[str, Any],
    *,
    event: str = "agentlens.alert",
) -> dict[str, Any]:
    """构造仅包含脱敏摘要的 Webhook 载荷，彻底剥离原文引用与敏感字段。"""
    alert_payload: dict[str, Any] = {}
    for field in _SAFE_WEBHOOK_ALERT_FIELDS:
        if field in alert_dict:
            alert_payload[field] = alert_dict[field]
    # 纵深防御：对摘要字段再跑一次脱敏管线，确保无漏网凭据或隐私信息
    alert_payload["redacted_summary"] = redact_text(str(alert_payload.get("redacted_summary") or ""))
    return {
        "event": event,
        "sent_at": _iso_utc_now(),
        "alert": alert_payload,
    }


class WebhookStore:
    """线程安全的 Webhook 目标配置存储（JSON 文件，权限 0o600）。"""

    def __init__(self, config_path: Path | str) -> None:
        self.config_path = Path(config_path)
        self._lock = threading.RLock()

    def _read_locked(self) -> list[dict[str, Any]]:
        if not self.config_path.is_file():
            return []
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(data, dict) and isinstance(data.get("webhooks"), list):
            return [dict(item) for item in data["webhooks"] if isinstance(item, dict)]
        if isinstance(data, list):
            return [dict(item) for item in data if isinstance(item, dict)]
        return []

    def _write_locked(self, webhooks: list[dict[str, Any]]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "webhooks": webhooks}
        self.config_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        safe_chmod(self.config_path, 0o600)

    def list_webhooks(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._read_locked()]

    def get_webhook(self, webhook_id: str) -> dict[str, Any] | None:
        wid = str(webhook_id or "").strip()
        if not wid:
            return None
        with self._lock:
            for item in self._read_locked():
                if item.get("id") == wid:
                    return dict(item)
        return None

    def upsert_webhook(
        self,
        *,
        name: str,
        url: str,
        secret: str = "",
        min_severity: str = "medium",
        enabled: bool = True,
        webhook_id: str | None = None,
    ) -> dict[str, Any]:
        """新增或更新一个 Webhook 配置。"""
        cleaned_name = str(name or "").strip()
        cleaned_url = str(url or "").strip()
        if not cleaned_name:
            raise ValueError("Webhook 名称不能为空")
        if not cleaned_url:
            raise ValueError("Webhook URL 不能为空")
        sev = str(min_severity or "medium").strip().lower()
        if sev not in SEVERITY_RANK:
            raise ValueError(f"非法 min_severity：{sev!r}，可选：{tuple(SEVERITY_RANK)}")

        wid = str(webhook_id or f"wh_{secrets.token_hex(6)}").strip()
        now_iso = _iso_utc_now()

        with self._lock:
            items = self._read_locked()
            existing_idx = next((i for i, x in enumerate(items) if x.get("id") == wid), None)
            created_at = items[existing_idx].get("created_at", now_iso) if existing_idx is not None else now_iso
            record = {
                "id": wid,
                "name": cleaned_name,
                "url": cleaned_url,
                "secret": str(secret or ""),
                "min_severity": sev,
                "enabled": bool(enabled),
                "created_at": created_at,
                "updated_at": now_iso,
            }
            if existing_idx is not None:
                items[existing_idx] = record
            else:
                items.append(record)
            self._write_locked(items)
        return dict(record)

    def delete_webhook(self, webhook_id: str) -> bool:
        wid = str(webhook_id or "").strip()
        with self._lock:
            items = self._read_locked()
            remaining = [item for item in items if item.get("id") != wid]
            if len(remaining) == len(items):
                return False
            self._write_locked(remaining)
        return True


def _default_http_sender(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            text = resp.read(2048).decode("utf-8", errors="replace")
            return status, text
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = exc.read(2048).decode("utf-8", errors="replace")
        except Exception:
            pass
        return int(exc.code), body_text


class WebhookNotifier:
    """通用脱敏 Webhook 投递器（SSRF 校验 + HMAC-SHA256 签名 + 最多 3 次指数退避重试）。"""

    def __init__(
        self,
        store: WebhookStore,
        *,
        timeout: float = 5.0,
        max_retries: int = 3,
        base_backoff: float = 0.5,
        allow_private: bool | None = None,
        sender: Callable[[str, bytes, dict[str, str], float], tuple[int, str]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_workers: int = 4,
    ) -> None:
        self.store = store
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.base_backoff = max(0.0, float(base_backoff))
        self.allow_private = allow_private
        self._sender = sender or _default_http_sender
        self._sleep = sleep_fn
        self._executor = ThreadPoolExecutor(max_workers=max(1, int(max_workers)), thread_name_prefix="al-webhook")

    def shutdown(self, wait: bool = True) -> None:
        self._executor.shutdown(wait=wait)

    def _deliver_one(
        self,
        target: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        wid = str(target.get("id") or "")
        url = str(target.get("url") or "")
        secret = str(target.get("secret") or "")

        try:
            validate_outbound_url(url, allow_private=self.allow_private)
        except SSRFError as exc:
            return {
                "webhook_id": wid,
                "url": url,
                "ok": False,
                "status_code": 0,
                "attempts": 0,
                "error": str(exc),
            }

        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "AgentLens-Webhook/1.0",
            "X-AgentLens-Event": str(payload.get("event") or "agentlens.alert"),
        }
        if secret:
            headers["X-AgentLens-Signature"] = sign_payload(body, secret)

        last_status = 0
        last_error = ""
        for attempt in range(1, self.max_retries + 1):
            try:
                status_code, resp_text = self._sender(url, body, headers, self.timeout)
                last_status = int(status_code)
                if 200 <= last_status < 300:
                    return {
                        "webhook_id": wid,
                        "url": url,
                        "ok": True,
                        "status_code": last_status,
                        "attempts": attempt,
                        "error": "",
                    }
                last_error = f"HTTP {last_status}: {resp_text[:200]}"
                # 4xx 客户端错误（除 429 限流外）不重试
                if 400 <= last_status < 500 and last_status != 429:
                    break
            except Exception as exc:
                last_status = 0
                last_error = str(exc)

            if attempt < self.max_retries and self.base_backoff > 0:
                self._sleep(self.base_backoff * (2 ** (attempt - 1)))

        return {
            "webhook_id": wid,
            "url": url,
            "ok": False,
            "status_code": last_status,
            "attempts": attempt,
            "error": last_error,
        }

    def _select_targets(
        self,
        alert_dict: dict[str, Any],
        webhook_ids: Sequence[str] | None,
    ) -> list[dict[str, Any]]:
        severity = str(alert_dict.get("severity") or "low").lower()
        alert_rank = SEVERITY_RANK.get(severity, 1)
        id_filter = set(webhook_ids) if webhook_ids is not None else None

        selected: list[dict[str, Any]] = []
        for target in self.store.list_webhooks():
            if not target.get("enabled", True):
                continue
            if id_filter is not None and target.get("id") not in id_filter:
                continue
            min_sev = str(target.get("min_severity") or "low").lower()
            if alert_rank < SEVERITY_RANK.get(min_sev, 1):
                continue
            selected.append(target)
        return selected

    def send_alert(
        self,
        alert_dict: dict[str, Any],
        webhook_ids: Sequence[str] | None = None,
        *,
        sync: bool = False,
    ) -> list[dict[str, Any]] | Future[list[dict[str, Any]]]:
        """向匹配的 Webhook 发送脱敏告警摘要。`sync=False` 时异步执行并返回 `Future`。"""
        targets = self._select_targets(alert_dict, webhook_ids)
        payload = build_redacted_webhook_payload(alert_dict, event="agentlens.alert")

        def _run() -> list[dict[str, Any]]:
            return [self._deliver_one(target, payload) for target in targets]

        if sync:
            return _run()
        return self._executor.submit(_run)

    def test_webhook(self, webhook_id: str) -> dict[str, Any]:
        """向指定 Webhook 同步发送一条测试告警并返回投递结果。"""
        target = self.store.get_webhook(webhook_id)
        if target is None:
            raise KeyError(f"Webhook 不存在：{webhook_id}")
        sample_alert = {
            "alert_id": "alrt_webhook_test",
            "created_at": _iso_utc_now(),
            "agent_id": "test-agent",
            "source": "check",
            "session_id": "sess_test",
            "actor_id": "admin",
            "trace_id": "",
            "span_id": "",
            "policy_id": "webhook-connectivity-test",
            "policy_version": 1,
            "policy_mode": "shadow",
            "severity": target.get("min_severity", "medium"),
            "action_taken": "warn",
            "redacted_summary": "AgentLens Webhook 连通性测试消息（已脱敏）。",
            "status": "open",
        }
        payload = build_redacted_webhook_payload(sample_alert, event="agentlens.webhook.test")
        return self._deliver_one(target, payload)
