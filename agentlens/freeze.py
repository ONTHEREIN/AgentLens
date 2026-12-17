"""录制树冻结与指纹校验：供冻结回放（LibraryAdapter）与打包预检（pack_submission）共用。

规格要点：
- §4.1 未跟踪文件检查：除目录内未登记在 .frozen 清单中的文件外，支持检查 git 未跟踪文件；
- §4.2 冻结失败诊断：校验失败时写出结构化诊断 JSON（默认 results/freeze-check.failed.json）；
- §6 两棵树 manifest：同时登记 recordings 与 cases 两棵目录树的文件 sha256 与整树指纹。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

FROZEN_FILENAME = ".frozen"
DIAGNOSTIC_FILENAME = "freeze-check.failed.json"
IGNORED_FILES = frozenset({FROZEN_FILENAME, ".DS_Store"})


class FrozenError(RuntimeError):
    """冻结基线校验失败：携带诊断信息与落盘路径，供调用方直接中止并指向现场。"""

    def __init__(
        self,
        message: str,
        *,
        diagnostic: dict[str, Any] | None = None,
        diagnostic_path: Path | None = None,
    ) -> None:
        self.diagnostic = diagnostic or {}
        self.diagnostic_path = diagnostic_path
        super().__init__(message)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_ignored(rel_path: Path) -> bool:
    if rel_path.name in IGNORED_FILES or rel_path.suffix in {".pyc", ".pyo"}:
        return True
    return "__pycache__" in rel_path.parts


def _scan_tree(root: Path) -> dict[str, str]:
    """扫描目录下全部受检文件，返回按 POSIX 相对路径排序的 {rel_path: sha256}。"""
    files: dict[str, str] = {}
    if not root.is_dir():
        return files
    candidates: list[tuple[str, Path]] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if _is_ignored(rel):
            continue
        candidates.append((rel.as_posix(), path))
    for rel_posix, path in sorted(candidates, key=lambda item: item[0]):
        files[rel_posix] = sha256_file(path)
    return files


def compute_tree_sha256(files: dict[str, str]) -> str:
    """整树指纹：按相对路径排序拼 `<sha256>  <relpath>\\n` 后再取 sha256。"""
    blob = "".join(f"{files[rel]}  {rel}\n" for rel in sorted(files))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _display_root(path: Path, repo_root: Path | None) -> str:
    resolved = path.resolve()
    if repo_root is not None:
        try:
            return resolved.relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            pass
    return str(resolved)


def tree_manifest(root: Path, *, repo_root: Path | None = None) -> dict[str, Any]:
    files = _scan_tree(root)
    return {
        "root": _display_root(root, repo_root),
        "tree_sha256": compute_tree_sha256(files),
        "files": files,
    }


def _git_binary() -> str | None:
    cmd = shutil.which("git")
    clt = "/Library/Developer/CommandLineTools/usr/bin/git"
    if cmd:
        probe = subprocess.run([cmd, "--version"], capture_output=True, text=True)
        if probe.returncode == 0:
            return cmd
    if Path(clt).is_file():
        return clt
    return cmd


def find_git_untracked(paths: list[Path], repo_root: Path) -> list[str]:
    """§4.1 检查给定目录在 git 中是否存在未跟踪文件（跳过非 git 目录）。"""
    if not (repo_root / ".git").exists():
        return []
    git = _git_binary()
    if not git:
        return []
    rels: list[str] = []
    root_resolved = repo_root.resolve()
    for p in paths:
        try:
            rels.append(p.resolve().relative_to(root_resolved).as_posix())
        except ValueError:
            continue
    if not rels:
        return []
    proc = subprocess.run(
        [git, "-C", str(repo_root), "ls-files", "--others", "--exclude-standard", "--", *rels],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for line in proc.stdout.splitlines():
        rel = line.strip()
        if not rel or Path(rel).name in IGNORED_FILES:
            continue
        out.append(rel)
    return sorted(out)


def build_frozen_manifest(
    recordings_dir: Path,
    *,
    cases_dir: Path | None = None,
    repo_root: Path | None = None,
    check_git_untracked: bool = False,
) -> dict[str, Any]:
    """构造 .frozen 清单；传入 cases_dir 时写入 recordings + cases 两棵树 manifest。"""
    rec_root = recordings_dir.resolve()
    if not rec_root.is_dir():
        raise FrozenError(f"录制目录不存在：{rec_root}")
    check_paths = [rec_root]
    if cases_dir is not None:
        cases_root = cases_dir.resolve()
        if not cases_root.is_dir():
            raise FrozenError(f"用例目录不存在：{cases_root}")
        check_paths.append(cases_root)
    else:
        cases_root = None

    if check_git_untracked and repo_root is not None:
        git_untracked = find_git_untracked(check_paths, repo_root)
        if git_untracked:
            raise FrozenError(
                "冻结前发现 git 未跟踪文件（§4.1）：" + "、".join(git_untracked),
                diagnostic={"status": "failed", "git_untracked": git_untracked},
            )

    rec_tree = tree_manifest(rec_root, repo_root=repo_root)
    trees: dict[str, Any] = {"recordings": rec_tree}
    if cases_root is not None:
        trees["cases"] = tree_manifest(cases_root, repo_root=repo_root)

    return {
        "version": 1,
        "frozen_at": _now(),
        "tree_sha256": rec_tree["tree_sha256"],
        "files": rec_tree["files"],
        "trees": trees,
    }


def write_frozen_manifest(
    recordings_dir: Path,
    *,
    cases_dir: Path | None = None,
    repo_root: Path | None = None,
    check_git_untracked: bool = False,
) -> Path:
    """生成并写入 <recordings_dir>/.frozen。"""
    manifest = build_frozen_manifest(
        recordings_dir,
        cases_dir=cases_dir,
        repo_root=repo_root,
        check_git_untracked=check_git_untracked,
    )
    path = Path(recordings_dir) / FROZEN_FILENAME
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _diff_tree(root: Path, expected_tree: dict[str, Any]) -> dict[str, Any]:
    expected_files = expected_tree.get("files")
    expected_sha = expected_tree.get("tree_sha256")
    if not isinstance(expected_files, dict) or not isinstance(expected_sha, str) or not expected_sha:
        return {
            "ok": False,
            "root": str(root),
            "error": "manifest 缺少 files 或 tree_sha256",
            "expected_tree_sha256": expected_sha,
            "actual_tree_sha256": None,
            "missing": [],
            "modified": [],
            "untracked": [],
        }

    actual_files = _scan_tree(root)
    actual_sha = compute_tree_sha256(actual_files)
    missing = sorted(rel for rel in expected_files if rel not in actual_files)
    untracked = sorted(rel for rel in actual_files if rel not in expected_files)
    modified = [
        {"file": rel, "expected": expected_files[rel], "actual": actual_files[rel]}
        for rel in sorted(expected_files)
        if rel in actual_files and actual_files[rel] != expected_files[rel]
    ]
    declared_sha = compute_tree_sha256({str(k): str(v) for k, v in expected_files.items()})
    hash_mismatch = (expected_sha != actual_sha) or (expected_sha != declared_sha)
    ok = not missing and not untracked and not modified and not hash_mismatch
    return {
        "ok": ok,
        "root": str(root),
        "expected_tree_sha256": expected_sha,
        "actual_tree_sha256": actual_sha,
        "missing": missing,
        "modified": modified,
        "untracked": untracked,
        "hash_mismatch": hash_mismatch,
    }


def _resolve_tree_root(
    name: str,
    spec: dict[str, Any],
    *,
    recordings_dir: Path,
    cases_dir: Path | None,
    repo_root: Path | None,
) -> Path:
    if name == "recordings":
        return recordings_dir
    if name == "cases" and cases_dir is not None:
        return cases_dir
    raw = spec.get("root")
    if isinstance(raw, str) and raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
        if repo_root is not None:
            return (repo_root / candidate).resolve()
        return candidate.resolve()
    return recordings_dir


def _emit_diagnostic(diagnostic: dict[str, Any], diagnostic_path: Path | None) -> Path | None:
    if diagnostic_path is None:
        return None
    diagnostic_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = diagnostic_path.with_name(diagnostic_path.name + ".tmp")
    tmp.write_text(json.dumps(diagnostic, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, diagnostic_path)
    return diagnostic_path


def verify_frozen(
    recordings_dir: Path,
    *,
    cases_dir: Path | None = None,
    repo_root: Path | None = None,
    require_frozen: bool = True,
    diagnostic_path: Path | None = None,
    check_git_untracked: bool = False,
) -> dict[str, Any] | None:
    """校验 .frozen 指纹、§4.1 未跟踪文件与 §6 两棵树 manifest；失败写 §4.2 诊断并抛 FrozenError。

    frozen 回放与 scripts/pack_submission.py 共用这一函数。
    当目录未冻结（无 .frozen）且 require_frozen=False 时返回 None。
    """
    rec_root = Path(recordings_dir).resolve()
    frozen_path = rec_root / FROZEN_FILENAME

    def fail(reason: str, **extra: Any) -> FrozenError:
        diag: dict[str, Any] = {
            "status": "failed",
            "checked_at": _now(),
            "recordings_dir": str(rec_root),
            "frozen_file": str(frozen_path),
            "reason": reason,
            **extra,
        }
        written = _emit_diagnostic(diag, diagnostic_path)
        suffix = f"（诊断已写入 {written}）" if written is not None else ""
        return FrozenError(f"{reason}{suffix}", diagnostic=diag, diagnostic_path=written)

    if not frozen_path.is_file():
        if not require_frozen:
            return None
        raise fail(f"缺少冻结清单：{frozen_path}")

    try:
        manifest = json.loads(frozen_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise fail(f"冻结清单无法解析：{frozen_path}（{exc}）") from exc

    if not isinstance(manifest, dict):
        raise fail(f"冻结清单格式非法：{frozen_path} 顶层必须是 JSON 对象")

    trees_spec = manifest.get("trees")
    if isinstance(trees_spec, dict) and trees_spec:
        trees_to_check = dict(trees_spec)
    else:
        trees_to_check = {
            "recordings": {
                "root": _display_root(rec_root, repo_root),
                "tree_sha256": manifest.get("tree_sha256"),
                "files": manifest.get("files"),
            }
        }

    # 若顶层同时写了 files/tree_sha256 与 trees.recordings，必须一致，防止只篡改一侧
    if "recordings" in trees_to_check and "files" in manifest and "tree_sha256" in manifest:
        rec_spec = trees_to_check["recordings"]
        if (
            rec_spec.get("tree_sha256") != manifest.get("tree_sha256")
            or rec_spec.get("files") != manifest.get("files")
        ):
            raise fail("冻结清单自相矛盾：顶层 files/tree_sha256 与 trees.recordings 不一致")

    if cases_dir is not None and "cases" not in trees_to_check:
        raise fail("冻结清单缺少 cases 树 manifest（§6 两棵树校验）")

    tree_results: dict[str, Any] = {}
    checked_roots: list[Path] = []
    problems: list[str] = []

    for name, spec in trees_to_check.items():
        if not isinstance(spec, dict):
            problems.append(f"{name} 树 manifest 非法")
            continue
        target_root = _resolve_tree_root(
            name, spec, recordings_dir=rec_root, cases_dir=cases_dir, repo_root=repo_root,
        )
        checked_roots.append(target_root)
        res = _diff_tree(target_root, spec)
        tree_results[name] = res
        if not res["ok"]:
            parts = []
            if res.get("error"):
                parts.append(res["error"])
            if res["missing"]:
                parts.append(f"缺失 {res['missing']}")
            if res["modified"]:
                parts.append(f"内容变化 {[m['file'] for m in res['modified']]}")
            if res["untracked"]:
                parts.append(f"未跟踪文件 {res['untracked']}")
            if res.get("hash_mismatch") and not parts:
                parts.append(f"整树指纹不符（期望 {res['expected_tree_sha256']}，实际 {res['actual_tree_sha256']}）")
            problems.append(f"{name}: " + "；".join(parts))

    git_untracked: list[str] = []
    if check_git_untracked and repo_root is not None:
        git_untracked = find_git_untracked(checked_roots, repo_root)
        if git_untracked:
            problems.append(f"git 未跟踪文件 {git_untracked}")

    rec_res = tree_results.get("recordings") or {}
    if problems:
        raise fail(
            "冻结指纹校验失败：" + " | ".join(problems),
            expected_tree_sha256=rec_res.get("expected_tree_sha256"),
            actual_tree_sha256=rec_res.get("actual_tree_sha256"),
            missing=rec_res.get("missing", []),
            modified=rec_res.get("modified", []),
            untracked=rec_res.get("untracked", []),
            git_untracked=git_untracked,
            trees=tree_results,
        )

    return {
        "status": "ok",
        "frozen_file": str(frozen_path),
        "tree_sha256": rec_res.get("actual_tree_sha256"),
        "trees": {name: res["actual_tree_sha256"] for name, res in tree_results.items()},
    }
