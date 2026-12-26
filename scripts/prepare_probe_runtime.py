"""为 AgentLens Probe 独立桌面端组装精简、自包含的 Python 探针运行时。

在 macOS 与 Windows 上运行：
    python scripts/prepare_probe_runtime.py                                   # 默认：uv 托管 Python + uv 按锁文件安装最小依赖
    python scripts/prepare_probe_runtime.py --skip-python-download            # 完全离线：复用已缓存的 uv 托管 Python，依赖从本地 site-packages 复制
    python scripts/prepare_probe_runtime.py --out /tmp/probe_rt --force --skip-python-download --verify

产出目录：probe-app/src-tauri/resources/（可通过 --output-dir 覆盖）
  ├── python-runtime/   # 可重定位的独立 Python（POSIX: bin/python3，Windows: python.exe）+ 仅 pydantic / PyYAML 及其传递依赖
  ├── app/              # 仅 `python -m agentlens.probe` 导入闭包所需的 agentlens 子集（不含 web_demo / cases / recordings / judgements / reviews / tests / docs / rich 等）
  └── manifest.json     # 构建元数据（文件清单 + sha256、依赖来源与验证结果；仅在构建完成后写出）

探针 App（probe-app/src-tauri/src/lib.rs 的 resolve_probe_runner）按下面的方式调用产出物：
    PYTHONPATH=<resources>/app <resources>/python-runtime/bin/python3 -m agentlens.probe <子命令>

安全约定：只创建/替换输出目录下的 app/、python-runtime/、manifest.json 三个条目，其余文件一律不动；
已存在构建产物且未加 --force 时拒绝覆盖。构建或验证失败会清理本次生成的产物并以非零退出码结束，不留半成品。
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

if sys.version_info < (3, 9):
    raise SystemExit("prepare_probe_runtime.py 需要 Python 3.9 及以上版本")

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = REPO_ROOT / "probe-app" / "src-tauri" / "resources"
PYTHON_SPEC = "3.10"
MANIFEST_NAME = "manifest.json"
RUNTIME_NAME = "agentlens-probe"  # manifest["runtime"]，用于识别「本脚本生成的输出」
OWNED_ENTRY_NAMES = ("app", "python-runtime", MANIFEST_NAME)  # 本脚本唯一会创建/删除的输出条目
IGNORED_EXISTING_NAMES = (".gitkeep", ".DS_Store")
VERIFY_TIMEOUT_S = 180
HOOK_BLOCK_EXIT_CODE = 2  # agentlens.probe.hooks.BLOCK_EXIT_CODE：拦截决策对应的进程退出码

# 从内置 Python 标准库中裁掉的非必要目录（与 prepare_desktop_runtime.py 一致，保留 sqlite3 / ssl / http / json / urllib 等核心库）
STDLIB_PRUNE_DIRS: tuple[str, ...] = (
    "test",
    "tests",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
    "lib2to3",
    "pydoc_data",
)

# 设计文档 §5.3 要求带入探针包的源码（文件按精确路径、目录按前缀匹配）
PROBE_REQUIRED_SOURCES: tuple[str, ...] = (
    "agentlens/__init__.py",
    "agentlens/schema.py",
    "agentlens/paths.py",
    "agentlens/probe",  # 探针包整体（产品本体）
    "agentlens/ingest",
    "agentlens/policy",
)
# 设计文档清单之外、在不改动 agentlens/ 源码的前提下无法剥离的已知传递依赖：
#   agentlens/ingest/__init__.py 急切导入 .otel → ..adapters.base → ..cases；
#   agentlens/adapters/__init__.py 急切导入 .campus_copilot → ..tools；
#   agentlens/cases.py 在函数体内延迟导入 .tool_catalog。
# 导入闭包一旦超出以上两份白名单（例如探针代码新增 `from ..auth import ...`），构建立即失败并指出引入位置。
PROBE_TRANSITIVE_SOURCES: tuple[str, ...] = (
    "agentlens/adapters/__init__.py",
    "agentlens/adapters/base.py",
    "agentlens/adapters/campus_copilot.py",
    "agentlens/cases.py",
    "agentlens/tools.py",
    "agentlens/tool_catalog.py",
)

# 明确禁止打入探针包的仓库目录名（对 app/ 按名字做负向断言）
FORBIDDEN_REPO_ENTRIES: tuple[str, ...] = (
    "web_demo",
    "cases",
    "recordings",
    "judgements",
    "reviews",
    "results",
    "agents",
    "fixtures",
    "examples",
    "tests",
    "docs",
    "desktop",
    "probe-app",
    "scripts",
    "policies",
)
# 严禁被探针加载的模块
FORBIDDEN_MODULES: tuple[str, ...] = ("web_demo", "rich")

# 最小运行时依赖（分发名，规范化后比较）及其已登记的传递依赖；出现白名单之外的传递依赖时构建失败
MINIMAL_DEPS: tuple[str, ...] = ("pydantic", "pyyaml")
MINIMAL_DEPS_TRANSITIVE: tuple[str, ...] = (
    "pydantic-core",
    "annotated-types",
    "typing-inspection",
    "typing-extensions",
)
# 上述分发提供的顶层导入名：探针源码只允许引用这些第三方模块，内置运行时也只允许加载它们
THIRD_PARTY_IMPORT_ALLOWLIST: tuple[str, ...] = (
    "pydantic",
    "pydantic_core",
    "yaml",
    "_yaml",
    "annotated_types",
    "typing_extensions",
    "typing_inspection",
)
# rich 及其伴随包的导入名：在内置运行时中必须连「可导入」都不成立
FORBIDDEN_IMPORTS: tuple[str, ...] = ("web_demo", "rich", "pygments", "markdown_it", "mdurl")


class ProbeRuntimeError(RuntimeError):
    """可直接展示给用户的构建/验证错误（由 main 统一打印，不输出 traceback）。"""


@dataclass
class AppSelection:
    """探针代码的静态选择结果。"""

    files: list[str]  # 相对仓库根的文件路径（已排序）
    modules: dict[str, str]  # 相对路径 -> 模块名
    imported_by: dict[str, list[str]]  # 相对路径 -> ["导入方文件:行号", ...]
    third_party_imports: dict[str, list[str]]  # 顶层非 agentlens 模块 -> ["导入方文件:行号", ...]


@dataclass
class RuntimeSource:
    """将复制进探针包的完整独立解释器。"""

    root: Path
    mode: str  # uv-standalone / current-python
    version: str
    tag: str  # major.minor，用于校验离线依赖的 ABI 兼容性
    label: str  # 仅目录名，避免把构建机绝对路径写入产物
    builtin_modules: list[str]


# ---------------------------------------------------------------------------
# 探针代码选择：静态计算 `python -m agentlens.probe` 的仓库内导入闭包
# ---------------------------------------------------------------------------


def _module_file(repo_root: Path, module: str) -> Path | None:
    base = repo_root.joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _is_type_checking_guard(test: ast.AST) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _iter_import_sites(tree: ast.AST):
    """遍历模块 AST，产出 (import 节点, 是否位于函数体内)。`if TYPE_CHECKING:` 块运行期不会执行，整体跳过。"""
    stack = [(tree, False)]
    while stack:
        node, lazy = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            lazy = True
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for child in node.orelse:
                stack.append((child, lazy))
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node, lazy
        for child in ast.iter_child_nodes(node):
            stack.append((child, lazy))


def _resolve_repo_imports(repo_root: Path, importer: str, node: ast.Import | ast.ImportFrom) -> list[str]:
    """把一条 import 语句直接写明的仓库内模块解析出来（`from x import y` 中的 y 若是子模块也算）。"""
    targets: list[str] = []
    if isinstance(node, ast.Import):
        targets = [alias.name for alias in node.names if alias.name.split(".")[0] == "agentlens"]
    else:
        if node.level == 0:
            if not node.module or node.module.split(".")[0] != "agentlens":
                return []
            base_parts = node.module.split(".")
        else:
            parts = importer.split(".")
            importer_file = _module_file(repo_root, importer)
            if importer_file is None or importer_file.name != "__init__.py":
                parts = parts[:-1]
            cut = node.level - 1
            if cut > len(parts):
                return []
            base_parts = parts[: len(parts) - cut]
            if node.module:
                base_parts += node.module.split(".")
        base = ".".join(base_parts)
        targets = [base] + [base + "." + alias.name for alias in node.names]
    return sorted({target for target in targets if _module_file(repo_root, target) is not None})


def _absolute_import_tops(node: ast.Import | ast.ImportFrom) -> list[str]:
    """绝对导入语句涉及的顶层模块名（用于统计第三方依赖）。"""
    if isinstance(node, ast.Import):
        return [alias.name.split(".")[0] for alias in node.names]
    if node.level == 0 and node.module:
        return [node.module.split(".")[0]]
    return []


def _source_allowed(rel_path: str) -> bool:
    for entry in PROBE_REQUIRED_SOURCES + PROBE_TRANSITIVE_SOURCES:
        if rel_path == entry or (not entry.endswith(".py") and rel_path.startswith(entry + "/")):
            return True
    return False


def select_probe_app_files(repo_root: Path = REPO_ROOT) -> AppSelection:
    """静态计算探针的导入闭包（含函数内延迟导入与各级父包），并校验每个文件都在源码白名单内。

    以 agentlens/__init__.py、schema.py、paths.py 与整个 agentlens/probe/ 为根做广度优先遍历。
    不依赖任何解释器执行仓库代码，因此文件选择是确定性的、可审计的。
    """
    for rel in (
        "agentlens/__init__.py",
        "agentlens/schema.py",
        "agentlens/paths.py",
        "agentlens/probe/__init__.py",
        "agentlens/probe/__main__.py",
    ):
        if not (repo_root / rel).is_file():
            raise ProbeRuntimeError(f"缺少探针必需文件：{repo_root / rel}")

    seeds = ["agentlens", "agentlens.schema", "agentlens.paths"]
    for path in sorted((repo_root / "agentlens" / "probe").rglob("*.py")):
        rel = path.relative_to(repo_root).as_posix()
        if rel == "agentlens/probe/dashboard.py":
            # 仅服务端看板聚合模块导入，探针 CLI / 运行时不需要
            continue
        parts = list(path.relative_to(repo_root).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        seeds.append(".".join(parts))

    closure: dict[str, Path] = {}
    imported_by: dict[str, list[str]] = {}
    third_party: dict[str, list[str]] = {}
    queue = list(seeds)
    while queue:
        module = queue.pop(0)
        if module in closure:
            continue
        source = _module_file(repo_root, module)
        if source is None:
            raise ProbeRuntimeError(f"缺少模块源文件：{module}")
        closure[module] = source
        rel_importer = source.relative_to(repo_root).as_posix()
        try:
            tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        except SyntaxError as exc:
            raise ProbeRuntimeError(
                f"无法解析 {rel_importer}：{exc}（请使用不低于 {PYTHON_SPEC} 的 Python 运行本脚本）"
            ) from exc
        for node, _lazy in _iter_import_sites(tree):
            site = rel_importer + ":" + str(node.lineno)
            for target in _resolve_repo_imports(repo_root, module, node):
                imported_by.setdefault(target, []).append(site)
                parts = target.split(".")
                # 导入子模块会先执行各级父包的 __init__，父包同样必须进入闭包
                for index in range(1, len(parts) + 1):
                    ancestor = ".".join(parts[:index])
                    if ancestor not in closure:
                        queue.append(ancestor)
            for top in _absolute_import_tops(node):
                if top != "agentlens":
                    third_party.setdefault(top, []).append(site)

    def _site_sort_key(site: str) -> tuple[str, int]:
        path, _, line = site.rpartition(":")
        return path, int(line)

    files: dict[str, str] = {}
    importers_by_path: dict[str, list[str]] = {}
    for module, source in closure.items():
        rel = source.relative_to(repo_root).as_posix()
        if not _source_allowed(rel):
            raise ProbeRuntimeError(
                f"探针导入闭包超出源码白名单：{module}（{rel}）\n"
                f"  引入位置：{sorted(set(imported_by.get(module, [])), key=_site_sort_key)}\n"
                "设计文档 §5.3 的文件清单之外出现了新的传递依赖。若确属探针必需，请将其加入 PROBE_TRANSITIVE_SOURCES；"
                "否则应解除探针代码对该模块的依赖。"
            )
        files[rel] = module
        importers_by_path[rel] = sorted(set(imported_by.get(module, [])), key=_site_sort_key)

    return AppSelection(
        files=sorted(files),
        modules=files,
        imported_by=importers_by_path,
        third_party_imports=third_party,
    )


def _check_third_party_imports(selection: AppSelection, stdlib_names: set[str]) -> None:
    """探针源码只允许引用标准库与白名单内的第三方模块，web_demo / rich 等在此处即被拒绝（含延迟导入）。"""
    allowed = set(THIRD_PARTY_IMPORT_ALLOWLIST)
    for top in sorted(selection.third_party_imports):
        if top in stdlib_names or top in allowed:
            continue
        raise ProbeRuntimeError(
            f"探针代码引入了最小依赖之外的第三方模块 `{top}`：{selection.third_party_imports[top]}\n"
            f"探针运行时仅允许 {sorted(allowed)}，请移除该依赖后重新构建。"
        )


# ---------------------------------------------------------------------------
# Python 运行时：定位、复制、裁剪
# ---------------------------------------------------------------------------


def _run(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    print("+ " + " ".join(cmd), flush=True)
    return subprocess.run(
        cmd,
        env=env,
        cwd=str(cwd) if cwd else None,
        check=True,
        text=True,
    )


def _ignore_junk(_src: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in ("__pycache__", ".DS_Store", ".pytest_cache", ".mypy_cache"):
            ignored.add(name)
        elif name.startswith("._") or name.endswith((".pyc", ".pyo")):
            ignored.add(name)
    return ignored


def _find_uv() -> str | None:
    return shutil.which("uv")


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _bundled_python_exe(python_dir: Path) -> Path:
    if os.name == "nt":
        return python_dir / "python.exe"
    for candidate in (python_dir / "bin" / "python3", python_dir / "bin" / "python"):
        if candidate.exists():
            return candidate
    return python_dir / "bin" / "python3"


def _site_packages_dirs(prefix: Path) -> list[Path]:
    if os.name == "nt":
        candidates = [prefix / "Lib" / "site-packages"]
    else:
        candidates = sorted((prefix / "lib").glob("python3.*/site-packages"))
    return [p for p in candidates if p.is_dir()]


_INTERPRETER_INFO_CODE = (
    "import json, platform, sys, sysconfig; "
    "print(json.dumps({"
    "'version': platform.python_version(), "
    "'tag': '%d.%d' % sys.version_info[:2], "
    "'executable': sys.executable, "
    "'prefix': sys.prefix, "
    "'base_prefix': sys.base_prefix, "
    "'framework': sysconfig.get_config_var('PYTHONFRAMEWORK') or '', "
    "'builtin_modules': sorted(sys.builtin_module_names)}))"
)


def _interpreter_info(exe: Path, *, env: dict[str, str] | None = None) -> dict:
    proc = subprocess.run(
        [str(exe), "-I", "-B", "-X", "utf8", "-c", _INTERPRETER_INFO_CODE],
        env=env,
        check=False,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ProbeRuntimeError(f"无法执行解释器 {exe}（退出码 {proc.returncode}）：{proc.stderr.strip()[:600]}")
    return json.loads(proc.stdout)


def _validate_runtime_source(root: Path, info: dict) -> None:
    """只接受可整体复制、复制后可重定位的解释器：拒绝 macOS framework 构建等非独立布局。"""
    if sys.platform == "darwin" and info.get("framework"):
        raise ProbeRuntimeError(
            f"Python {info['version']} 是 macOS framework 构建（PYTHONFRAMEWORK={info['framework']}），"
            "其动态库以绝对安装路径绑定，复制进应用包后无法重定位；请改用默认模式（uv 托管的 python-build-standalone）。"
        )
    if os.name == "nt":
        layout_ok = (root / "Lib").is_dir() and (root / "python.exe").is_file() and any(root.glob("python3*.dll"))
    else:
        layout_ok = bool(list((root / "lib").glob("python3.*"))) and _bundled_python_exe(root).is_file()
    if not layout_ok:
        raise ProbeRuntimeError(f"解释器目录不是可整体复制的完整独立布局：{root}（{info.get('executable')}）")


def _uv_find_python(find_cmd: list[str], env: dict[str, str]) -> Path | None:
    proc = subprocess.run(find_cmd, env=env, check=False, text=True, capture_output=True)
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode == 0 and lines:
        return Path(lines[-1]).resolve()
    return None


def _plan_runtime_source(args: argparse.Namespace, *, offline: bool) -> RuntimeSource | None:
    """定位将复制进探针包的解释器：--use-current-python 取 sys.base_prefix，否则用 uv 托管的 python-build-standalone。"""
    if args.app_only:
        return None
    if args.use_current_python:
        # venv 的 bin/python 只是指向基础解释器的符号链接，复制 venv 无法重定位，因此一律取 sys.base_prefix
        root = Path(sys.base_prefix).resolve()
        exe = _bundled_python_exe(root)
        if not exe.is_file():
            raise ProbeRuntimeError(
                f"当前解释器不是可整体复制的独立布局（缺少 {exe}）：{sys.executable}\n"
                "请改用默认模式（uv 托管 Python）或 --app-only。"
            )
        info = _interpreter_info(exe)
        _validate_runtime_source(root, info)
        print(f"使用当前解释器的独立运行时 {info['version']}：{root}", flush=True)
        return RuntimeSource(
            root=root,
            mode="current-python",
            version=info["version"],
            tag=info["tag"],
            label=root.name,
            builtin_modules=info["builtin_modules"],
        )

    uv = _find_uv()
    if uv is None:
        raise ProbeRuntimeError(
            "未找到 uv 命令。请先安装 uv（https://docs.astral.sh/uv/），或改用 --use-current-python / --app-only。"
        )
    # 清除 VIRTUAL_ENV 并加 --no-project，防止 uv python find 误命中当前 .venv 的解释器
    uv_env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    find_cmd = [uv] + (["--offline"] if offline else []) + [
        "python",
        "find",
        args.python_spec,
        "--managed-python",
        "--no-project",
    ]
    exe_path = _uv_find_python(find_cmd, uv_env)
    if exe_path is None:
        if offline:
            raise ProbeRuntimeError(
                f"未找到已缓存的 uv 托管 Python {args.python_spec}，且已指定 --skip-python-download（禁止下载）。\n"
                f"可选：去掉 --skip-python-download；或先执行 `uv python install {args.python_spec}`；"
                "或改用 --use-current-python / --app-only。"
            )
        _run([uv, "python", "install", args.python_spec, "--managed-python"], env=uv_env)
        exe_path = _uv_find_python(find_cmd, uv_env)
        if exe_path is None:
            raise ProbeRuntimeError(f"uv 已安装 Python {args.python_spec}，但仍无法定位其可执行文件。")
    if not exe_path.is_file():
        raise ProbeRuntimeError(f"uv 返回的 Python 路径不存在：{exe_path}")

    info = _interpreter_info(exe_path, env=uv_env)
    root = Path(info["base_prefix"]).resolve()
    _validate_runtime_source(root, info)
    print(f"使用 uv 托管 Python {info['version']}：{root}", flush=True)
    return RuntimeSource(
        root=root,
        mode="uv-standalone",
        version=info["version"],
        tag=info["tag"],
        label=root.name,
        builtin_modules=info["builtin_modules"],
    )


def _runtime_copy_ignore(src_root: Path):
    """复制解释器时直接跳过非必要内容（比先复制再删除更快，也避免把 test/ 等大目录拷进外部卷）。"""

    def _ignore(src: str, names: list[str]) -> set[str]:
        ignored = _ignore_junk(src, names)
        parts = Path(os.path.normpath(src)).relative_to(src_root).parts
        name_set = set(names)
        if os.name != "nt":
            if not parts:  # 运行时根目录
                ignored |= name_set & {"include", "share"}
            elif parts == ("bin",):
                # 仅保留 python* 可执行文件，丢弃 pip / 2to3 / idle / pydoc 等随解释器附带的启动脚本
                ignored |= {name for name in names if not name.startswith("python")}
            elif parts == ("lib",):
                # tkinter 已被裁剪，随之删除 Tcl/Tk 运行库；pkgconfig 指向的 include/ 也已裁剪
                ignored |= {
                    name
                    for name in names
                    if name.startswith(("tcl", "tk", "itcl", "thread", "libtcl", "libtk", "pkgconfig"))
                }
            elif len(parts) == 2 and parts[0] == "lib" and parts[1].startswith("python3."):
                ignored |= name_set & set(STDLIB_PRUNE_DIRS)
                ignored.add("site-packages")  # 源解释器自带的 pip / setuptools 一律不带，稍后只装入最小依赖
        else:
            if not parts:
                ignored |= name_set & {"include", "share", "Scripts", "Tools", "tcl"}
            elif parts == ("Lib",):
                ignored |= name_set & set(STDLIB_PRUNE_DIRS)
                ignored.add("site-packages")
        return ignored

    return _ignore


def _lib_roots(python_dir: Path) -> list[Path]:
    return [python_dir / "Lib"] if os.name == "nt" else list((python_dir / "lib").glob("python3.*"))


def _prepare_site_packages(python_dir: Path) -> Path:
    """确保内置运行时只有一个干净的 site-packages，并返回其路径。"""
    lib_roots = _lib_roots(python_dir)
    if len(lib_roots) != 1:
        raise ProbeRuntimeError(f"无法确定内置运行时的标准库目录：{python_dir}")
    site = lib_roots[0] / "site-packages"
    if site.exists():
        shutil.rmtree(site)
    site.mkdir(parents=True)
    return site


def _check_no_escaping_symlinks(root: Path) -> None:
    """独立运行时内的符号链接必须全部指向运行时内部（venv 的 bin/python -> 系统 Python 这类外链会让产物无法重定位）。"""
    resolved_root = root.resolve()
    for path in root.rglob("*"):
        if path.is_symlink():
            link_target = os.readlink(path)
            resolved = path.parent.joinpath(link_target).resolve()
            if not resolved.is_relative_to(resolved_root):
                raise ProbeRuntimeError(f"内置运行时存在指向外部的符号链接：{path} -> {link_target}")


def _prepare_python_runtime(source: RuntimeSource, python_dir: Path) -> Path:
    """复制完整解释器、裁剪非必要内容，并确认复制后的解释器以 python_dir 作为自身前缀（即完全自包含）。"""
    print(f"复制独立 Python {source.version}：{source.label} -> {python_dir}", flush=True)
    shutil.copytree(str(source.root), str(python_dir), symlinks=True, ignore=_runtime_copy_ignore(source.root))
    _prepare_site_packages(python_dir)
    exe = _bundled_python_exe(python_dir)
    if not exe.is_file():
        raise ProbeRuntimeError(f"内置 Python 可执行文件缺失：{exe}")
    if (python_dir / "pyvenv.cfg").exists():
        raise ProbeRuntimeError(f"内置运行时不应该是 venv（发现 pyvenv.cfg）：{python_dir}")
    _check_no_escaping_symlinks(python_dir)
    info = _interpreter_info(exe)
    expected = python_dir.resolve()
    for key in ("prefix", "base_prefix"):
        if Path(info[key]).resolve() != expected:
            raise ProbeRuntimeError(f"非独立 Python 运行时: {key}={info[key]} != {expected}")
    return exe


def _runtime_stdlib_names(python_root: Path) -> set[str]:
    """枚举解释器自带标准库的顶层模块名（.py / 包目录 / 扩展模块），用于区分第三方依赖。"""
    lib_roots = _lib_roots(python_root)
    dynload_dirs = [python_root / "DLLs"] if os.name == "nt" else [root / "lib-dynload" for root in lib_roots]
    return _stdlib_names(lib_roots, dynload_dirs)


def _stdlib_names(lib_roots: list[Path], dynload_dirs: list[Path]) -> set[str]:
    names: set[str] = set()
    for lib_root in lib_roots:
        if not lib_root.is_dir():
            continue
        for entry in lib_root.iterdir():
            if entry.name in ("site-packages", "__pycache__"):
                continue
            names.add(entry.name[:-3] if entry.name.endswith(".py") else entry.name)
    for dynload in dynload_dirs:
        if dynload.is_dir():
            names.update(item.name.split(".", 1)[0] for item in dynload.iterdir())
    return names


# ---------------------------------------------------------------------------
# 最小依赖：pydantic / PyYAML 及其传递依赖
# ---------------------------------------------------------------------------


_DIST_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*)$")


def _read_metadata(dist_info: Path) -> tuple[str, str, list[tuple[str, str]]]:
    """读取 dist-info/METADATA 头部，返回 (规范化分发名, 版本, [(依赖名, 环境 marker)])。"""
    name = ""
    version = ""
    requires: list[tuple[str, str]] = []
    for line in (dist_info / "METADATA").read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            break  # 头部结束，其后是正文
        if line.startswith("Name:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("Version:"):
            version = line.split(":", 1)[1].strip()
        elif line.startswith("Requires-Dist:"):
            requirement, _, marker = line.split(":", 1)[1].strip().partition(";")
            match = _DIST_NAME_RE.match(requirement.strip())
            if match:
                requires.append((_normalize_dist_name(match.group(1)), marker.strip()))
    if not name:
        raise ProbeRuntimeError(f"无法读取分发名称：{dist_info / 'METADATA'}")
    return _normalize_dist_name(name), version, requires


def _index_distributions(site: Path) -> dict[str, tuple[Path, str, list[tuple[str, str]]]]:
    """索引 site-packages 中的全部分发：规范化名称 -> (dist-info 目录, 版本, 依赖声明)。"""
    index: dict[str, tuple[Path, str, list[tuple[str, str]]]] = {}
    for dist_info in sorted(site.glob("*.dist-info")):
        if not dist_info.is_dir():
            continue
        name, version, requires = _read_metadata(dist_info)
        if name in index:
            raise ProbeRuntimeError(f"site-packages 中存在同名分发 {name}：{site}")
        index[name] = (dist_info, version, requires)
    return index


def _record_paths(dist_info: Path) -> list[str]:
    """读取 dist-info/RECORD 中真实存在于 site-packages 内的文件路径（跳过字节码缓存与越界条目）。"""
    record = dist_info / "RECORD"
    if not record.is_file():
        raise ProbeRuntimeError(f"分发 {dist_info.name} 缺少 RECORD，无法可靠地处理：{record}")
    paths: list[str] = []
    for raw in record.read_text(encoding="utf-8", errors="replace").splitlines():
        rel = raw.split(",", 1)[0].strip()
        if not rel:
            continue
        parts = Path(rel).parts
        if rel.startswith(("/", "\\")) or ".." in parts or "__pycache__" in parts or rel.endswith((".pyc", ".pyo")):
            continue
        if (dist_info.parent / rel).is_file():
            paths.append(rel)
    return paths


def _allowed_dist_names() -> set[str]:
    return {_normalize_dist_name(name) for name in MINIMAL_DEPS + MINIMAL_DEPS_TRANSITIVE}


def _dependency_closure(site: Path, roots: tuple[str, ...]) -> list[str]:
    """从 pydantic / PyYAML 出发，沿 Requires-Dist 求最小依赖闭包；出现未登记或缺失的依赖时失败。"""
    index = _index_distributions(site)
    allowed = _allowed_dist_names()
    selected: list[str] = []
    seen: set[str] = set()
    queue = [_normalize_dist_name(name) for name in roots]
    while queue:
        name = queue.pop(0)
        if name in seen:
            continue
        seen.add(name)
        if name not in allowed:
            raise ProbeRuntimeError(
                f"{roots} 引入了未登记的传递依赖 `{name}`；请确认其必要性后加入 MINIMAL_DEPS_TRANSITIVE，再重新构建。"
            )
        if name not in index:
            raise ProbeRuntimeError(f"依赖来源缺少 `{name}`：{site}")
        selected.append(name)
        for dependency, marker in index[name][2]:
            if "extra" in marker:
                continue  # 可选 extra 不属于最小运行时
            queue.append(dependency)
    return sorted(selected)


def _copy_distributions(site: Path, target_site: Path, names: list[str]) -> None:
    """按 RECORD 逐文件离线复制依赖（含 dist-info 元数据）；RECORD 之外的任何文件（.pth、其它包）都不会被复制。"""
    index = _index_distributions(site)
    for name in names:
        dist_info = index[name][0]
        rel_paths = _record_paths(dist_info)
        if not rel_paths:
            raise ProbeRuntimeError(f"分发 {name} 在 RECORD 中没有任何可复制的文件：{dist_info}")
        for rel in rel_paths:
            dst = target_site / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(site / rel, dst)
    _clean_pycache(target_site)


def _clean_pycache(root: Path) -> None:
    for cache_dir in list(root.rglob("__pycache__")):
        shutil.rmtree(cache_dir, ignore_errors=True)


def _describe_installed_distributions(site: Path) -> list[dict]:
    """列出 site-packages 中的全部分发（名称 / 版本 / dist-info / 提供的顶层导入名），并拒绝任何最小依赖之外的分发。"""
    index = _index_distributions(site)
    unexpected = sorted(set(index) - _allowed_dist_names())
    if unexpected:
        raise ProbeRuntimeError(f"site-packages 含最小依赖之外的分发：{unexpected}（{site}）")
    described = []
    for name in sorted(index):
        dist_info, version, _requires = index[name]
        import_names = sorted(
            {Path(rel).parts[0] for rel in _record_paths(dist_info) if Path(rel).parts[0] != dist_info.name}
        )
        described.append(
            {"name": name, "version": version, "dist_info": dist_info.name, "import_names": import_names}
        )
    return described


def _parse_minimal_requirements(req_lock: Path) -> list[str]:
    """从 requirements.lock 中提取最小依赖及其传递依赖的精确锁定行，剔除 rich 等其余包。"""
    if not req_lock.is_file():
        raise ProbeRuntimeError(f"缺少 {req_lock}，无法确定最小依赖的锁定版本。")
    allowed = _allowed_dist_names()
    pins: dict[str, str] = {}
    for raw in req_lock.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name = _normalize_dist_name(re.split(r"[=<>!~;\s\[]", line, 1)[0])
        if name not in allowed:
            continue
        if "==" not in line:
            raise ProbeRuntimeError(f"{req_lock.name} 中的 `{line}` 未锁定精确版本。")
        pins[name] = line
    missing = sorted({_normalize_dist_name(name) for name in MINIMAL_DEPS} - set(pins))
    if missing:
        raise ProbeRuntimeError(f"{req_lock.name} 缺少最小依赖的锁定行：{missing}")
    return [pins[name] for name in sorted(pins)]


def _install_minimal_deps_online(uv: str, bundled_exe: Path) -> None:
    """按 requirements.lock 的锁定版本，用 uv 向内置解释器安装最小依赖（--no-deps：锁文件已含全部传递依赖）。"""
    pins = _parse_minimal_requirements(REPO_ROOT / "requirements.lock")
    _run([uv, "pip", "install", "--python", str(bundled_exe), "--break-system-packages", "--no-deps"] + pins)


def _python_tag_of(site: Path) -> str:
    """从 site-packages 路径（lib/python3.X/…）或邻近 pyvenv.cfg 推断其 Python major.minor；推断不出时返回空串。"""
    for part in reversed(site.parts):
        match = re.fullmatch(r"python(3\.\d+)", part)
        if match:
            return match.group(1)
    for idx in (1, 2):
        if len(site.parents) <= idx:
            continue
        config = site.parents[idx] / "pyvenv.cfg"
        if config.is_file():
            for line in config.read_text(encoding="utf-8", errors="replace").splitlines():
                key, _, value = line.partition("=")
                if key.strip().lower() == "version":
                    return ".".join(value.strip().split(".")[:2])
    return ""


def _plan_offline_deps(target_tag: str, deps_from: Path | None) -> Path:
    """定位与目标解释器 ABI 兼容（同一 major.minor）且含 pydantic / PyYAML 的本地 site-packages，作为离线依赖来源。"""
    if deps_from is not None:
        candidates = [deps_from.expanduser().resolve()]
    else:
        candidates = []
        for prefix in (REPO_ROOT / ".venv", Path(sys.prefix)):
            if prefix.is_dir():
                candidates.extend(_site_packages_dirs(prefix))
    reasons: list[str] = []
    for site in candidates:
        if not site.is_dir():
            reasons.append(f"{site}：目录不存在")
            continue
        site_tag = _python_tag_of(site)
        if site_tag and target_tag and site_tag != target_tag:
            # pydantic-core 等含编译扩展，只能加载到与构建时同一 major.minor 的解释器中
            reasons.append(f"{site}：对应 Python {site_tag}，与目标运行时 {target_tag} 不兼容")
            continue
        try:
            index = _index_distributions(site)
        except ProbeRuntimeError as exc:
            reasons.append(f"{site}：{exc}")
            continue
        missing = sorted(name for name in (_normalize_dist_name(item) for item in MINIMAL_DEPS) if name not in index)
        if missing:
            reasons.append(f"{site}：缺少 {missing}")
            continue
        note = f"（Python {site_tag}）" if site_tag else "（无法从路径判断 Python 版本，以最终验证为准）"
        print(f"离线依赖来源：{site}{note}", flush=True)
        return site
    raise ProbeRuntimeError(
        "未找到可用于离线复制 pydantic / PyYAML 的本地 site-packages：\n  "
        + "\n  ".join(reasons)
        + "\n可使用 --deps-from 显式指定来源目录，或去掉 --skip-python-download 改为 uv 安装。"
    )


def _install_minimal_deps(
    python_dir: Path,
    bundled_exe: Path,
    *,
    offline: bool,
    deps_site: Path | None,
    uv: str | None,
) -> tuple[list[dict], str]:
    """向内置运行时装入最小依赖：离线时从本地 site-packages 按 RECORD 复制，否则用 uv 按锁文件安装。"""
    sites = _site_packages_dirs(python_dir)
    if len(sites) != 1:
        raise ProbeRuntimeError(f"无法定位内置运行时的 site-packages：{python_dir}")
    target_site = sites[0]
    if offline:
        if deps_site is None:
            raise ProbeRuntimeError("离线模式需要依赖来源 site-packages，但未能确定。")
        _copy_distributions(deps_site, target_site, _dependency_closure(deps_site, MINIMAL_DEPS))
        deps_mode = "offline-copy"
    else:
        if uv is None:
            raise ProbeRuntimeError("在线安装最小依赖需要 uv 命令。")
        _install_minimal_deps_online(uv, bundled_exe)
        _clean_pycache(python_dir)
        deps_mode = "uv-pip-install"
    installed = _describe_installed_distributions(target_site)
    summary = ", ".join("{}=={}".format(item["name"], item["version"]) for item in installed)
    print(f"已装入最小依赖（{deps_mode}）：{summary}", flush=True)
    return installed, deps_mode


# ---------------------------------------------------------------------------
# 输出目录与 app/ 复制
# ---------------------------------------------------------------------------


def _remove_entry(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _is_our_build(out_dir: Path) -> bool:
    manifest_path = out_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return False
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8")).get("runtime") == RUNTIME_NAME
    except (OSError, ValueError):
        return False


def _resolve_output_dir(raw: Path) -> Path:
    out_dir = raw.expanduser().resolve()
    if out_dir == REPO_ROOT or REPO_ROOT.is_relative_to(out_dir):
        raise ProbeRuntimeError(f"输出目录不能是仓库根目录或其上级目录：{out_dir}")
    if out_dir.exists() and not out_dir.is_dir():
        raise ProbeRuntimeError(f"输出路径已存在且不是目录：{out_dir}")
    return out_dir


def _prepare_output_dir(out_dir: Path, *, force: bool) -> list[str]:
    """默认拒绝覆盖已有产物；--force 也只替换能确认归属（带本脚本 manifest）的 app/、python-runtime/、manifest.json。"""
    removed: list[str] = []
    if out_dir.is_dir():
        entries = sorted(path.name for path in out_dir.iterdir())
        owned = [name for name in entries if name in OWNED_ENTRY_NAMES]
        if owned and not force:
            raise ProbeRuntimeError(
                f"输出目录已包含构建产物 {owned}：{out_dir}\n"
                "如需替换请加 --force（仅覆盖 app/、python-runtime/、manifest.json，保留其它文件），"
                "或改用 --output-dir 指定新目录。"
            )
        if owned and not _is_our_build(out_dir):
            raise ProbeRuntimeError(
                f"输出目录已包含 {owned}，但没有本脚本生成的 {MANIFEST_NAME}，无法确认其归属，为避免误删已中止。\n"
                "请手动确认并清理该目录，或改用 --output-dir 指定新目录。"
            )
        for name in owned:
            _remove_entry(out_dir / name)
            removed.append(name)
        foreign = [name for name in entries if name not in OWNED_ENTRY_NAMES and name not in IGNORED_EXISTING_NAMES]
        if foreign:
            print(f"输出目录中的以下内容不属于本脚本，将保持不变：{foreign}", flush=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    return removed


def _copy_probe_app_bundle(selection: AppSelection, app_dir: Path) -> None:
    """按导入闭包逐文件复制（而非整目录拷贝），从机制上保证 web_demo / cases / tests / __pycache__ 等不可能混入。"""
    app_dir.mkdir(parents=True, exist_ok=True)
    for rel in selection.files:
        dst = app_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)


# ---------------------------------------------------------------------------
# 验证
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _dir_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file() and not item.is_symlink())


def _inventory(root: Path) -> dict[str, tuple]:
    found: dict[str, tuple] = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[rel] = ("symlink", os.readlink(path))
        elif path.is_file():
            stat = path.stat()
            found[rel] = (stat.st_size, stat.st_mtime_ns)
    return found


def _check_app_tree(app_dir: Path, expected_files: dict[str, str]) -> None:
    """app/ 顶层只允许 agentlens/，其内容必须与导入闭包清单完全一致，且不得出现任何被禁止的目录/模块名。"""
    if not app_dir.is_dir():
        raise ProbeRuntimeError(f"缺少探针应用目录：{app_dir}")
    unexpected_top = sorted(path.name for path in app_dir.iterdir() if path.name != "agentlens")
    if unexpected_top:
        banned = [name for name in unexpected_top if name in FORBIDDEN_REPO_ENTRIES]
        detail = f"，其中 {banned} 属于明确禁止打入的目录" if banned else ""
        raise ProbeRuntimeError(f"app/ 顶层出现 agentlens 之外的条目：{unexpected_top}{detail}")
    actual: set[str] = set()
    for path in app_dir.rglob("*"):
        if "__pycache__" in path.parts:
            continue  # 运行期可能生成的字节码缓存，不属于交付内容
        rel = path.relative_to(app_dir).as_posix()
        banned_dir = path.is_dir() and path.name in FORBIDDEN_REPO_ENTRIES
        banned_module = path.name in FORBIDDEN_MODULES or (path.suffix == ".py" and path.stem in FORBIDDEN_MODULES)
        if banned_dir or banned_module:
            raise ProbeRuntimeError(f"app/ 中出现被禁止的目录/模块：{rel}")
        if path.is_file():
            actual.add(rel)
    missing = sorted(set(expected_files) - actual)
    extra = sorted(actual - set(expected_files))
    if missing or extra:
        raise ProbeRuntimeError(f"app/ 内容与探针导入闭包清单不一致：缺失 {missing}，多出 {extra}")


def _check_site_packages(python_dir: Path) -> list[dict]:
    """内置 site-packages 只允许出现最小依赖：分发必须在白名单内，且每个顶层条目都必须来自这些分发的 RECORD。"""
    sites = _site_packages_dirs(python_dir)
    if len(sites) != 1:
        raise ProbeRuntimeError(f"无法定位内置运行时的 site-packages：{python_dir}")
    site = sites[0]
    described = _describe_installed_distributions(site)
    missing = sorted({_normalize_dist_name(name) for name in MINIMAL_DEPS} - {item["name"] for item in described})
    if missing:
        raise ProbeRuntimeError(f"内置运行时缺少最小依赖：{missing}")
    allowed_top = {name for item in described for name in item["import_names"]}
    allowed_top |= {item["dist_info"] for item in described}
    unexpected = sorted(
        path.name for path in site.iterdir() if path.name != "__pycache__" and path.name not in allowed_top
    )
    if unexpected:
        raise ProbeRuntimeError(f"内置运行时 site-packages 含最小依赖之外的条目：{unexpected}")
    return described


@contextlib.contextmanager
def _closed_loopback_port():
    """绑定一个不 listen 的 127.0.0.1 端口：连接立即被拒绝且不会被其它进程占用，使离线降级路径可确定性验证。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        yield "http://127.0.0.1:{}".format(sock.getsockname()[1])
    finally:
        sock.close()


