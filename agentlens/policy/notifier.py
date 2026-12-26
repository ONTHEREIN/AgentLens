"""通用三通道通知器（Webhook / 浏览器通知 / 系统原生通知）与配置存储（纯标准库，零新增依赖）。

- `WebhookStore(config_path)`：管理三类通知目标（`webhook` / `browser` / `system`），完全兼容既有 `webhooks.json`；
- `SystemNotifier`：纯标准库、严格 `shell=False` 的跨平台系统原生通知（macOS `osascript` / Windows PowerShell / Linux `notify-send`），带 `(session_id, policy_id)` 节流与严格脱敏；
- `WebhookNotifier`：
  - 严格仅发送脱敏摘要（绝不发送 `raw_ref` 或任何敏感原文）；
  - `webhook` 附带 `X-AgentLens-Signature: sha256=<hmac>` HMAC-SHA256 签名，发送前执行 SSRF 校验，最多 3 次指数退避重试；
  - `browser` 通过 `on_browser_alert` 回调推送脱敏事件；
  - `system` 通过 `SystemNotifier` 弹出原生系统通知（支持 `allow_system=False` 云端禁用）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..cloud import SSRFError, validate_outbound_url
from ..paths import safe_chmod
from .redaction import redact_text

VALID_CHANNELS: tuple[str, ...] = ("webhook", "browser", "system")
BUILTIN_LOCAL_CHANNEL_IDS: tuple[str, ...] = ("default-browser", "default-system")

SEVERITY_RANK: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

_SEVERITY_LABELS: dict[str, str] = {
    "low": "低危",
    "medium": "中危",
    "high": "高危",
    "critical": "严重",
}

_ACTION_LABELS: dict[str, str] = {
    "block_session": "拦截",
    "refuse": "拦截",
    "block": "拦截",
    "quarantine": "隔离",
    "warn": "告警",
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

_WINDOWS_NOTIFY_SCRIPT = (
    "$title = [string]$env:AGENTLENS_NOTIFY_TITLE; "
    "$subtitle = [string]$env:AGENTLENS_NOTIFY_SUBTITLE; "
    "$body = [string]$env:AGENTLENS_NOTIFY_BODY; "
    "$useSound = ($env:AGENTLENS_NOTIFY_SOUND -eq '1'); "
    "$fullBody = if ($subtitle) { $subtitle + \"`n\" + $body } else { $body }; "
    "try { "
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
    "$tEsc = [System.Security.SecurityElement]::Escape($title); "
    "$bEsc = [System.Security.SecurityElement]::Escape($fullBody); "
    "$audioXml = if ($useSound) { '' } else { '<audio silent=\"true\"/>' }; "
    "$xmlText = '<toast><visual><binding template=\"ToastGeneric\"><text>' + $tEsc + '</text><text>' + $bEsc + '</text></binding></visual>' + $audioXml + '</toast>'; "
    "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    "$doc.LoadXml($xmlText); "
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($doc); "
    "$appId = 'AgentLens'; "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast) "
    "} catch { "
    "Add-Type -AssemblyName System.Windows.Forms | Out-Null; "
    "Add-Type -AssemblyName System.Drawing | Out-Null; "
    "$ni = New-Object System.Windows.Forms.NotifyIcon; "
    "$ni.Icon = [System.Drawing.SystemIcons]::Information; "
    "$ni.Visible = $true; "
    "$ni.ShowBalloonTip(5000, $title, $fullBody, [System.Windows.Forms.ToolTipIcon]::Warning); "
    "Start-Sleep -Milliseconds 300; "
    "$ni.Dispose() "
    "}"
)


def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean_single_line(text: str, max_len: int) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 1)].rstrip() + "…"
    return cleaned


def _format_notification_text(alert_dict: dict[str, Any]) -> tuple[str, str, str]:
    """仅基于 `build_redacted_webhook_payload()` 输出构造脱敏通知标题、副标题和正文。"""
    redacted_payload = build_redacted_webhook_payload(alert_dict, event="agentlens.alert")
    alert = redacted_payload["alert"]
    severity = str(alert.get("severity") or "low").strip().lower()
    action = str(alert.get("action_taken") or "warn").strip().lower()
    policy_id = _clean_single_line(str(alert.get("policy_id") or "policy"), 48)

    if policy_id == "system-notification-test":
        title = "AgentLens · 系统通知测试"
    else:
        sev_label = _SEVERITY_LABELS.get(severity, "告警")
        act_label = _ACTION_LABELS.get(action, "告警")
        title = _clean_single_line(f"{sev_label}{act_label} · {policy_id}", 80)

    agent_id = _clean_single_line(str(alert.get("agent_id") or ""), 32)
    session_id = _clean_single_line(str(alert.get("session_id") or ""), 24)
    subtitle_parts = [p for p in (agent_id, session_id) if p]
    subtitle = " · ".join(subtitle_parts) if subtitle_parts else "AgentLens"

    body = _clean_single_line(str(alert.get("redacted_summary") or ""), 200)
    if not body:
        body = "检测到策略告警（详情请在 AgentLens 中查看）。"
    return title, subtitle, body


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


def _normalize_channel_record(raw: dict[str, Any]) -> dict[str, Any]:
    record = dict(raw)
    channel = str(record.get("channel") or "webhook").strip().lower()
    if channel not in VALID_CHANNELS:
        channel = "webhook"
    sev = str(record.get("min_severity") or "medium").strip().lower()
    if sev not in SEVERITY_RANK:
        sev = "medium"
    default_global = channel in ("browser", "system")
    raw_global = record.get("global_trigger")
    global_trigger = bool(raw_global) if raw_global is not None else default_global
    record["channel"] = channel
    record["url"] = str(record.get("url") or "")
    record["secret"] = str(record.get("secret") or "")
    record["min_severity"] = sev
    record["enabled"] = bool(record.get("enabled", True))
    record["sound"] = bool(record.get("sound", True))
    record["global_trigger"] = global_trigger
    return record


class WebhookStore:
    """线程安全的通知渠道配置存储（JSON 文件，权限 0o600，向后兼容旧版 `webhooks.json`）。"""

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
            return [_normalize_channel_record(item) for item in data["webhooks"] if isinstance(item, dict)]
        if isinstance(data, list):
            return [_normalize_channel_record(item) for item in data if isinstance(item, dict)]
        return []

    def _write_locked(self, webhooks: list[dict[str, Any]]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "webhooks": webhooks}
        self.config_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        safe_chmod(self.config_path, 0o600)

    def ensure_builtin_local_channels(self) -> list[dict[str, Any]]:
        """幂等确保预置 `default-browser` 与 `default-system` 两条本地渠道，不覆盖用户已改配置。"""
        now_iso = _iso_utc_now()
        defaults: tuple[dict[str, Any], ...] = (
            {
                "id": "default-browser",
                "name": "本机浏览器通知",
                "channel": "browser",
                "url": "",
                "secret": "",
                "min_severity": "high",
                "enabled": False,
                "sound": True,
                "global_trigger": True,
                "created_at": now_iso,
                "updated_at": now_iso,
            },
            {
                "id": "default-system",
                "name": "系统原生通知",
                "channel": "system",
                "url": "",
                "secret": "",
                "min_severity": "high",
                "enabled": False,
                "sound": True,
                "global_trigger": True,
                "created_at": now_iso,
                "updated_at": now_iso,
            },
        )
        with self._lock:
            items = self._read_locked()
            by_id = {str(item.get("id") or ""): item for item in items}
            changed = False
            result: list[dict[str, Any]] = []
            for spec in defaults:
                cid = spec["id"]
                if cid in by_id:
                    result.append(dict(by_id[cid]))
                else:
                    items.append(dict(spec))
                    by_id[cid] = dict(spec)
                    result.append(dict(spec))
                    changed = True
            if changed:
                self._write_locked(items)
            return result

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
        url: str = "",
        secret: str | None = "",
        min_severity: str = "medium",
        enabled: bool = True,
        webhook_id: str | None = None,
        channel: str = "webhook",
        sound: bool = True,
        global_trigger: bool | None = None,
    ) -> dict[str, Any]:
        """新增或更新一个通知渠道配置（`webhook` / `browser` / `system`）。"""
        cleaned_name = str(name or "").strip()
        cleaned_channel = str(channel or "webhook").strip().lower()
        if cleaned_channel not in VALID_CHANNELS:
            raise ValueError(f"非法 channel：{cleaned_channel!r}，可选：{VALID_CHANNELS}")
        if not cleaned_name:
            raise ValueError("Webhook 名称不能为空")

        cleaned_url = str(url or "").strip() if cleaned_channel == "webhook" else ""
        if cleaned_channel == "webhook" and not cleaned_url:
            raise ValueError("Webhook URL 不能为空")

        sev = str(min_severity or "medium").strip().lower()
        if sev not in SEVERITY_RANK:
            raise ValueError(f"非法 min_severity：{sev!r}，可选：{tuple(SEVERITY_RANK)}")

        wid = str(webhook_id or f"wh_{secrets.token_hex(6)}").strip()
        now_iso = _iso_utc_now()

        with self._lock:
            items = self._read_locked()
            existing_idx = next((i for i, x in enumerate(items) if x.get("id") == wid), None)
            existing = items[existing_idx] if existing_idx is not None else None
            created_at = existing.get("created_at", now_iso) if existing is not None else now_iso

            if cleaned_channel == "webhook":
                if secret is None or str(secret) == "":
                    resolved_secret = str(existing.get("secret") or "") if existing is not None else ""
                else:
                    resolved_secret = str(secret)
            else:
                resolved_secret = ""

            if global_trigger is None:
                if existing is not None and existing.get("channel") == cleaned_channel:
                    resolved_global = bool(existing.get("global_trigger", cleaned_channel in ("browser", "system")))
                else:
                    resolved_global = cleaned_channel in ("browser", "system")
            else:
                resolved_global = bool(global_trigger)

            record = {
                "id": wid,
                "name": cleaned_name,
                "channel": cleaned_channel,
                "url": cleaned_url,
                "secret": resolved_secret,
                "min_severity": sev,
                "enabled": bool(enabled),
                "sound": bool(sound),
                "global_trigger": resolved_global,
                "created_at": created_at,
                "updated_at": now_iso,
            }
            if existing_idx is not None:
                items[existing_idx] = record
            else:
                items.append(record)
            self._write_locked(items)
        return dict(record)

    upsert_channel = upsert_webhook

    def delete_webhook(self, webhook_id: str) -> bool:
        wid = str(webhook_id or "").strip()
        with self._lock:
            items = self._read_locked()
            remaining = [item for item in items if item.get("id") != wid]
            if len(remaining) == len(items):
                return False
            self._write_locked(remaining)
        return True


class SystemNotifier:
    """零依赖、严格 `shell=False` 的跨平台系统原生通知发送器。"""

    def __init__(
        self,
        *,
        enabled: bool = True,
        throttle_s: float = 30.0,
        runner: Callable[..., Any] | None = None,
        platform_name: str | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.throttle_s = max(0.0, float(throttle_s))
        self._runner = runner
        self.platform_name = str(platform_name if platform_name is not None else sys.platform).strip().lower()
        self._lock = threading.Lock()
        self._last_sent: dict[tuple[str, str], float] = {}

    def _build_command(
        self,
        title: str,
        subtitle: str,
        body: str,
        *,
        sound: bool,
    ) -> tuple[list[str], dict[str, str] | None, str | None]:
        plat = self.platform_name
        if plat == "darwin":
            lines = [
                "on run argv",
                "set notifTitle to item 1 of argv",
                "set notifBody to item 2 of argv",
                "set notifSubtitle to item 3 of argv",
                (
                    'display notification notifBody with title notifTitle subtitle notifSubtitle sound name "default"'
                    if sound
                    else "display notification notifBody with title notifTitle subtitle notifSubtitle"
                ),
                "end run",
            ]
            cmd = ["osascript"]
            for line in lines:
                cmd.extend(["-e", line])
            cmd.extend(["--", title, body, subtitle])
            return cmd, None, None

        if plat == "win32":
            env = os.environ.copy()
            env["AGENTLENS_NOTIFY_TITLE"] = title
            env["AGENTLENS_NOTIFY_SUBTITLE"] = subtitle
            env["AGENTLENS_NOTIFY_BODY"] = body
            env["AGENTLENS_NOTIFY_SOUND"] = "1" if sound else "0"
            cmd = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                _WINDOWS_NOTIFY_SCRIPT,
            ]
            return cmd, env, None

        if plat.startswith("linux"):
            notify_send_bin = shutil.which("notify-send")
            if not notify_send_bin:
                return [], None, "notify_send_missing"
            full_body = f"{subtitle}\n{body}" if subtitle else body
            cmd = [notify_send_bin, "--app-name=AgentLens", "--", title, full_body]
            return cmd, None, None

        return [], None, f"unsupported_platform:{plat}"

    def _check_and_mark_throttle(self, key: tuple[str, str], *, bypass_throttle: bool) -> bool:
        """返回 True 表示被节流跳过；False 表示允许发送并已记录窗口。"""
        if bypass_throttle or self.throttle_s <= 0:
            return False
        now = time.monotonic()
        with self._lock:
            last = self._last_sent.get(key)
            if last is not None and (now - last) < self.throttle_s:
                return True
            if len(self._last_sent) > 1024:
                cutoff = now - self.throttle_s
                self._last_sent = {k: ts for k, ts in self._last_sent.items() if ts >= cutoff}
            self._last_sent[key] = now
            return False

    def send_alert(
        self,
        alert_dict: dict[str, Any],
        *,
        sound: bool = True,
        bypass_throttle: bool = False,
    ) -> dict[str, Any]:
        """发送脱敏后的系统原生通知。永不抛出未捕获异常。"""
        if not self.enabled:
            return {"ok": False, "skipped": True, "reason": "disabled", "channel": "system"}

        title, subtitle, body = _format_notification_text(alert_dict)
        cmd, env, skip_reason = self._build_command(title, subtitle, body, sound=bool(sound))
        if skip_reason is not None:
            return {
                "ok": False,
                "skipped": True,
                "reason": skip_reason,
                "channel": "system",
                "platform": self.platform_name,
            }

        key = (
            str(alert_dict.get("session_id") or ""),
            str(alert_dict.get("policy_id") or ""),
        )
        if self._check_and_mark_throttle(key, bypass_throttle=bypass_throttle):
            return {
                "ok": False,
                "skipped": True,
                "reason": "throttled",
                "channel": "system",
                "platform": self.platform_name,
                "key": f"{key[0]}:{key[1]}",
            }

        run_kwargs: dict[str, Any] = {
            "shell": False,
            "check": False,
            "capture_output": True,
            "text": True,
            "timeout": 5.0,
        }
        if env is not None:
            run_kwargs["env"] = env
        if self._runner is None and self.platform_name == "win32":
            create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if create_no_window:
                run_kwargs["creationflags"] = create_no_window

        runner = self._runner or subprocess.run
        try:
            proc = runner(cmd, **run_kwargs)
            returncode = int(getattr(proc, "returncode", 0) or 0)
            stderr = str(getattr(proc, "stderr", "") or "").strip()
            return {
                "ok": returncode == 0,
                "skipped": False,
                "channel": "system",
                "platform": self.platform_name,
                "returncode": returncode,
                "error": "" if returncode == 0 else stderr[:200],
                "title": title,
                "body": body,
            }
        except Exception as exc:
            return {
                "ok": False,
                "skipped": False,
                "channel": "system",
                "platform": self.platform_name,
                "returncode": -1,
                "error": str(exc)[:200],
                "title": title,
                "body": body,
            }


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
    """统一三通道脱敏告警投递器（Webhook / 浏览器通知 / 系统原生通知）。"""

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
        on_browser_alert: Callable[[dict[str, Any]], None] | None = None,
        system_notifier: SystemNotifier | None = None,
        allow_system: bool = True,
    ) -> None:
        self.store = store
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.base_backoff = max(0.0, float(base_backoff))
        self.allow_private = allow_private
        self._sender = sender or _default_http_sender
        self._sleep = sleep_fn
        self._executor = ThreadPoolExecutor(max_workers=max(1, int(max_workers)), thread_name_prefix="al-webhook")
        self.on_browser_alert = on_browser_alert
        self.system_notifier = system_notifier
        self.allow_system = bool(allow_system)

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
                "channel": "webhook",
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
                        "channel": "webhook",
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
            "channel": "webhook",
            "url": url,
            "ok": False,
            "status_code": last_status,
            "attempts": attempt,
            "error": last_error,
        }

    def _deliver_browser(
        self,
        target: dict[str, Any],
        payload: dict[str, Any],
        *,
        is_test: bool = False,
    ) -> dict[str, Any]:
        wid = str(target.get("id") or "")
        if self.on_browser_alert is None:
            return {
                "webhook_id": wid,
                "channel": "browser",
                "ok": False,
                "skipped": True,
                "status_code": 0,
                "attempts": 0,
                "error": "browser_notifier_unconfigured",
            }
        alert = payload["alert"]
        session_id = str(alert.get("session_id") or "").strip()
        route = f"#/chats/{quote(session_id, safe='')}" if session_id and not is_test else "#/alerts"
        event_data = {
            "type": "alert_triggered",
            "test": bool(is_test),
            "channel_id": wid,
            "event": str(payload.get("event") or "agentlens.alert"),
            "sent_at": payload.get("sent_at"),
            "sound": bool(target.get("sound", True)),
            "route": route,
            "alert": alert,
        }
        try:
            self.on_browser_alert(event_data)
            return {
                "webhook_id": wid,
                "channel": "browser",
                "ok": True,
                "skipped": False,
                "status_code": 200,
                "attempts": 1,
                "error": "",
            }
        except Exception as exc:
            return {
                "webhook_id": wid,
                "channel": "browser",
                "ok": False,
                "skipped": False,
                "status_code": 0,
                "attempts": 1,
                "error": str(exc)[:200],
            }

    def _deliver_system(
        self,
        target: dict[str, Any],
        payload: dict[str, Any],
        *,
        bypass_throttle: bool = False,
    ) -> dict[str, Any]:
        wid = str(target.get("id") or "")
        if not self.allow_system:
            return {
                "webhook_id": wid,
                "channel": "system",
                "ok": False,
                "skipped": True,
                "status_code": 0,
                "attempts": 0,
                "error": "system_notifications_disabled",
            }
        if self.system_notifier is None:
            return {
                "webhook_id": wid,
                "channel": "system",
                "ok": False,
                "skipped": True,
                "status_code": 0,
                "attempts": 0,
                "error": "system_notifier_unconfigured",
            }
        res = self.system_notifier.send_alert(
            payload["alert"],
            sound=bool(target.get("sound", True)),
            bypass_throttle=bypass_throttle,
        )
        ok = bool(res.get("ok"))
        skipped = bool(res.get("skipped", False))
        return {
            "webhook_id": wid,
            "channel": "system",
            "ok": ok,
            "skipped": skipped,
            "status_code": 0,
            "attempts": 0 if skipped else 1,
            "error": "" if ok else str(res.get("error") or res.get("reason") or ""),
            "result": res,
        }

    def _dispatch_target(
        self,
        target: dict[str, Any],
        payload: dict[str, Any],
        *,
        is_test: bool = False,
    ) -> dict[str, Any]:
        channel = str(target.get("channel") or "webhook").strip().lower()
        if channel == "browser":
            return self._deliver_browser(target, payload, is_test=is_test)
        if channel == "system":
            return self._deliver_system(target, payload, bypass_throttle=is_test)
        return self._deliver_one(target, payload)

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
            channel = str(target.get("channel") or "webhook").strip().lower()
            if channel == "system" and not self.allow_system:
                continue
            min_sev = str(target.get("min_severity") or "low").lower()
            if alert_rank < SEVERITY_RANK.get(min_sev, 1):
                continue
            if channel == "webhook":
                if id_filter is not None and target.get("id") not in id_filter:
                    continue
            elif channel in ("browser", "system"):
                is_global = bool(target.get("global_trigger", True))
                in_filter = id_filter is not None and target.get("id") in id_filter
                if not (is_global or in_filter):
                    continue
            else:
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
        """向匹配的 Webhook / 浏览器 / 系统通知渠道发送脱敏告警摘要。`sync=False` 时异步执行并返回 `Future`。"""
        targets = self._select_targets(alert_dict, webhook_ids)
        payload = build_redacted_webhook_payload(alert_dict, event="agentlens.alert")

        def _run() -> list[dict[str, Any]]:
            return [self._dispatch_target(target, payload, is_test=False) for target in targets]

        if sync:
            return _run()
        return self._executor.submit(_run)

    def test_webhook(self, webhook_id: str) -> dict[str, Any]:
        """向指定通知渠道同步发送一条脱敏测试消息并返回投递结果。"""
        target = self.store.get_webhook(webhook_id)
        if target is None:
            raise KeyError(f"Webhook 不存在：{webhook_id}")
        channel = str(target.get("channel") or "webhook").strip().lower()
        if channel == "browser":
            alert_id = f"alrt_browser_test_{secrets.token_hex(3)}"
            policy_id = "browser-notification-test"
            summary = "AgentLens 浏览器通知测试消息（已脱敏）。"
            event_name = "agentlens.browser.test"
        elif channel == "system":
            alert_id = f"alrt_system_test_{secrets.token_hex(3)}"
            policy_id = "system-notification-test"
            summary = "AgentLens 系统原生通知测试消息（已脱敏）。"
            event_name = "agentlens.system.test"
        else:
            alert_id = "alrt_webhook_test"
            policy_id = "webhook-connectivity-test"
            summary = "AgentLens Webhook 连通性测试消息（已脱敏）。"
            event_name = "agentlens.webhook.test"

        sample_alert = {
            "alert_id": alert_id,
            "created_at": _iso_utc_now(),
            "agent_id": "test-agent",
            "source": "check",
            "session_id": "sess_test",
            "actor_id": "admin",
            "trace_id": "",
            "span_id": "",
            "policy_id": policy_id,
            "policy_version": 1,
            "policy_mode": "shadow",
            "severity": target.get("min_severity", "medium"),
            "action_taken": "warn",
            "redacted_summary": summary,
            "status": "open",
        }
        payload = build_redacted_webhook_payload(sample_alert, event=event_name)
        return self._dispatch_target(target, payload, is_test=True)
