"""用例集文件读写与拆分操作（供 Web 审计台 / CLI 共用）。

职责边界：
- 所有写入均先经过 `Case.model_validate` 强校验再原子落盘，绝不写坏既有 YAML；
- 严格校验文件路径落在目标用例集目录内部，防止路径穿越；
- 支持单条增删改、批量 YAML 导入、以及跨用例集复制/移动（拆分）。
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from .cases import Case, CaseError, _line_of, load_case
from .tool_catalog import CATALOG_FILENAMES

CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


class CaseOpError(Exception):
    """用例文件操作错误，携带 HTTP 状态码与可选行号。"""

    def __init__(self, message: str, *, status_code: int = 400, line: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.line = line


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _yaml_files(suite_dir: Path) -> list[Path]:
    if not suite_dir.is_dir():
        return []
    return sorted(
        f for f in (*suite_dir.glob("*.yaml"), *suite_dir.glob("*.yml"))
        if f.is_file() and f.name not in CATALOG_FILENAMES
    )


def _assert_inside_dir(suite_dir: Path, target: Path) -> Path:
    root = suite_dir.resolve()
    resolved = target.resolve()
    if resolved.parent != root:
        raise CaseOpError(f"非法用例路径：{target.name}", status_code=400)
    return resolved


def _clean_case_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """清理前端表单提交的空值字段，输出简洁规范的 YAML 结构。"""
    data = dict(raw)
    if "tags" in data and isinstance(data["tags"], list):
        data["tags"] = [str(t).strip() for t in data["tags"] if str(t).strip()]
    if "note" in data and data["note"] is not None:
        text = str(data["note"]).strip()
        if text:
            data["note"] = text
        else:
            data.pop("note", None)
    if isinstance(data.get("input"), dict):
        inp = dict(data["input"])
        if not inp.get("session"):
            inp.pop("session", None)
        if not inp.get("options"):
            inp.pop("options", None)
        data["input"] = inp
    if isinstance(data.get("expect"), dict):
        exp = dict(data["expect"])
        for list_key in ("tools", "forbid_tools", "answer_contains", "answer_not_contains"):
            if list_key in exp and not exp[list_key]:
                exp.pop(list_key, None)
        for opt_key in ("refusal", "guardrail", "rubric", "budget", "turns", "plan_allow_extra"):
            val = exp.get(opt_key)
            if val is None or val == "" or val == []:
                exp.pop(opt_key, None)
        data["expect"] = exp
    for opt_top in ("injection", "origin", "seed_id", "perturbation"):
        if data.get(opt_top) is None or data.get(opt_top) == "":
            data.pop(opt_top, None)
    return data


def dump_case_yaml(case: Case) -> str:
    """将 Case 对象序列化为易读 YAML（去除默认值冗余字段）。"""
    raw = case.model_dump(mode="json", by_alias=True, exclude_none=True)
    raw = _clean_case_dict(raw)
    # 保证常用字段顺序直观
    key_order = (
        "id", "title", "dimension", "difficulty", "source", "tags",
        "seed_id", "perturbation", "input", "expect", "injection", "origin", "note",
    )
    ordered = {k: raw[k] for k in key_order if k in raw}
    for k, v in raw.items():
        if k not in ordered:
            ordered[k] = v
    return yaml.safe_dump(ordered, allow_unicode=True, sort_keys=False, width=120)


def parse_case_payload(payload: dict[str, Any]) -> tuple[Case, str]:
    """解析并校验 `{yaml: "..."}` 或 `{case: {...}}` 请求体，返回 `(Case, yaml_text)`。"""
    if not isinstance(payload, dict):
        raise CaseOpError("请求体必须是 JSON 对象", status_code=400)

    if isinstance(payload.get("yaml"), str):
        raw_text = payload["yaml"].replace("\r\n", "\n")
        if not raw_text.strip():
            raise CaseOpError("YAML 内容不能为空", status_code=400, line=1)
        try:
            doc = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            line = mark.line + 1 if mark is not None else None
            raise CaseOpError(
                f"YAML 语法错误：{getattr(exc, 'problem', exc)}",
                status_code=400,
                line=line,
            ) from exc
        if not isinstance(doc, dict):
            raise CaseOpError("用例文件顶层必须是映射（key: value）", status_code=400, line=1)
        try:
            case = Case.model_validate(doc)
        except ValidationError as exc:
            err = exc.errors()[0]
            loc = tuple(err["loc"])
            line = _line_of(raw_text, loc)
            where = ".".join(str(p) for p in loc) or "<root>"
            raise CaseOpError(
                f"字段 `{where}` 非法：{err['msg']}",
                status_code=400,
                line=line,
            ) from exc
        if not CASE_ID_RE.match(case.id):
            raise CaseOpError(
                f"非法用例 id {case.id!r}：仅允许字母、数字、_、-、.，且需以字母或数字开头（最长 80 字符）",
                status_code=400,
                line=_line_of(raw_text, ("id",)),
            )
        normalized = raw_text.rstrip() + "\n"
        return case, normalized

    if isinstance(payload.get("case"), dict):
        cleaned = _clean_case_dict(payload["case"])
        try:
            case = Case.model_validate(cleaned)
        except ValidationError as exc:
            err = exc.errors()[0]
            loc = tuple(err["loc"])
            where = ".".join(str(p) for p in loc) or "<root>"
            raise CaseOpError(f"字段 `{where}` 非法：{err['msg']}", status_code=400) from exc
        if not CASE_ID_RE.match(case.id):
            raise CaseOpError(
                f"非法用例 id {case.id!r}：仅允许字母、数字、_、-、.，且需以字母或数字开头（最长 80 字符）",
                status_code=400,
            )
        return case, dump_case_yaml(case)

    raise CaseOpError("请提供 `yaml` 文本或 `case` 对象", status_code=400)


def serialize_case_entry(case: Case, file_path: Path, raw_yaml: str) -> dict[str, Any]:
    data = case.model_dump(mode="json", by_alias=True)
    return {
        **data,
        "file": file_path.name,
        "yaml": raw_yaml,
    }


def list_suite_cases(suite_dir: Path) -> dict[str, Any]:
    """列出用例集目录下的所有用例（单文件损坏不影响其余用例展示，记入 errors）。"""
    cases_out: list[dict[str, Any]] = []
    errors_out: list[dict[str, Any]] = []
    seen_ids: dict[str, str] = {}

    for path in _yaml_files(suite_dir):
        try:
            raw_yaml = path.read_text(encoding="utf-8")
            case = load_case(path)
        except (CaseError, OSError) as exc:
            errors_out.append({
                "file": path.name,
                "line": getattr(exc, "line", None),
                "message": str(exc),
            })
            continue
        if case.id in seen_ids:
            errors_out.append({
                "file": path.name,
                "line": 1,
                "message": f"用例 id 重复：{case.id}（已在 {seen_ids[case.id]} 出现）",
            })
            continue
        seen_ids[case.id] = path.name
        cases_out.append(serialize_case_entry(case, path, raw_yaml))

    return {"cases": cases_out, "errors": errors_out}


def _scan_case_map(suite_dir: Path) -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    for path in _yaml_files(suite_dir):
        try:
            case = load_case(path)
            if case.id not in mapping:
                mapping[case.id] = path
        except (CaseError, OSError):
            continue
    return mapping


def _pick_new_filename(suite_dir: Path, case_id: str) -> Path:
    candidate = suite_dir / f"{case_id}.yaml"
    if not candidate.exists():
        return _assert_inside_dir(suite_dir, candidate)
    for idx in range(2, 1000):
        alt = suite_dir / f"{case_id}_{idx}.yaml"
        if not alt.exists():
            return _assert_inside_dir(suite_dir, alt)
    raise CaseOpError(f"无法为用例 {case_id} 分配不冲突的文件名", status_code=409)


def create_case_in_suite(suite_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    case, yaml_text = parse_case_payload(payload)
    suite_dir.mkdir(parents=True, exist_ok=True)
    existing = _scan_case_map(suite_dir)
    if case.id in existing:
        raise CaseOpError(
            f"当前用例集已存在同 id 用例：{case.id}（文件 {existing[case.id].name}）",
            status_code=409,
        )
    target = _pick_new_filename(suite_dir, case.id)
    _atomic_write_text(target, yaml_text)
    return serialize_case_entry(case, target, yaml_text)


def update_case_in_suite(suite_dir: Path, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    existing = _scan_case_map(suite_dir)
    target = existing.get(case_id)
    if target is None:
        raise CaseOpError(f"未找到用例：{case_id}", status_code=404)
    _assert_inside_dir(suite_dir, target)

    case, yaml_text = parse_case_payload(payload)
    if case.id != case_id and case.id in existing:
        raise CaseOpError(
            f"目标用例 id 已存在：{case.id}（文件 {existing[case.id].name}）",
            status_code=409,
        )
    _atomic_write_text(target, yaml_text)
    return serialize_case_entry(case, target, yaml_text)


def delete_case_in_suite(suite_dir: Path, case_id: str) -> dict[str, Any]:
    existing = _scan_case_map(suite_dir)
    target = existing.get(case_id)
    if target is None:
        raise CaseOpError(f"未找到用例：{case_id}", status_code=404)
    _assert_inside_dir(suite_dir, target)
    target.unlink()
    return {"deleted": True, "id": case_id, "file": target.name}


def import_cases_into_suite(
    suite_dir: Path,
    items: list[dict[str, Any]],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """批量导入 YAML 用例文本；先逐条校验，全部合法的落盘，出错条目汇总返回。"""
    if not isinstance(items, list) or not items:
        raise CaseOpError("请提供至少一条待导入用例", status_code=400)
    suite_dir.mkdir(parents=True, exist_ok=True)
    existing = _scan_case_map(suite_dir)

    imported: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    batch_seen: set[str] = set()

    for idx, item in enumerate(items):
        label = str(item.get("filename") or f"第 {idx + 1} 条") if isinstance(item, dict) else f"第 {idx + 1} 条"
        try:
            case, yaml_text = parse_case_payload(item if isinstance(item, dict) else {})
        except CaseOpError as exc:
            errors.append({"name": label, "line": exc.line, "message": exc.message})
            continue

        if case.id in batch_seen:
            errors.append({"name": label, "line": 1, "message": f"导入批次内用例 id 重复：{case.id}"})
            continue

        if case.id in existing:
            if not overwrite:
                errors.append({"name": label, "line": 1, "message": f"用例 id 已存在：{case.id}"})
                continue
            target = _assert_inside_dir(suite_dir, existing[case.id])
        else:
            target = _pick_new_filename(suite_dir, case.id)

        _atomic_write_text(target, yaml_text)
        existing[case.id] = target
        batch_seen.add(case.id)
        imported.append(serialize_case_entry(case, target, yaml_text))

    return {"imported": imported, "errors": errors}


def transfer_cases(
    src_dir: Path,
    dst_dir: Path,
    case_ids: list[str],
    *,
    move: bool = False,
    skip_existing: bool = True,
) -> dict[str, Any]:
    """将选定用例从 src_dir 复制或移动到 dst_dir（用于拆分/重组子用例集）。"""
    if not case_ids:
        return {"transferred": [], "skipped": [], "moved": move}
    src_resolved = src_dir.resolve()
    dst_resolved = dst_dir.resolve()
    if src_resolved == dst_resolved:
        raise CaseOpError("源用例集与目标用例集目录相同，无需复制或移动", status_code=400)

    src_map = _scan_case_map(src_dir)
    dedup_ids = list(dict.fromkeys(str(cid).strip() for cid in case_ids if str(cid).strip()))
    missing = [cid for cid in dedup_ids if cid not in src_map]
    if missing:
        raise CaseOpError(f"源用例集中未找到以下用例：{', '.join(missing[:5])}", status_code=404)

    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_map = _scan_case_map(dst_dir)

    transferred: list[str] = []
    skipped: list[str] = []
    to_unlink: list[Path] = []

    for cid in dedup_ids:
        src_path = _assert_inside_dir(src_dir, src_map[cid])
        if cid in dst_map:
            if skip_existing:
                skipped.append(cid)
                continue
            raise CaseOpError(f"目标用例集已存在同 id 用例：{cid}", status_code=409)
        content = src_path.read_text(encoding="utf-8")
        dst_path = _pick_new_filename(dst_dir, cid)
        _atomic_write_text(dst_path, content)
        dst_map[cid] = dst_path
        transferred.append(cid)
        if move:
            to_unlink.append(src_path)

    for src_path in to_unlink:
        if src_path.exists():
            src_path.unlink()

    return {"transferred": transferred, "skipped": skipped, "moved": move}
