"""AgentLens 云端部署安全与运维辅助模块（零第三方依赖）。

提供轻量云部署模式（`AGENTLENS_DEPLOY_MODE=cloud` / `--cloud`）所需的核心能力：
- 运行模式解析（`local` / `cloud`）
- 出站 HTTP 请求 SSRF 防护（拦截回环、内网段与云元数据地址）
- 登录接口滑动窗口限流（防止公网暴力破解）
- 环境变量自动初始化首个管理员账号（无交互容器首启）
"""

from __future__ import annotations

import ipaddress
import os
import socket
import threading
import time
from collections import deque
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from .auth import AuthStore

DEPLOY_MODES = ("local", "cloud")

_TRUTHY = {"1", "true", "yes", "on"}
_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
})

# 云元数据地址始终强制阻断，即使开启 allow_private 或配置内网白名单也不放行
_ALWAYS_BLOCKED_IPS = frozenset({
    ipaddress.ip_address("169.254.169.254"),
})
_ALWAYS_BLOCKED_HOSTNAMES = frozenset({
    "metadata.google.internal",
    "metadata.goog",
})


class SSRFError(ValueError):
    """出站 URL 命中云端 SSRF 防护规则时抛出。"""


def _is_truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in _TRUTHY


def resolve_deploy_mode(cloud_flag: bool | None = None) -> str:
    """解析当前部署模式：优先显式 CLI 开关，其次 `AGENTLENS_DEPLOY_MODE` 环境变量。"""
    if cloud_flag is True:
        return "cloud"
    if cloud_flag is False:
        return "local"
    raw = os.environ.get("AGENTLENS_DEPLOY_MODE", "").strip().lower()
    if raw == "cloud":
        return "cloud"
    return "local"


def is_cloud_mode() -> bool:
    return resolve_deploy_mode() == "cloud"


def allow_private_urls(deploy_mode: str | None = None) -> bool:
    """本地模式默认允许访问本机/内网地址；云端模式默认禁止，除非显式设置 `AGENTLENS_ALLOW_PRIVATE_URLS=1`。"""
    mode = deploy_mode or resolve_deploy_mode()
    if mode != "cloud":
        return True
    return _is_truthy(os.environ.get("AGENTLENS_ALLOW_PRIVATE_URLS"))


def _unwrap_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return ip_obj.ipv4_mapped
    return ip_obj


def _is_always_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return _unwrap_ip(ip_obj) in _ALWAYS_BLOCKED_IPS


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip_obj = _unwrap_ip(ip_obj)
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def parse_intranet_allowlist(
    raw: str | None = None,
) -> tuple[list[ipaddress.IPv4Network | ipaddress.IPv6Network], list[str], list[str]]:
    """解析 `AGENTLENS_INTRANET_ALLOWLIST`（逗号分隔的 CIDR、IP、精确域名或 `.suffix`/`*.suffix` 后缀）。

    返回 `(networks, exact_domains, suffix_domains)`。
    """
    text = os.environ.get("AGENTLENS_INTRANET_ALLOWLIST", "") if raw is None else raw
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    exact_domains: list[str] = []
    suffix_domains: list[str] = []
    for part in (text or "").split(","):
        item = part.strip().lower()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
            continue
        except ValueError:
            pass
        if item.startswith("*."):
            suffix = item[1:].rstrip(".")
            if suffix and suffix != ".":
                suffix_domains.append(suffix)
        elif item.startswith("."):
            suffix = item.rstrip(".")
            if suffix and suffix != ".":
                suffix_domains.append(suffix)
        else:
            cleaned = item.rstrip(".")
            if cleaned:
                exact_domains.append(cleaned)
    return networks, exact_domains, suffix_domains


