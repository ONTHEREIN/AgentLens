"""为 Tauri 桌面端组装跨平台内置 Python 运行时、应用代码与精简演示种子数据。

在 macOS 与 Windows 上均直接运行：
    python scripts/prepare_desktop_runtime.py

产出目录：desktop/src-tauri/resources/
  ├── python/   # uv 管理的 python-build-standalone 精简运行时 + requirements.lock 依赖
  ├── app/      # agentlens/ + web_demo/ + fixtures/ + examples/ + docs/缺陷清单.md
  └── seed/     # cases/ + recordings/ + judgements/ + reviews/ + agents/ + 离线回放生成的基线 results/
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = REPO_ROOT / "desktop" / "src-tauri" / "resources"
PYTHON_SPEC = "3.10"

# 从内置 Python 标准库中裁掉的非必要目录（保留 sqlite3 / ssl / http / unittest 等核心库）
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

# 离线回放生成的内置演示基线（零联网、零 API 消耗、不依赖外部仓库，在 macOS/Windows CI 上完全可复现）
SEED_REPLAY_JOBS: tuple[tuple[str, str, bool], ...] = (
    ("cases/library", "library", True),
    ("cases/dsh", "dsh", True),
    ("cases", "campus_copilot", False),
)


def _run(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(cmd)}", flush=True)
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


def _find_uv() -> str:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("未找到 uv 命令，请先安装 uv（https://docs.astral.sh/uv/）")
    return uv


def _bundled_python_exe(python_dir: Path) -> Path:
    if os.name == "nt":
        return python_dir / "python.exe"
    for candidate in (python_dir / "bin" / "python3", python_dir / "bin" / "python"):
        if candidate.exists():
            return candidate
    return python_dir / "bin" / "python3"


def _install_standalone_python(uv: str, python_dir: Path, python_spec: str = PYTHON_SPEC) -> Path:
    """用 uv 定位或安装托管的 python-build-standalone 并复制到目标目录。"""
    # 清除 VIRTUAL_ENV 并加 --no-project，防止 Windows 下 uv python find 误命中当前 .venv\Scripts\python.exe
    uv_env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    find_cmd = [uv, "python", "find", python_spec, "--managed-python", "--no-project"]
    probe = subprocess.run(
        find_cmd,
        env=uv_env,
        check=False,
        text=True,
        capture_output=True,
    )
    if probe.returncode == 0 and probe.stdout.strip():
        exe_path = Path(probe.stdout.strip()).resolve()
    else:
        _run([uv, "python", "install", python_spec, "--managed-python"], env=uv_env)
        proc = subprocess.run(
            find_cmd,
            env=uv_env,
            check=True,
            text=True,
            capture_output=True,
        )
        exe_path = Path(proc.stdout.strip()).resolve()
    if not exe_path.is_file():
        raise RuntimeError(f"uv 返回的 Python 路径不存在：{exe_path}")

    # 通过目标解释器自身的 sys.base_prefix 解析真实的 standalone Python 根目录
    # （即使 uv python find 命中了 .venv 的 trampoline，sys.base_prefix 仍指向真实的 python-build-standalone 目录）
    base_prefix_proc = subprocess.run(
        [str(exe_path), "-c", "import sys; print(sys.base_prefix)"],
        env=uv_env,
        check=True,
        text=True,
        capture_output=True,
    )
    src_root = Path(base_prefix_proc.stdout.strip()).resolve()
    if os.name == "nt":
        if not (src_root / "Lib").is_dir() or not list(src_root.glob("python3*.dll")):
            raise RuntimeError(
                f"定位到的 Windows Python 并非完整 standalone 目录（缺少 Lib/ 或 python3*.dll）：{src_root}"
            )
    else:
        if not list((src_root / "lib").glob("python3.*")):
            raise RuntimeError(f"定位到的 POSIX Python 并非完整 standalone 目录（缺少 lib/python3.*）：{src_root}")
    print(f"复制 python-build-standalone: {src_root} -> {python_dir}", flush=True)
    shutil.copytree(src_root, python_dir, symlinks=True, ignore=_ignore_junk)

    # 裁剪非必要标准库与头文件目录以减小安装包体积
    lib_roots = [python_dir / "Lib"] if os.name == "nt" else list((python_dir / "lib").glob("python3.*"))
    for lib_root in lib_roots:
        if not lib_root.is_dir():
            continue
        for prune in STDLIB_PRUNE_DIRS:
            target = lib_root / prune
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
    for extra in ("include", "share"):
        target = python_dir / extra
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)

    bundled_exe = _bundled_python_exe(python_dir)
    if not bundled_exe.exists():
        raise RuntimeError(f"内置 Python 可执行文件缺失：{bundled_exe}")

    # 安装锁定依赖到内置 Python 运行时（已复制到独立的 resources/python 目录，安全使用 --break-system-packages）
    req_lock = REPO_ROOT / "requirements.lock"
    _run([
        uv,
        "pip",
        "install",
        "--python",
        str(bundled_exe),
        "--break-system-packages",
        "--no-deps",
        "-r",
        str(req_lock),
    ])

    # 清理安装依赖产生的 __pycache__
    for cache_dir in list(python_dir.rglob("__pycache__")):
        shutil.rmtree(cache_dir, ignore_errors=True)

    return bundled_exe


def _copy_app_bundle(app_dir: Path) -> None:
    app_dir.mkdir(parents=True, exist_ok=True)
    for rel in ("agentlens", "web_demo", "fixtures", "examples"):
        src = REPO_ROOT / rel
        if src.is_dir():
            shutil.copytree(src, app_dir / rel, ignore=_ignore_junk)

    defects_src = REPO_ROOT / "docs" / "缺陷清单.md"
    if defects_src.is_file():
        dst = app_dir / "docs" / "缺陷清单.md"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(defects_src, dst)


def _build_seed_bundle(bundled_python: Path, app_dir: Path, seed_dir: Path, *, skip_replay: bool = False) -> None:
    seed_dir.mkdir(parents=True, exist_ok=True)
    for rel in ("cases", "recordings", "judgements", "reviews", "agents"):
        src = REPO_ROOT / rel
        if not src.is_dir():
            continue

        def _ignore_seed(cur: str, names: list[str]) -> set[str]:
            ignored = _ignore_junk(cur, names)
            if Path(cur).name == "judgements" and "local" in names:
                ignored.add("local")
            return ignored

        shutil.copytree(src, seed_dir / rel, ignore=_ignore_seed)

    (seed_dir / "results").mkdir(parents=True, exist_ok=True)

    if not skip_replay:
        env = dict(os.environ)
        env["AGENTLENS_BUNDLE_DIR"] = str(app_dir)
        env["AGENTLENS_DATA_DIR"] = str(seed_dir)
        env["PYTHONPATH"] = str(app_dir)
        env["PYTHONUTF8"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        for cases_rel, adapter, use_llm_judge in SEED_REPLAY_JOBS:
            cases_path = seed_dir / cases_rel
            if not cases_path.exists():
                continue
            cmd = [
                str(bundled_python),
                "-m",
                "agentlens",
                "run",
                str(cases_path),
                "--adapter",
                adapter,
                "--name",
                "baseline",
                "--out",
                str(seed_dir / "results"),
            ]
            if use_llm_judge:
                cmd.append("--llm-judge")
            _run(cmd, env=env, cwd=app_dir)

    manifest = {
        "seed_version": datetime.now(timezone.utc).strftime("%Y.%m.%d"),
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }
    (seed_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _smoke_test(bundled_python: Path, app_dir: Path, python_dir: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env["PYTHONPATH"] = str(app_dir)
    env["AGENTLENS_BUNDLE_DIR"] = str(app_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    _run(
        [
            str(bundled_python),
            "-c",
            (
                "import sys; from pathlib import Path; "
                "import sqlite3, ssl, http.server, pydantic, yaml, rich, agentlens; "
                "from agentlens.paths import BUNDLE_DIR; "
                f"expected = Path({str(python_dir.resolve())!r}).resolve(); "
                "actual = Path(sys.base_prefix).resolve(); "
                "assert actual == expected, f'非独立 Python 运行时: base_prefix={actual} != {expected}'; "
                "print('RUNTIME_SMOKE_OK', BUNDLE_DIR, actual)"
            ),
        ],
        env=env,
        cwd=app_dir,
    )


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="准备 AgentLens 桌面端内置 Python 运行时与演示种子")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="输出 resources 目录")
    parser.add_argument("--python", dest="python_spec", default=PYTHON_SPEC, help="uv 托管 Python 版本（默认 3.10）")
    parser.add_argument("--skip-replay", action="store_true", help="跳过离线回放基线生成（仅调试打包结构时使用）")
    args = parser.parse_args(argv)

    out_dir = args.out.resolve()
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    uv = _find_uv()
    python_dir = out_dir / "python"
    app_dir = out_dir / "app"
    seed_dir = out_dir / "seed"

    bundled_python = _install_standalone_python(uv, python_dir, python_spec=args.python_spec)
    _copy_app_bundle(app_dir)
    _smoke_test(bundled_python, app_dir, python_dir)
    _build_seed_bundle(bundled_python, app_dir, seed_dir, skip_replay=args.skip_replay)

    total_mb = sum(f.stat().st_size for f in out_dir.rglob("*") if f.is_file()) / (1024 * 1024)
    print(f"桌面端资源准备完成：{out_dir}（总计 {total_mb:.1f} MB）", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