def _seed_probe_home(probe_home: Path, server_url: str) -> dict:
    """在临时 home 中写入指向已关闭端口的配置与一条确定性策略快照，让 status 与 check 的离线降级路径被真实执行。"""
    fixture = {
        "server_url": server_url,
        "policy_id": "agentlens-probe-runtime-verify",
        "agent_id": "agentlens-probe-verify",
        "blocked_tool": "agentlens-probe-verify-blocked-tool",
        "allowed_tool": "agentlens-probe-verify-allowed-tool",
        "block_exit_code": HOOK_BLOCK_EXIT_CODE,
    }
    config = {
        "server_url": server_url,
        "token": "",
        "fail_mode": "local-cache",
        "sources": ["claude-code", "codex", "gemini-cli", "cursor"],
        "timeout_s": 1.0,
        "device_id": "agentlens-probe-runtime-verify",
        "actor_id": "",
        "label": "prepare_probe_runtime verify",
    }
    # 与 PolicyStore.export_deterministic_snapshot() 的输出结构保持一致
    snapshot = {
        "schema_version": "1",
        "generated_at": "2026-01-01T00:00:00Z",
        "policies": [
            {
                "id": fixture["policy_id"],
                "version": 1,
                "name": "prepare_probe_runtime verify policy",
                "enabled": True,
                "mode": "enforce",
                "severity": "high",
                "scope": {"agents": ["*"], "sources": ["proxy", "check", "hook", "probe", "redteam"]},
                "stages": ["pre_input", "pre_tool", "post_output"],
                "deterministic": {"tool_names": [fixture["blocked_tool"]]},
                "action": {"type": "refuse", "refusal_message": "blocked by prepare_probe_runtime verify policy"},
            }
        ],
    }
    probe_home.mkdir(parents=True, exist_ok=True)
    config_path = probe_home / "config.json"
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(config_path, 0o600)
    (probe_home / "snapshot.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return fixture


def _child_env(fake_home: Path, tmp_dir: Path, probe_home: Path) -> dict[str, str]:
    """构造最小化子进程环境：不继承任何 PYTHON* / AGENTLENS* / 代理变量，HOME 指向临时目录以远离真实的 ~/.agentlens-probe 与 ~/.claude。"""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "AGENTLENS_PROBE_HOME": str(probe_home),
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    if os.name == "nt":
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
            if key in os.environ:
                env[key] = os.environ[key]
        env["TEMP"] = str(tmp_dir)
        env["TMP"] = str(tmp_dir)
    else:
        env["TMPDIR"] = str(tmp_dir)
    return env


def _run_child(cmd: list[str], *, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            env=env,
            cwd=str(cwd),
            check=False,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=VERIFY_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProbeRuntimeError(f"子进程超时（>{VERIFY_TIMEOUT_S}s）：{' '.join(cmd[:5])}") from exc


def _parse_cli_json(proc: subprocess.CompletedProcess[str], label: str) -> dict:
    try:
        return json.loads(proc.stdout)
    except ValueError:
        message = proc.stderr.strip()[-1500:]
        raise ProbeRuntimeError(f"`{label}` 未输出合法 JSON（退出码 {proc.returncode}）：\n{message}") from None


def _verify_production_invocation(
    python_exe: Path,
    app_dir: Path,
    env: dict[str, str],
    cwd: Path,
    probe_home: Path,
    fixture: dict,
) -> dict:
    """以探针 App 的真实调用形态（PYTHONPATH=app + `-m agentlens.probe`）在仓库之外的临时目录运行探针子进程。"""
    env = dict(env)
    env["PYTHONPATH"] = str(app_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # 验证过程不得向产物写入字节码
    prefix = [str(python_exe), "-m", "agentlens.probe", "--home", str(probe_home)]
    check_args = prefix + ["check", "--agent", fixture["agent_id"], "--stage", "pre_tool", "--source", "hook"]
    runs = [
        ("status", prefix + ["status"]),
        ("check(应拦截)", check_args + ["--tool", fixture["blocked_tool"], "--args-json", "{}"]),
        ("check(应放行)", check_args + ["--tool", fixture["allowed_tool"], "--args-json", "{}"]),
    ]
    results = {}
    for label, args in runs:
        print("+ " + " ".join([str(python_exe)] + args[1:4] + ["<probe-home>"] + args[5:]), flush=True)
        proc = _run_child(args, env=env, cwd=cwd)
        results[label] = (proc.returncode, _parse_cli_json(proc, label))

    status_code, status = results["status"]
    if status_code != 0:
        raise ProbeRuntimeError(f"`status` 退出码为 {status_code}（期望 0）：{status}")
    if status.get("home") != os.path.realpath(str(probe_home)):
        raise ProbeRuntimeError(f"`status` 使用的不是验证用临时 home：{status.get('home')!r}")
    blocked_code, blocked = results["check(应拦截)"]
    if blocked_code != fixture["block_exit_code"] or blocked.get("decision") != "refuse":
        raise ProbeRuntimeError(
            f"离线降级 check 未按本地快照策略拦截：退出码 {blocked_code}（期望 {fixture['block_exit_code']}），输出 {blocked}"
        )
    allowed_code, allowed = results["check(应放行)"]
    if allowed_code != 0 or allowed.get("decision") != "allow":
        raise ProbeRuntimeError(f"未命中策略的 check 应放行（退出码 0 / decision=allow）：退出码 {allowed_code}，输出 {allowed}")
    return {
        "status_exit_code": status_code,
        "server_reachable": (status.get("server") or {}).get("reachable"),
        "offline_check_decision": blocked.get("decision"),
        "offline_check_exit_code": blocked_code,
    }


# 在 `<python> -I -B -c` 中执行：导入 app/ 内全部模块、运行探针 CLI 并审计 sys.modules，最后向 stdout 输出单个 JSON 对象。
# 参数经 sys.argv[1] 以 JSON 字符串传入（路径含空格也安全）。需兼容探针目标解释器（3.8+），故不使用新语法。
_ISOLATED_AUDIT_SCRIPT = r'''
"""由 scripts/prepare_probe_runtime.py 通过 `<python> -I -B -c` 注入执行（请勿直接运行）。"""
import contextlib
import importlib
import importlib.util
import io
import json
import os
import sys

PARAMS = json.loads(sys.argv[1])
FAILURES = []


def fail(message):
    FAILURES.append(message)


def real(path):
    return os.path.realpath(path)


def inside(path, root):
    path, root = real(path), real(root)
    return path == root or path.startswith(root + os.sep)


def run_cli(probe_cli, argv):
    """进程内调用探针 CLI（等价于 `python -m agentlens.probe <argv>`），返回 (退出码, stdout, stderr)。"""
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        try:
            code = probe_cli.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out_buf.getvalue(), err_buf.getvalue()


def parse_json(text, label):
    try:
        return json.loads(text)
    except ValueError:
        fail("%s 未输出合法 JSON: %r" % (label, text[:400]))
        return {}


def inventory(root):
    found = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            found[os.path.relpath(full, root)] = [os.path.getsize(full), os.path.getmtime(full)]
    return found


class BundleFinder(object):
    """优先从 app/ 解析 agentlens 及其子模块，避免宿主环境（如可编辑安装的 .pth finder）劫持导入来源。"""

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "agentlens" and not fullname.startswith("agentlens."):
            return None
        base = os.path.join(PARAMS["app_dir"], "agentlens", *fullname.split(".")[1:])
        if os.path.isfile(os.path.join(base, "__init__.py")):
            return importlib.util.spec_from_file_location(
                fullname, os.path.join(base, "__init__.py"), submodule_search_locations=[base]
            )
        if os.path.isfile(base + ".py"):
            return importlib.util.spec_from_file_location(fullname, base + ".py")
        return None


def run_probe(probe_cli, fixture, probe_home):
    """运行 status 与两次 check，返回摘要字典；所有不符合预期之处记入 FAILURES。"""
    home_args = ["--home", probe_home]
    code, out, err = run_cli(probe_cli, home_args + ["status"])
    status = parse_json(out, "status")
    if code != 0:
        fail("status 退出码为 %r（期望 0）: %r" % (code, err[:400]))
    for key in ("home", "config_exists", "local_snapshot", "server", "server_url"):
        if key not in status:
            fail("status 输出缺少字段 %s" % key)
    if status.get("home") != probe_home:
        fail("status 报告的 home 不是验证用临时目录: %r" % (status.get("home"),))
    if status.get("config_exists") is not True or status.get("server_url") != fixture["server_url"]:
        fail("status 未能读取临时 home 中的 config.json: %r" % (status,))
    snapshot_info = status.get("local_snapshot") or {}
    if snapshot_info.get("present") is not True or snapshot_info.get("policy_count") != 1:
        fail("status 未能读取临时 home 中的策略快照: %r" % (snapshot_info,))
    server = status.get("server") or {}
    if server.get("reachable") is not False:
        fail("server_url 指向已关闭的回环端口时 status 应报告 reachable=false: %r" % (server,))

    check_args = home_args + ["check", "--agent", fixture["agent_id"], "--stage", "pre_tool", "--source", "hook"]
    code, out, err = run_cli(probe_cli, check_args + ["--tool", fixture["blocked_tool"], "--args-json", "{}"])
    blocked = parse_json(out, "check(应拦截)")
    if code != fixture["block_exit_code"]:
        fail("命中策略的 check 退出码为 %r（期望 %s）: %r" % (code, fixture["block_exit_code"], err[:400]))
    if blocked.get("decision") != "refuse" or blocked.get("offline") is not True:
        fail("离线降级 check 未按本地快照策略拦截: %r" % (blocked,))
    matched_ids = [item.get("id") for item in blocked.get("matched_policies") or []]
    if matched_ids != [fixture["policy_id"]]:
        fail("离线降级 check 命中的策略不符: %r" % (matched_ids,))

    code, out, err = run_cli(probe_cli, check_args + ["--tool", fixture["allowed_tool"], "--args-json", "{}"])
    allowed = parse_json(out, "check(应放行)")
    if code != 0 or allowed.get("decision") != "allow":
        fail("未命中策略的 check 应放行（退出码 0 / decision=allow）: code=%r result=%r" % (code, allowed))
    return {"status_exit_code": 0, "server_reachable": server.get("reachable"), "offline_check_decision": blocked.get("decision")}


def audit_modules():
    """断言 sys.modules：不含 web_demo / rich，全部 agentlens 模块与（内置模式下）全部模块都来自输出目录，第三方仅最小依赖。"""
    app_dir, out_dir = PARAMS["app_dir"], PARAMS["out_dir"]
    bundled = PARAMS["bundled"]
    forbidden = PARAMS["forbidden_modules"]
    bad = sorted(name for name in sys.modules for item in forbidden if name == item or name.startswith(item + "."))
    if bad:
        fail("加载了被禁止的模块: %s" % (bad,))

    agentlens_loaded = []
    for name, mod in list(sys.modules.items()):
        if name == "agentlens" or name.startswith("agentlens."):
            agentlens_loaded.append(name)
            origin = getattr(mod, "__file__", None)
            if not origin or not inside(origin, app_dir):
                fail("agentlens 模块并非来自内置 app/: %s -> %s" % (name, origin))
    extra = sorted(set(agentlens_loaded) - set(PARAMS["bundled_modules"]))
    if extra:
        fail("加载了未随包分发的 agentlens 模块: %s" % (extra,))

    outside, third_party = [], set()
    for name, mod in sys.modules.items():
        origin = getattr(mod, "__file__", None)
        if not origin or origin.startswith("<"):
            continue
        if bundled and not inside(origin, out_dir):
            outside.append("%s -> %s" % (name, origin))
        if name not in BASELINE_LOADED and (os.sep + "site-packages" + os.sep) in real(origin):
            third_party.add(name.split(".")[0])
    if outside:
        fail("以下模块来自输出目录之外（运行时并非自包含）: %s" % (outside,))
    unexpected = sorted(third_party - set(PARAMS["third_party_allowlist"]))
    if unexpected:
        fail("加载了最小依赖之外的第三方模块: %s" % (unexpected,))
    missing = sorted(set(PARAMS["required_third_party"]) - third_party)
    if missing:
        fail("最小依赖未被实际加载: %s" % (missing,))

    if bundled:
        for name in PARAMS["forbidden_imports"]:
            try:
                spec = importlib.util.find_spec(name)
            except (ImportError, ValueError):
                spec = None
            if spec is not None:
                fail("被禁止的模块在运行时中仍可被导入: %s -> %s" % (name, getattr(spec, "origin", None)))
    return len(agentlens_loaded), sorted(third_party)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    app_dir = PARAMS["app_dir"]
    bundled = PARAMS["bundled"]
    probe_home = real(PARAMS["probe_home"])
    if not sys.flags.isolated:
        fail("解释器未处于 -I 隔离模式")
    if not sys.flags.dont_write_bytecode:
        fail("解释器未以 -B 禁用字节码写入")

    # 1. 内置模式下 sys.path 不得出现输出目录以外的仓库内路径（例如源码仓库 .venv 的 site-packages）
    if bundled:
        for entry in sys.path:
            target = real(entry or os.getcwd())
            if inside(target, PARAMS["repo_root"]) and not inside(target, PARAMS["out_dir"]):
                fail("sys.path 含仓库内非输出目录的路径: %s" % (entry,))

    app_before = inventory(app_dir)
    global BASELINE_LOADED
    BASELINE_LOADED = frozenset(sys.modules)
    sys.meta_path.insert(0, BundleFinder())
    sys.path.insert(0, app_dir)

    # 2. 逐个导入内置模块：证明导入闭包完整，每个文件都能在该解释器中独立加载
    for name in PARAMS["bundled_modules"]:
        try:
            importlib.import_module(name)
        except Exception as exc:
            fail("内置模块导入失败 %s: %r" % (name, exc))
    loaded_count, third_party = audit_modules()

    # 3. 运行探针 CLI
    try:
        from agentlens.probe import cli as probe_cli
    except Exception as exc:
        fail("无法导入 agentlens.probe.cli: %r" % (exc,))
        probe_cli = None
    summary = run_probe(probe_cli, PARAMS["fixture"], probe_home) if probe_cli is not None else {}
    loaded_count, third_party = audit_modules()

    # 4. 只读的 app/ 目录在运行期间不得被写入
    if inventory(app_dir) != app_before:
        fail("运行探针 CLI 期间向只读的 app/ 目录写入了文件")

    result = {
        "ok": not FAILURES,
        "failures": FAILURES,
        "python_version": sys.version.split()[0],
        "isolated": bool(sys.flags.isolated),
        "agentlens_modules_loaded": loaded_count,
        "third_party_loaded": third_party,
    }
    result.update(summary)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0 if not FAILURES else 1


raise SystemExit(main())
'''


def _run_isolated_audit(python_exe: Path, *, env: dict[str, str], cwd: Path, params: dict) -> dict:
    """以 `-I -B` 启动内置解释器做进程内审计（-I 会忽略 PYTHONPATH 与用户 site，只保留运行时自身的标准库与 site-packages）。"""
    cmd = [str(python_exe), "-I", "-B", "-X", "utf8", "-c", _ISOLATED_AUDIT_SCRIPT, json.dumps(params, ensure_ascii=False)]
    print(f"+ {python_exe} -I -B -c <isolated_probe_audit>", flush=True)
    proc = _run_child(cmd, env=env, cwd=cwd)
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        raise ProbeRuntimeError(
            f"隔离审计未返回 JSON（退出码 {proc.returncode}）：\n{proc.stderr.strip()[-2000:]}"
        ) from None
    if proc.returncode != 0 or not result.get("ok"):
        details = result.get("failures") or [f"退出码 {proc.returncode}", proc.stderr.strip()[-1500:]]
        raise ProbeRuntimeError("隔离验证失败：\n  " + "\n  ".join(str(item) for item in details))
    return result


def verify_probe_runtime(out_dir: Path, expected_files: dict[str, str], *, python_exe: Path | None = None) -> dict:
    """校验探针运行时产物，任何一项不满足都抛出 ProbeRuntimeError。

    「验证通过」的含义：
      1. 结构：app/ 与导入闭包清单逐文件一致，且不含 web_demo / cases / recordings / judgements / reviews / tests / docs / rich；
         内置 site-packages 只含 pydantic / PyYAML 及其白名单内的传递依赖；
      2. 自包含：以 `-I` 隔离模式运行时，所有被加载模块都来自输出目录本身（而非源码仓库、.venv 或用户 site-packages），
         sys.modules 中没有 web_demo / rich，且 rich / pygments 等根本不可导入；
      3. 可运行：在仓库之外的临时目录、临时 AGENTLENS_PROBE_HOME 下，`status` 以退出码 0 输出合法 JSON，
         `check` 在审计端不可达时按本地快照离线判定（命中策略退出码 2 / 未命中退出码 0），证明 pydantic 与 PyYAML 被真实加载并工作。
    未配置的探针（无 token、审计端不可达）本就是合法状态，因此不要求 server.reachable 为真，只要求离线降级行为正确。
    验证全程不会访问 127.0.0.1:8765、不会触碰真实的 ~/.agentlens-probe 与 ~/.claude，也不会修改输出目录。
    """
    out_dir = out_dir.resolve()
    app_dir, python_dir = out_dir / "app", out_dir / "python-runtime"
    bundled = python_dir.is_dir()

    # 1. 静态结构检查
    _check_app_tree(app_dir, expected_files)
    dists = _check_site_packages(python_dir) if bundled else []
    if python_exe is None:
        python_exe = _bundled_python_exe(python_dir) if bundled else Path(sys.executable)
    if not python_exe.is_file():
        raise ProbeRuntimeError(f"用于验证的 Python 可执行文件不存在：{python_exe}")
    bundled_modules = sorted(set(expected_files.values()))

    # 2/3. 运行时隔离与可运行性检查
    before = _inventory(out_dir)
    with tempfile.TemporaryDirectory(prefix="agentlens_probe_verify_") as tmp, _closed_loopback_port() as server_url:
        tmp_path = Path(tmp)
        fake_home, cwd = tmp_path / "home", tmp_path / "cwd"
        fake_home.mkdir()
        cwd.mkdir()
        probe_home = fake_home / "probe-home"
        fixture = _seed_probe_home(probe_home, server_url)
        env = _child_env(fake_home, tmp_path, probe_home)

        try:
            summary = _verify_production_invocation(python_exe, app_dir, env, cwd, probe_home, fixture)
            params = {
                "app_dir": str(app_dir),
                "out_dir": str(out_dir),
                "repo_root": str(REPO_ROOT),
                "probe_home": str(probe_home),
                "bundled": bundled,
                "fixture": fixture,
                "bundled_modules": bundled_modules,
                "forbidden_modules": list(FORBIDDEN_MODULES),
                "forbidden_imports": list(FORBIDDEN_IMPORTS),
                "third_party_allowlist": list(THIRD_PARTY_IMPORT_ALLOWLIST),
                "required_third_party": ["pydantic", "yaml"],
            }
            audit = _run_isolated_audit(python_exe, env=env, cwd=cwd, params=params)
        except ProbeRuntimeError as exc:
            if bundled:
                raise
            raise ProbeRuntimeError(
                f"{exc}\n提示：--app-only 模式使用运行本脚本的解释器执行验证，需要它已安装 pydantic 与 PyYAML"
                "（例如改用仓库 .venv 运行本脚本）。"
            ) from None
    if _inventory(out_dir) != before:
        raise ProbeRuntimeError("验证过程修改了输出目录（探针或验证本身向产物写入了文件）")

    try:
        shown_exe = python_exe.resolve().relative_to(out_dir).as_posix()
    except ValueError:
        shown_exe = python_exe.name  # app-only 模式下为宿主解释器，只记录文件名以免泄露构建机路径
    result = {
        "ok": True,
        "python_exe": shown_exe,
        "bundled_runtime": bundled,
        "python_version": audit.get("python_version"),
        "app_files": len(expected_files),
        "site_packages_distributions": [item["name"] for item in dists],
        "excluded_modules_absent": True,
        "production_invocation": summary,
        "isolated_audit": audit,
    }
    print("PROBE_RUNTIME_VERIFY_OK " + json.dumps(result, ensure_ascii=False), flush=True)
    return result


def _load_manifest_for_verify(out_dir: Path) -> dict:
    """读取 manifest 并逐文件核对 sha256，确保被校验的正是当初构建出来的内容。"""
    manifest_path = out_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ProbeRuntimeError(f"输出目录缺少 {MANIFEST_NAME}，不是由本脚本生成的完整构建产物：{out_dir}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ProbeRuntimeError(f"{manifest_path} 不是合法 JSON：{exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("runtime") != RUNTIME_NAME:
        raise ProbeRuntimeError(f"{manifest_path} 不是本脚本生成的清单（runtime != {RUNTIME_NAME!r}）")
    app_root = (out_dir / "app").resolve()
    problems: list[str] = []
    for entry in manifest.get("app_files", []):
        rel_str = str(entry.get("path") or "")
        rel_path = Path(rel_str)
        if not rel_str or rel_path.is_absolute() or ".." in rel_path.parts:
            problems.append(f"非法路径 {rel_str!r}")
            continue
        path = (app_root / rel_path).resolve()
        if app_root not in path.parents:
            problems.append(f"路径越界 {rel_str!r}")
            continue
        if not path.is_file():
            problems.append(f"缺失 {rel_str}")
        elif _sha256(path) != entry.get("sha256"):
            problems.append(f"内容已变更 {rel_str}")
    if problems:
        raise ProbeRuntimeError("构建产物与 manifest.json 不一致：\n  " + "\n  ".join(problems))
    return manifest


def _write_manifest(
    out_dir: Path,
    *,
    selection: AppSelection,
    python_mode: str,
    python_exe: Path | None,
    python_version: str | None,
    python_label: str | None,
    installed: list[dict],
    deps_mode: str,
    verified: bool,
    verify_summary: dict | None,
) -> dict:
    app_files = []
    for rel in selection.files:
        path = out_dir / "app" / rel
        app_files.append(
            {
                "path": rel,
                "module": selection.modules[rel],
                "bytes": path.stat().st_size,
                "sha256": _sha256(path),
                "imported_by": selection.imported_by.get(rel, []),
            }
        )
    manifest = {
        "runtime": RUNTIME_NAME,
        "manifest_version": 1,
        "python_mode": python_mode,
        "python_version": python_version,
        "python_source": python_label,
        "python_executable": python_exe.resolve().relative_to(out_dir).as_posix() if python_exe else None,
        "app_dir": "app",
        "entry_point": "python -m agentlens.probe（需将 app/ 加入 PYTHONPATH）",
        "app_files": app_files,
        "minimal_dependencies": installed,
        "deps_source": deps_mode,
        "third_party_import_allowlist": list(THIRD_PARTY_IMPORT_ALLOWLIST),
        "forbidden_modules": list(FORBIDDEN_MODULES),
        "excluded_repo_entries": list(FORBIDDEN_REPO_ENTRIES),
        "verified": verified,
        "verify": verify_summary,
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }
    (out_dir / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build(args: argparse.Namespace) -> None:
    out_dir = _resolve_output_dir(args.output_dir)
    offline = args.skip_python_download or args.deps_from is not None
    if args.app_only:
        print("模式：仅打包 app/（不含 python-runtime/）", flush=True)
    elif offline:
        print("模式：离线构建（不下载 Python；依赖从本地 site-packages 复制，不访问网络）", flush=True)
    else:
        print("模式：在线构建（uv 托管 Python + 按锁文件安装依赖，可能访问网络）", flush=True)

    # 先做全部廉价的前置检查（文件选择、解释器与依赖来源定位、第三方导入审计），再动输出目录
    selection = select_probe_app_files(REPO_ROOT)
    app_bytes = sum((REPO_ROOT / rel).stat().st_size for rel in selection.files)
    print(f"探针导入闭包：{len(selection.files)} 个文件，{app_bytes / 1024:.1f} KB", flush=True)
    source = _plan_runtime_source(args, offline=offline)
    deps_site: Path | None = None
    uv: str | None = None
    if source is None:
        # app-only：标准库取自运行本脚本的解释器（venv 下真正的标准库位于 sys.base_prefix，而非 sysconfig 的 venv 路径）
        stdlib_names = set(sys.builtin_module_names) | _runtime_stdlib_names(Path(sys.base_prefix).resolve())
    else:
        stdlib_names = set(source.builtin_modules) | _runtime_stdlib_names(source.root)
        if offline:
            deps_site = _plan_offline_deps(source.tag, args.deps_from)
        else:
            uv = _find_uv()
            if uv is None:
                raise ProbeRuntimeError(
                    "在线安装最小依赖需要 uv 命令。请安装 uv，或改用 --skip-python-download / --deps-from 离线模式。"
                )
    _check_third_party_imports(selection, stdlib_names)

    removed = _prepare_output_dir(out_dir, force=args.force)
    if removed:
        print(f"已移除上一次的构建产物：{removed}", flush=True)
    created: list[Path] = []
    try:
        app_dir = out_dir / "app"
        created.append(app_dir)
        _copy_probe_app_bundle(selection, app_dir)

        python_exe = None
        python_mode, python_version, python_label = "app-only", None, None
        installed: list[dict] = []
        deps_mode = "none"
        if source is not None:
            python_dir = out_dir / "python-runtime"
            created.append(python_dir)
            python_exe = _prepare_python_runtime(source, python_dir)
            installed, deps_mode = _install_minimal_deps(
                python_dir, python_exe, offline=offline, deps_site=deps_site, uv=uv
            )
            python_mode, python_version, python_label = source.mode, source.version, source.label

        verified, verify_summary = False, None
        if args.skip_verify:
            print("警告：已按 --skip-verify 跳过验证，manifest 将标记 verified=false。", file=sys.stderr, flush=True)
        else:
            verify_summary = verify_probe_runtime(out_dir, selection.modules, python_exe=python_exe)
            verified = True
        _write_manifest(
            out_dir,
            selection=selection,
            python_mode=python_mode,
            python_exe=python_exe,
            python_version=python_version,
            python_label=python_label,
            installed=installed,
            deps_mode=deps_mode,
            verified=verified,
            verify_summary=verify_summary,
        )
    except BaseException:
        for path in created:
            _remove_entry(path)
        names = ", ".join(path.name for path in created)
        print(f"构建未完成，已清理本次生成的产物：{names}", file=sys.stderr, flush=True)
        raise

    total_mb = _dir_bytes(out_dir) / (1024 * 1024)
    runtime_mb = _dir_bytes(out_dir / "python-runtime") / (1024 * 1024) if (out_dir / "python-runtime").is_dir() else 0.0
    print(
        f"探针运行时准备完成：{out_dir}（总计 {total_mb:.1f} MB，其中 python-runtime {runtime_mb:.1f} MB，"
        f"app/ {app_bytes / 1024:.1f} KB；验证{'已通过' if verified else '已跳过'}）",
        flush=True,
    )
    print("输出目录顶层条目：" + ", ".join(sorted(path.name for path in out_dir.iterdir())), flush=True)


def verify_existing_output(raw_out_dir: Path) -> None:
    out_dir = _resolve_output_dir(raw_out_dir)
    if not out_dir.is_dir():
        raise ProbeRuntimeError(f"输出目录不存在：{out_dir}")
    manifest = _load_manifest_for_verify(out_dir)
    expected = {str(entry["path"]): str(entry["module"]) for entry in manifest.get("app_files", [])}
    verify_probe_runtime(out_dir, expected)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="准备 AgentLens Probe 精简内置 Python 运行时（仅探针导入闭包 + pydantic / PyYAML）"
    )
    parser.add_argument(
        "--output-dir",
        "--out",
        dest="output_dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="输出目录（默认 probe-app/src-tauri/resources）",
    )
    parser.add_argument(
        "--python",
        dest="python_spec",
        default=PYTHON_SPEC,
        help="uv 托管 Python 版本请求（默认 3.10）",
    )
    parser.add_argument(
        "--use-current-python",
        action="store_true",
        help="复制当前解释器（venv 自动解析到 sys.base_prefix）作为内置运行时，不依赖 uv；仅接受可重定位的独立布局",
    )
    parser.add_argument(
        "--skip-python-download",
        action="store_true",
        help="完全离线：不下载 Python（复用已缓存的 uv 托管 Python），依赖包也从本地 site-packages 复制而不联网安装",
    )
    parser.add_argument(
        "--deps-from",
        type=Path,
        default=None,
        help="离线复制依赖的来源 site-packages 目录（默认自动发现：仓库 .venv → 当前解释器）；指定后强制离线复制",
    )
    parser.add_argument(
        "--app-only",
        action="store_true",
        help="仅打包 app/（不含 python-runtime/），用于快速校验文件选择；验证时使用运行本脚本的解释器",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="允许替换输出目录中已有的 app/、python-runtime/ 与 manifest.json（其它文件保持不变）",
    )
    parser.add_argument("--verify", action="store_true", help="构建后执行隔离验证（默认即执行，用于显式表达意图）")
    parser.add_argument("--skip-verify", action="store_true", help="构建后跳过隔离验证（产物 manifest 标记 verified=false）")
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="跳过构建，仅校验已有 --output-dir（manifest 完整性 + 运行时隔离验证）",
    )
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.verify and args.skip_verify:
        parser.error("--verify 与 --skip-verify 不能同时使用")
    if args.use_current_python and args.python_spec != PYTHON_SPEC:
        parser.error("--python 与 --use-current-python 不能同时使用")
    app_only_conflicts = [
        flag
        for flag, enabled in (
            ("--use-current-python", args.use_current_python),
            ("--python", args.python_spec != PYTHON_SPEC),
            ("--skip-python-download", args.skip_python_download),
            ("--deps-from", args.deps_from is not None),
        )
        if enabled
    ]
    if args.app_only and app_only_conflicts:
        parser.error("--app-only 不能与 " + "、".join(app_only_conflicts) + " 同时使用")
    if args.verify_only:
        verify_only_conflicts = [
            flag
            for flag, enabled in (
                ("--use-current-python", args.use_current_python),
                ("--skip-python-download", args.skip_python_download),
                ("--deps-from", args.deps_from is not None),
                ("--app-only", args.app_only),
                ("--force", args.force),
                ("--skip-verify", args.skip_verify),
            )
            if enabled
        ]
        if verify_only_conflicts:
            parser.error("--verify-only 不能与 " + "、".join(verify_only_conflicts) + " 同时使用")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = _build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)
    try:
        if args.verify_only:
            verify_existing_output(args.output_dir)
        else:
            build(args)
    except ProbeRuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr, flush=True)
        return 1
    except subprocess.CalledProcessError as exc:
        command = " ".join(str(part) for part in exc.cmd)
        print(f"错误：命令执行失败（退出码 {exc.returncode}）：{command}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
