"""AgentLens MCP 一键接入与零配置安装工具。

零第三方依赖，支持为常见外部 Agent 客户端（Claude Code / Cursor / Codex /
Windsurf / Claude Desktop / Antigravity）自动生成、检测、一键写入与卸载
AgentLens MCP 配置，支持：
- Streamable HTTP（默认推荐，零环境配置，直接连接运行中的 AgentLens 审计台 / 桌面端）
- Stdio 本地进程（自动探测当前 Python 解释器与工作区路径，无需手工改占位符）
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .paths import DATA_DIR

DEFAULT_SERVER_NAME = "agentlens"
DEFAULT_HTTP_URL = "http://127.0.0.1:8765/mcp"


@dataclass(frozen=True)
class ClientSpec:
    id: str
    name: str
    format: str  # "json" | "toml"
    supports_http: bool
    supports_project_scope: bool
    http_url_key: str  # "url" | "serverUrl"
    http_type_value: str | None  # e.g. "http" for Claude Code, "remote" for OpenCode
    description: str
    json_root_key: str = "mcpServers"


CLIENT_SPECS: dict[str, ClientSpec] = {
    "claude-code": ClientSpec(
        id="claude-code",
        name="Claude Code",
        format="json",
        supports_http=True,
        supports_project_scope=True,
        http_url_key="url",
        http_type_value="http",
        description="写入 ~/.claude.json（全局）或项目根目录 .mcp.json",
    ),
    "cursor": ClientSpec(
        id="cursor",
        name="Cursor",
        format="json",
        supports_http=True,
        supports_project_scope=True,
        http_url_key="url",
        http_type_value=None,
        description="写入 ~/.cursor/mcp.json（或项目 .cursor/mcp.json）",
    ),
    "codex": ClientSpec(
        id="codex",
        name="Codex CLI",
        format="toml",
        supports_http=True,
        supports_project_scope=False,
        http_url_key="url",
        http_type_value=None,
        description="写入 ~/.codex/config.toml 的 [mcp_servers.agentlens]",
    ),
    "workbuddy": ClientSpec(
        id="workbuddy",
        name="WorkBuddy",
        format="json",
        supports_http=True,
        supports_project_scope=False,
        http_url_key="url",
        http_type_value=None,
        description="写入 ~/.workbuddy/mcp.json",
    ),
    "opencode": ClientSpec(
        id="opencode",
        name="OpenCode",
        format="json",
        supports_http=True,
        supports_project_scope=False,
        http_url_key="url",
        http_type_value="remote",
        description="写入 ~/.config/opencode/opencode.json 的 mcp.agentlens",
        json_root_key="mcp",
    ),
    "antigravity": ClientSpec(
        id="antigravity",
        name="Antigravity",
        format="json",
        supports_http=True,
        supports_project_scope=False,
        http_url_key="serverUrl",
        http_type_value=None,
        description="写入 ~/.gemini/antigravity/mcp_config.json",
    ),
    "windsurf": ClientSpec(
        id="windsurf",
        name="Windsurf",
        format="json",
        supports_http=True,
        supports_project_scope=False,
        http_url_key="serverUrl",
        http_type_value=None,
        description="写入 ~/.codeium/windsurf/mcp_config.json",
    ),
    "claude-desktop": ClientSpec(
        id="claude-desktop",
        name="Claude Desktop",
        format="json",
        supports_http=False,
        supports_project_scope=False,
        http_url_key="url",
        http_type_value=None,
        description="写入 Claude Desktop 配置文件（使用本地 stdio 自动探测路径）",
    ),
}

CLIENT_ORDER = (
    "claude-code",
    "cursor",
    "codex",
    "workbuddy",
    "opencode",
    "antigravity",
    "windsurf",
    "claude-desktop",
)


def resolve_client_config_path(
    client_id: str,
    *,
    scope: str = "global",
    root: Path | None = None,
    home: Path | None = None,
) -> Path:
    """解析目标外部 Agent 客户端的 MCP 配置文件路径。"""
    if client_id not in CLIENT_SPECS:
        raise ValueError(
            f"不支持的客户端：{client_id!r}（支持：{', '.join(CLIENT_ORDER)}）"
        )
    if scope not in ("global", "project"):
        raise ValueError(f"scope 必须为 global 或 project，收到 {scope!r}")

    home_dir = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
    project_root = Path(root).resolve() if root is not None else DATA_DIR.resolve()

    if scope == "project":
        if client_id == "claude-code":
            return project_root / ".mcp.json"
        if client_id == "cursor":
            return project_root / ".cursor" / "mcp.json"
        raise ValueError(f"客户端 {client_id} 不支持 project 级配置，请使用 global")

    if client_id == "claude-code":
        return home_dir / ".claude.json"
    if client_id == "cursor":
        return home_dir / ".cursor" / "mcp.json"
    if client_id == "codex":
        return home_dir / ".codex" / "config.toml"
    if client_id == "workbuddy":
        return home_dir / ".workbuddy" / "mcp.json"
    if client_id == "opencode":
        return home_dir / ".config" / "opencode" / "opencode.json"
    if client_id == "antigravity":
        return home_dir / ".gemini" / "antigravity" / "mcp_config.json"
    if client_id == "windsurf":
        return home_dir / ".codeium" / "windsurf" / "mcp_config.json"
    if client_id == "claude-desktop":
        if sys.platform == "darwin":
            return home_dir / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        if os.name == "nt":
            appdata = os.environ.get("APPDATA")
            base = Path(appdata) if appdata else (home_dir / "AppData" / "Roaming")
            return base / "Claude" / "claude_desktop_config.json"
        return home_dir / ".config" / "Claude" / "claude_desktop_config.json"

    raise ValueError(f"未知客户端：{client_id!r}")


def _resolve_stdio_command(
    *,
    root: Path,
    python_exe: str | None = None,
) -> tuple[str, list[str], dict[str, str]]:
    """探测零占位符的本地 stdio 启动命令与参数。"""
    resolved_root = Path(root).resolve()
    if python_exe:
        exe = str(python_exe)
    else:
        exe = sys.executable

    env: dict[str, str] = {"PYTHONUNBUFFERED": "1"}
    bundle_dir = os.environ.get("AGENTLENS_BUNDLE_DIR", "").strip()
    if bundle_dir:
        env["PYTHONPATH"] = bundle_dir
    else:
        # 若 python_exe 并非已 editable-install，确保直接从仓库根目录也能 import agentlens
        pkg_root = Path(__file__).resolve().parent.parent
        if (pkg_root / "agentlens" / "__init__.py").is_file():
            env["PYTHONPATH"] = str(pkg_root)

    args = ["-m", "agentlens", "mcp", "--root", str(resolved_root)]
    return exe, args, env


def build_mcp_entry(
    client_id: str,
    *,
    transport: str = "http",
    http_url: str = DEFAULT_HTTP_URL,
    root: Path | None = None,
    python_exe: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """为指定客户端构造 MCP Server 配置对象（JSON/TOML 通用数据形态）。"""
    spec = CLIENT_SPECS.get(client_id)
    if spec is None:
        raise ValueError(f"不支持的客户端：{client_id!r}")

    effective_transport = transport
    if effective_transport == "auto":
        effective_transport = "http" if spec.supports_http else "stdio"
    if effective_transport not in ("http", "stdio"):
        raise ValueError(f"transport 必须为 http / stdio / auto，收到 {transport!r}")
    if effective_transport == "http" and not spec.supports_http:
        effective_transport = "stdio"

    resolved_root = Path(root).resolve() if root is not None else DATA_DIR.resolve()

    if effective_transport == "http":
        entry: dict[str, Any] = {}
        if spec.http_type_value:
            entry["type"] = spec.http_type_value
        entry[spec.http_url_key] = http_url
        if client_id == "opencode":
            entry["enabled"] = True
        if token:
            entry["headers"] = {"Authorization": f"Bearer {token}"}
        return entry

    cmd, args, env = _resolve_stdio_command(root=resolved_root, python_exe=python_exe)
    if client_id == "opencode":
        entry = {
            "type": "local",
            "command": [cmd, *args],
            "enabled": True,
        }
        if env:
            entry["environment"] = env
        return entry
    entry = {
        "command": cmd,
        "args": args,
    }
    if env:
        entry["env"] = env
    return entry


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _render_codex_toml_section(server_name: str, entry: dict[str, Any]) -> str:
    lines = [f"[mcp_servers.{server_name}]"]
    if "url" in entry:
        lines.append(f"url = {_toml_quote(str(entry['url']))}")
        headers = entry.get("headers")
        if isinstance(headers, dict) and headers:
            lines.append(f"[mcp_servers.{server_name}.http_headers]")
            for k, v in headers.items():
                lines.append(f"{k} = {_toml_quote(str(v))}")
    else:
        lines.append(f"command = {_toml_quote(str(entry['command']))}")
        args_str = ", ".join(_toml_quote(str(a)) for a in entry.get("args", []))
        lines.append(f"args = [{args_str}]")
        env = entry.get("env")
        if isinstance(env, dict) and env:
            lines.append(f"[mcp_servers.{server_name}.env]")
            for k, v in env.items():
                lines.append(f"{k} = {_toml_quote(str(v))}")
    return "\n".join(lines) + "\n"


def _strip_toml_server_sections(content: str, server_name: str) -> tuple[str, bool]:
    """移除 TOML 文件中 [mcp_servers.<name>] 及其子表，保留其余全部内容。"""
    header_pat = re.compile(r"^\s*\[([^\]]+)\]\s*$")
    target_prefix = f"mcp_servers.{server_name}"
    out_lines: list[str] = []
    skipping = False
    removed = False

    for line in content.splitlines(keepends=True):
        m = header_pat.match(line)
        if m:
            section = m.group(1).strip()
            if section == target_prefix or section.startswith(target_prefix + "."):
                skipping = True
                removed = True
                continue
            skipping = False
        if not skipping:
            out_lines.append(line)

    cleaned = "".join(out_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned, removed


def _extract_toml_server_info(content: str, server_name: str) -> dict[str, Any] | None:
    """从 Codex config.toml 中粗略提取指定 server section 的 url / command。"""
    header_pat = re.compile(r"^\s*\[([^\]]+)\]\s*$")
    target = f"mcp_servers.{server_name}"
    in_section = False
    found = False
    info: dict[str, Any] = {}
    for raw in content.splitlines():
        m = header_pat.match(raw)
        if m:
            sec = m.group(1).strip()
            if sec == target:
                in_section = True
                found = True
                continue
            if sec.startswith(target + "."):
                in_section = False
                continue
            in_section = False
            continue
        if in_section:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k in ("url", "command"):
                info[k] = v
    return info if found else None


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.agentlens.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def render_config_snippet(
    client_id: str,
    *,
    transport: str = "http",
    http_url: str = DEFAULT_HTTP_URL,
    root: Path | None = None,
    python_exe: str | None = None,
    token: str | None = None,
    server_name: str = DEFAULT_SERVER_NAME,
) -> str:
    """渲染可直接粘贴到目标客户端配置文件中的完整代码片段。"""
    spec = CLIENT_SPECS[client_id]
    entry = build_mcp_entry(
        client_id,
        transport=transport,
        http_url=http_url,
        root=root,
        python_exe=python_exe,
        token=token,
    )
    if spec.format == "toml":
        return _render_codex_toml_section(server_name, entry)
    return json.dumps({spec.json_root_key: {server_name: entry}}, ensure_ascii=False, indent=2)


def _read_existing_entry(
    client_id: str,
    config_path: Path,
    *,
    server_name: str = DEFAULT_SERVER_NAME,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    """返回 (file_exists, existing_entry, parse_error)。"""
    if not config_path.is_file():
        return False, None, None
    try:
        raw = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        return True, None, f"读取失败：{exc}"

    spec = CLIENT_SPECS[client_id]
    if spec.format == "toml":
        return True, _extract_toml_server_info(raw, server_name), None

    if not raw.strip():
        return True, None, None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return True, None, f"JSON 解析失败：{exc}"
    if not isinstance(data, dict):
        return True, None, "配置文件根节点不是 JSON 对象"
    servers = data.get(spec.json_root_key)
    if isinstance(servers, dict) and isinstance(servers.get(server_name), dict):
        return True, servers[server_name], None
    return True, None, None


def _entry_transport(entry: dict[str, Any] | None) -> str | None:
    if not entry:
        return None
    if "url" in entry or "serverUrl" in entry:
        return "http"
    if "command" in entry:
        return "stdio"
    return None


def _entry_target(entry: dict[str, Any] | None) -> str | None:
    if not entry:
        return None
    for key in ("url", "serverUrl", "command"):
        if key in entry and entry[key]:
            return str(entry[key])
    return None


def detect_clients(
    *,
    http_url: str = DEFAULT_HTTP_URL,
    root: Path | None = None,
    home: Path | None = None,
    transport: str = "http",
    token: str | None = None,
    server_name: str = DEFAULT_SERVER_NAME,
    remote_only: bool = False,
) -> list[dict[str, Any]]:
    """扫描所有支持的外部 Agent 客户端的 MCP 接入状态。

    `remote_only=True`（云端模式）时跳过宿主机本地目录探测，仅返回支持 Streamable HTTP 的客户端配置片段。
    """
    resolved_root = Path(root).resolve() if root is not None else DATA_DIR.resolve()
    items: list[dict[str, Any]] = []
    for cid in CLIENT_ORDER:
        spec = CLIENT_SPECS[cid]
        if remote_only and not spec.supports_http:
            continue
        if remote_only:
            eff_transport = "http"
            items.append(
                {
                    "id": spec.id,
                    "name": spec.name,
                    "format": spec.format,
                    "description": spec.description,
                    "supports_http": spec.supports_http,
                    "supports_project_scope": False,
                    "config_path": "",
                    "config_exists": False,
                    "client_detected": False,
                    "installed": False,
                    "installed_transport": None,
                    "installed_target": None,
                    "up_to_date": False,
                    "parse_error": None,
                    "recommended_transport": eff_transport,
                    "snippet": render_config_snippet(
                        cid,
                        transport=eff_transport,
                        http_url=http_url,
                        root=resolved_root,
                        token=token,
                        server_name=server_name,
                    ),
                }
            )
            continue
        cfg_path = resolve_client_config_path(cid, scope="global", root=resolved_root, home=home)
        file_exists, existing, parse_error = _read_existing_entry(
            cid, cfg_path, server_name=server_name
        )
        home_dir = Path(home).expanduser().resolve() if home is not None else Path.home().resolve()
        if cid == "claude-code":
            # ~/.claude.json 的父目录是 HOME（总是存在），因此按 ~/.claude.json 或 ~/.claude/ 判断
            client_detected = file_exists or (home_dir / ".claude").is_dir()
        else:
            client_detected = file_exists or cfg_path.parent.is_dir()
        eff_transport = transport if (transport == "stdio" or spec.supports_http) else "stdio"
        expected_entry = build_mcp_entry(
            cid,
            transport=eff_transport,
            http_url=http_url,
            root=resolved_root,
            token=token,
        )
        installed_transport = _entry_transport(existing)
        installed_target = _entry_target(existing)
        expected_target = _entry_target(expected_entry)
        up_to_date = bool(
            existing is not None
            and installed_transport == eff_transport
            and installed_target == expected_target
        )
        items.append(
            {
                "id": spec.id,
                "name": spec.name,
                "format": spec.format,
                "description": spec.description,
                "supports_http": spec.supports_http,
                "supports_project_scope": spec.supports_project_scope,
                "config_path": str(cfg_path),
                "config_exists": file_exists,
                "client_detected": client_detected,
                "installed": existing is not None,
                "installed_transport": installed_transport,
                "installed_target": installed_target,
                "up_to_date": up_to_date,
                "parse_error": parse_error,
                "recommended_transport": eff_transport,
                "snippet": render_config_snippet(
                    cid,
                    transport=eff_transport,
                    http_url=http_url,
                    root=resolved_root,
                    token=token,
                    server_name=server_name,
                ),
            }
        )
    return items


def install_client(
    client_id: str,
    *,
    transport: str = "http",
    http_url: str = DEFAULT_HTTP_URL,
    scope: str = "global",
    root: Path | None = None,
    home: Path | None = None,
    python_exe: str | None = None,
    token: str | None = None,
    server_name: str = DEFAULT_SERVER_NAME,
    dry_run: bool = False,
) -> dict[str, Any]:
    """一键将 AgentLens MCP 配置写入目标外部客户端（安全合并，不覆盖其他配置）。"""
    spec = CLIENT_SPECS.get(client_id)
    if spec is None:
        raise ValueError(
            f"不支持的客户端：{client_id!r}（支持：{', '.join(CLIENT_ORDER)}）"
        )
    resolved_root = Path(root).resolve() if root is not None else DATA_DIR.resolve()
    cfg_path = resolve_client_config_path(client_id, scope=scope, root=resolved_root, home=home)
    eff_transport = transport
    if eff_transport == "auto":
        eff_transport = "http" if spec.supports_http else "stdio"
    if eff_transport == "http" and not spec.supports_http:
        eff_transport = "stdio"

    entry = build_mcp_entry(
        client_id,
        transport=eff_transport,
        http_url=http_url,
        root=resolved_root,
        python_exe=python_exe,
        token=token,
    )

    if spec.format == "toml":
        existing_text = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        cleaned, replaced = _strip_toml_server_sections(existing_text, server_name)
        section = _render_codex_toml_section(server_name, entry)
        if cleaned.strip():
            new_text = cleaned.rstrip() + "\n\n" + section
        else:
            new_text = section
        if not dry_run:
            _atomic_write_text(cfg_path, new_text)
        return {
            "ok": True,
            "client": client_id,
            "name": spec.name,
            "scope": scope,
            "transport": eff_transport,
            "config_path": str(cfg_path),
            "replaced": replaced,
            "dry_run": dry_run,
            "entry": entry,
            "snippet": section,
        }

    # JSON 格式客户端
    data: dict[str, Any] = {}
    if cfg_path.is_file():
        raw = cfg_path.read_text(encoding="utf-8")
        if raw.strip():
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"现有配置文件 {cfg_path} 不是 JSON 对象，已中止写入以保护原配置")
            data = parsed
    servers = data.get(spec.json_root_key)
    if servers is None:
        servers = {}
        data[spec.json_root_key] = servers
    elif not isinstance(servers, dict):
        raise ValueError(f"现有配置文件 {cfg_path} 的 {spec.json_root_key} 字段不是对象，已中止写入")

    replaced = server_name in servers
    servers[server_name] = entry
    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if not dry_run:
        _atomic_write_text(cfg_path, rendered)
    return {
        "ok": True,
        "client": client_id,
        "name": spec.name,
        "scope": scope,
        "transport": eff_transport,
        "config_path": str(cfg_path),
        "replaced": replaced,
        "dry_run": dry_run,
        "entry": entry,
        "snippet": json.dumps({spec.json_root_key: {server_name: entry}}, ensure_ascii=False, indent=2),
    }


def uninstall_client(
    client_id: str,
    *,
    scope: str = "global",
    root: Path | None = None,
    home: Path | None = None,
    server_name: str = DEFAULT_SERVER_NAME,
) -> dict[str, Any]:
    """从目标客户端配置文件中移除 AgentLens MCP 条目，保留其余配置。"""
    spec = CLIENT_SPECS.get(client_id)
    if spec is None:
        raise ValueError(
            f"不支持的客户端：{client_id!r}（支持：{', '.join(CLIENT_ORDER)}）"
        )
    resolved_root = Path(root).resolve() if root is not None else DATA_DIR.resolve()
    cfg_path = resolve_client_config_path(client_id, scope=scope, root=resolved_root, home=home)
    if not cfg_path.is_file():
        return {
            "ok": True,
            "client": client_id,
            "removed": False,
            "config_path": str(cfg_path),
        }

    if spec.format == "toml":
        raw = cfg_path.read_text(encoding="utf-8")
        cleaned, removed = _strip_toml_server_sections(raw, server_name)
        if removed:
            _atomic_write_text(cfg_path, cleaned)
        return {
            "ok": True,
            "client": client_id,
            "removed": removed,
            "config_path": str(cfg_path),
        }

    raw = cfg_path.read_text(encoding="utf-8")
    if not raw.strip():
        return {
            "ok": True,
            "client": client_id,
            "removed": False,
            "config_path": str(cfg_path),
        }
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"现有配置文件 {cfg_path} 不是 JSON 对象")
    servers = data.get(spec.json_root_key)
    if not isinstance(servers, dict) or server_name not in servers:
        return {
            "ok": True,
            "client": client_id,
            "removed": False,
            "config_path": str(cfg_path),
        }
    del servers[server_name]
    _atomic_write_text(cfg_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return {
        "ok": True,
        "client": client_id,
        "removed": True,
        "config_path": str(cfg_path),
    }


def detect_cli_command() -> str:
    """返回可用的 agentlens-mcp 命令或 python -m agentlens mcp 提示。"""
    found = shutil.which("agentlens-mcp")
    if found:
        return found
    return f"{sys.executable} -m agentlens mcp"
