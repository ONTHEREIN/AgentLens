"""独立轻量探测器 HTTP 客户端（纯标准库 urllib.request，支持离线降级）。

严禁导入 `web_demo` 或 `rich`。
"""

from __future__ import annotations

import ipaddress
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from agentlens.policy.engine import PolicyEngine
from agentlens.probe.config import (
    ProbeConfig,
    load_snapshot,
    save_snapshot,
)

_GUARD_CHECK_FIELDS = frozenset(
    {
        "agent_id",
        "session_id",
        "actor_id",
        "source",
        "stage",
        "input_text",
        "tool_name",
        "tool_args",
        "output_text",
        "meta",
    }
)


def is_direct_lan_url(url: str) -> bool:
    """回环 / RFC1918 / 链路本地 / *.local 目标应绕过系统代理直连，避免 Clash 等劫持局域网探针请求。"""
    host = (urlparse(str(url or "")).hostname or "").strip().rstrip(".").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None) is not None:
        addr = addr.ipv4_mapped
    if addr.version == 4:
        # 显式 RFC1918，避免不同 Python 版本的 is_private 把 198.18.0.0/15（fake-ip）等网段误判为局域网
        return bool(
            addr.is_loopback
            or addr.is_link_local
            or addr in ipaddress.IPv4Network("10.0.0.0/8")
            or addr in ipaddress.IPv4Network("172.16.0.0/12")
            or addr in ipaddress.IPv4Network("192.168.0.0/16")
        )
    return bool(addr.is_loopback or addr.is_link_local or addr in ipaddress.IPv6Network("fc00::/7"))


class ProbeClientError(RuntimeError):
    """探测器与审计端通信失败异常。"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ProbeClient:
    """基于 urllib.request 的轻量审计端客户端。"""

    def __init__(
        self,
        config: ProbeConfig,
        *,
        home: Path | str | None = None,
    ) -> None:
        self.config = config
        self.home = home

    def _headers(self, *, has_body: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if has_body:
            headers["Content-Type"] = "application/json"
        if self.config.token:
            headers["X-Probe-Token"] = self.config.token
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.config.server_url.rstrip('/')}{path}"
        body = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        req = urllib.request.Request(
            url,
            data=body,
            headers=self._headers(has_body=body is not None),
            method=method,
        )
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if is_direct_lan_url(url)
            else urllib.request.build_opener()
        )
        try:
            with opener.open(req, timeout=self.config.timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                if not isinstance(parsed, dict):
                    raise ProbeClientError(f"Expected JSON object from {path}")
                return parsed
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except OSError:
                pass
            raise ProbeClientError(
                f"HTTP {exc.code} from {path}: {detail or exc.reason}",
                status_code=exc.code,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            hint = ""
            if is_direct_lan_url(url):
                hint = "；请确认管理端已开启「局域网探针接入」、地址与端口正确且防火墙已放行"
            raise ProbeClientError(f"Request to {path} failed: {exc}{hint}") from exc
        except json.JSONDecodeError as exc:
            raise ProbeClientError(f"Request to {path} failed: {exc}") from exc

    def fetch_snapshot(self) -> dict[str, Any]:
        """拉取 GET /api/policies/snapshot 并原子落盘到本地 snapshot.json。"""
        data = self._request_json("GET", "/api/policies/snapshot")
        save_snapshot(data, home=self.home)
        return data

    def ping(self) -> dict[str, Any]:
        """探测审计端连通性与快照元信息（不覆盖本地快照）。"""
        try:
            data = self._request_json("GET", "/api/policies/snapshot")
            policies = data.get("policies") if isinstance(data.get("policies"), list) else []
            return {
                "reachable": True,
                "policy_count": len(policies),
                "generated_at": data.get("generated_at"),
                "schema_version": data.get("schema_version"),
            }
        except ProbeClientError as exc:
            return {
                "reachable": False,
                "error": str(exc),
                "status_code": exc.status_code,
            }

    def check_guard(self, payload: dict[str, Any]) -> dict[str, Any]:
        """调用 POST /api/guard/check；审计端不可达时按 fail_mode 降级。"""
        try:
            result = self._request_json("POST", "/api/guard/check", payload)
            result.setdefault("offline", False)
            return result
        except ProbeClientError as exc:
            # 401/403 表示凭证无效或已被隔离，不走离线放行
            if exc.status_code in (401, 403):
                raise
            return self._offline_check(payload, error=str(exc))

    def _offline_check(self, payload: dict[str, Any], *, error: str) -> dict[str, Any]:
        mode = self.config.fail_mode
        if mode == "fail-closed":
            return {
                "decision": "refuse",
                "matched_policies": [],
                "shadow_hits": [],
                "refusal_message": "审计服务不可达，根据 fail-closed 策略拒绝本次操作。",
                "alert_id": None,
                "blocked_reason": "audit_server_unreachable",
                "offline": True,
                "fail_mode": "fail-closed",
                "error": error,
            }

        if mode == "local-cache":
            snapshot = load_snapshot(home=self.home)
            if snapshot and isinstance(snapshot.get("policies"), list):
                engine = PolicyEngine.from_snapshot(snapshot)
                clean_payload = {
                    k: v for k, v in payload.items() if k in _GUARD_CHECK_FIELDS
                }
                clean_payload.setdefault("agent_id", "probe")
                clean_payload.setdefault("source", "check")
                response = engine.evaluate(clean_payload).dump()
                response["offline"] = True
                response["fail_mode"] = "local-cache"
                response["snapshot_generated_at"] = snapshot.get("generated_at")
                response["error"] = error
                return response
            return {
                "decision": "allow",
                "matched_policies": [],
                "shadow_hits": [],
                "refusal_message": None,
                "alert_id": None,
                "blocked_reason": None,
                "offline": True,
                "fail_mode": "local-cache",
                "fallback": "fail-open",
                "error": error,
            }

        # fail-open
        return {
            "decision": "allow",
            "matched_policies": [],
            "shadow_hits": [],
            "refusal_message": None,
            "alert_id": None,
            "blocked_reason": None,
            "offline": True,
            "fail_mode": "fail-open",
            "error": error,
        }

    def push_trace(self, trace_dict: dict[str, Any]) -> dict[str, Any]:
        """推送单条 Trace 到 POST /api/ingest/trace（携带 X-Probe-Token）。"""
        return self._request_json("POST", "/api/ingest/trace", trace_dict)

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        """上报设备/智能体资产心跳到 POST /api/probe/heartbeat（携带 X-Probe-Token）。"""
        return self._request_json("POST", "/api/probe/heartbeat", payload)

    def lease_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        """领取控制面下发的任务（POST /api/probe/jobs/lease）。"""
        return self._request_json("POST", "/api/probe/jobs/lease", payload)

    def job_heartbeat(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """任务租约续期并查询取消（POST /api/probe/jobs/<job_id>/heartbeat）。"""
        from urllib.parse import quote

        return self._request_json(
            "POST", f"/api/probe/jobs/{quote(str(job_id), safe='')}/heartbeat", payload
        )

    def post_job_result(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """回传任务原始证据（POST /api/probe/jobs/<job_id>/result）。"""
        from urllib.parse import quote

        return self._request_json(
            "POST", f"/api/probe/jobs/{quote(str(job_id), safe='')}/result", payload
        )