def _ip_in_allowlist(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    unwrapped = _unwrap_ip(ip_obj)
    return any(unwrapped in net for net in networks)


def _host_in_allowlist(host: str, exact_domains: list[str], suffix_domains: list[str]) -> bool:
    if host in exact_domains:
        return True
    for suffix in suffix_domains:
        # suffix 形如 ".corp.internal"
        if host.endswith(suffix) or host == suffix.lstrip("."):
            return True
    return False


def validate_outbound_url(
    url: str,
    *,
    allow_private: bool | None = None,
    intranet_allowlist: str | None = None,
) -> None:
    """校验出站 HTTP(S) URL，拦截云元数据与未授权内网 / 回环 SSRF 目标。

    - `169.254.169.254` 云元数据地址无论是否配置白名单或 `allow_private=True` 均始终强制阻断；
    - 云端模式下可通过 `AGENTLENS_INTRANET_ALLOWLIST`（逗号分隔的 CIDR 或内部域名/后缀）放行授权内网目标。
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise SSRFError("URL 不能为空")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise SSRFError("URL 必须以 http:// 或 https:// 开头")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise SSRFError("URL 缺少有效主机名")

    # 1. 字面量 IP 检查：云元数据地址无论 allow_private 或白名单设置如何，始终阻断
    try:
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None and _is_always_blocked_ip(ip_obj):
        raise SSRFError(f"云端模式下禁止访问云元数据地址：{host}")

    if host in _ALWAYS_BLOCKED_HOSTNAMES:
        raise SSRFError(f"云端模式下禁止访问云元数据地址：{host}")

    permit_private = allow_private_urls() if allow_private is None else bool(allow_private)
    if permit_private:
        return

    networks, exact_domains, suffix_domains = parse_intranet_allowlist(intranet_allowlist)

    if ip_obj is not None:
        if _is_blocked_ip(ip_obj):
            if _ip_in_allowlist(ip_obj, networks):
                return
            raise SSRFError(f"云端模式下禁止访问内网、回环或云元数据地址：{host}")
        return

    domain_allowed = _host_in_allowlist(host, exact_domains, suffix_domains)

    if not domain_allowed and (
        host in _BLOCKED_HOSTNAMES
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise SSRFError(f"云端模式下禁止访问本机或内网域名：{host}")

    # 2. 域名尝试解析并校验解析结果，防止域名指向内网 / 元数据 IP
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
        # DNS 解析失败时交由后续 HTTP 客户端报真实网络错误
        return
    for info in infos:
        addr = info[4][0]
        try:
            resolved_ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if _is_always_blocked_ip(resolved_ip):
            raise SSRFError(f"云端模式下禁止访问解析到云元数据地址的目标：{host} -> {addr}")
        if _is_blocked_ip(resolved_ip):
            if domain_allowed or _ip_in_allowlist(resolved_ip, networks):
                continue
            raise SSRFError(f"云端模式下禁止访问解析到内网/回环地址的目标：{host} -> {addr}")


class LoginRateLimiter:
    """基于内存滑动窗口的线程安全登录限流器。"""

    def __init__(self, *, max_attempts: int = 10, window_seconds: int = 300) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = max(1, int(window_seconds))
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}

    def _prune_locked(self, key: str, now: float) -> deque[float]:
        bucket = self._failures.get(key)
        if bucket is None:
            return deque()
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            self._failures.pop(key, None)
        return bucket

    def check(self, key: str) -> tuple[bool, int]:
        """返回 `(allowed, retry_after_seconds)`。"""
        now = time.monotonic()
        with self._lock:
            bucket = self._prune_locked(key, now)
            if len(bucket) >= self.max_attempts:
                retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            return True, 0

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            bucket = self._prune_locked(key, now)
            bucket.append(now)
            self._failures[key] = bucket

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def bootstrap_admin_from_env(auth: AuthStore) -> dict | None:
    """当账号库为空且设置了 `AGENTLENS_ADMIN_USER` + `AGENTLENS_ADMIN_PASSWORD` 时自动创建初始管理员。"""
    if not auth.needs_setup():
        return None
    username = os.environ.get("AGENTLENS_ADMIN_USER", "").strip()
    password = os.environ.get("AGENTLENS_ADMIN_PASSWORD", "")
    if not username or not password:
        return None
    display_name = os.environ.get("AGENTLENS_ADMIN_DISPLAY_NAME", "").strip() or "管理员"
    return auth.create_admin(username, display_name, password)
