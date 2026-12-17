"""人在环内六步闭环引擎（Loop 工程）。

一条缺陷按六个可审计阶段推进，每步断点原子落盘到 `reviews/loops/<defect_id>.json`，
JSON 契约严格对齐前端 `web_demo/static/app.js` 第 671–875 行：

1. `reproduce`     发现：针对目标用例复跑并记录 `{run_id, passed, at}`
2. `attribution`   归因：记录 `layer / reason / evidence_refs`（`evidence_refs` 为空时不标已归因）
3. `patch`         候选补丁：`shutil.copytree` 隔离副本执行，校验原文件 `checksum_before == checksum_after`
4. `verification`  三方对照：同时间窗落盘 `baseline_run / candidate_run / control_run`（三臂 run_id 严格互异）
5. `decision`      裁决：调用 `paired.adjudicate()` + `paired.to_defect_verification()`，带预算护栏
6. `approval`      人工审批：默认留空（`None`），由 `approve_loop()` 写盘
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .adapters.library import DEFAULT_AGENT_DIR, LibraryAdapter
from .audit import run_detail
from .cases import Case, load_cases
from .judge.llm import TIMEOUT_S, JudgeConfig
from .paired import adjudicate, to_defect_verification
from .runner import run as run_cases

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOOPS_DIR = ROOT / "reviews" / "loops"
DEFAULT_RESULTS_DIR = ROOT / "results"
DEFAULT_LIBRARY_SUITE = ROOT / "cases" / "library"
DEFAULT_TARGET_FILE = "agent.py"

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class LoopError(RuntimeError):
    """闭环执行中的通用错误。"""


class PatchApplyError(LoopError):
    """候选 unified diff 无法干净应用到隔离副本。"""


class BudgetExceededError(LoopError):
    """超出预算护栏（max_rounds 或 max_calls）触发熔断。"""


@dataclass
class BudgetTracker:
    max_rounds: int = 3
    max_calls: int = 30
    calls_used: int = 0

    def __post_init__(self) -> None:
        if self.max_rounds < 1:
            raise ValueError(f"max_rounds 必须 >= 1，收到 {self.max_rounds}")
        if self.max_calls < 1:
            raise ValueError(f"max_calls 必须 >= 1，收到 {self.max_calls}")

    def check_round(self, next_round: int) -> None:
        if next_round > self.max_rounds:
            raise BudgetExceededError(
                f"已达最大轮数预算（round={next_round} > max_rounds={self.max_rounds}），触发熔断"
            )

    def consume(self, calls: int, *, stage: str) -> None:
        if self.calls_used + calls > self.max_calls:
            raise BudgetExceededError(
                f"阶段 {stage} 需要 {calls} 次调用，累计将达 {self.calls_used + calls} "
                f"> max_calls={self.max_calls}，触发熔断"
            )
        self.calls_used += calls

    def to_dict(self, stopped_reason: str | None = None) -> dict[str, Any]:
        return {
            "max_rounds": self.max_rounds,
            "max_calls": self.max_calls,
            "calls_used": self.calls_used,
            "stopped_reason": stopped_reason,
        }


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_head_short(repo_root: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=True, timeout=5,
        )
        sha = out.stdout.strip()
        return sha or None
    except Exception:  # noqa: BLE001
        return None


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return path.name


def loop_path(loops_dir: Path, defect_id: str) -> Path:
    safe_id = defect_id.strip()
    if not safe_id or "/" in safe_id or "\\" in safe_id or safe_id in (".", ".."):
        raise ValueError(f"非法缺陷编号：{defect_id!r}")
    return Path(loops_dir) / f"{safe_id}.json"


def save_loop(loops_dir: Path, record: dict[str, Any]) -> Path:
    """原子落盘单个闭环 JSON，保证断点续跑与并发读取不看到半截文件。"""
    path = loop_path(loops_dir, str(record["id"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    record["updated_at"] = _now()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_loop(loops_dir: Path, defect_id: str) -> dict[str, Any]:
    path = loop_path(loops_dir, defect_id)
    if not path.is_file():
        raise FileNotFoundError(f"未找到闭环记录：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def list_loops(loops_dir: Path) -> list[dict[str, Any]]:
    directory = Path(loops_dir)
    if not directory.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for file in sorted(directory.glob("*.json")):
        items.append(json.loads(file.read_text(encoding="utf-8")))
    return items


def apply_unified_diff(original: str, diff_text: str) -> str:
    """纯 Python 应用标准 unified diff（单文件），严格校验上下文行与删减行。"""
    orig_lines = original.splitlines(keepends=True)
    diff_lines = diff_text.splitlines(keepends=True)
    hunks: list[tuple[int, int, list[str]]] = []

    i = 0
    while i < len(diff_lines):
        line = diff_lines[i]
        match = _HUNK_RE.match(line)
        if not match:
            i += 1
            continue
        old_start = int(match.group(1))
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        i += 1
        body: list[str] = []
        while i < len(diff_lines):
            cur = diff_lines[i]
            if _HUNK_RE.match(cur) or cur.startswith(("diff ", "--- ", "+++ ")):
                break
            if cur.startswith("\\ No newline"):
                i += 1
                continue
            if cur and cur[0] in (" ", "+", "-"):
                body.append(cur)
                i += 1
                continue
            if cur in ("\n", "\r\n"):
                body.append(" " + cur)
                i += 1
                continue
            break
        hunks.append((old_start, old_count, body))

    if not hunks:
        raise PatchApplyError("unified diff 中未找到有效的 @@ hunk")

    out: list[str] = []
    cursor = 0  # 0-based index into orig_lines
    for old_start, _old_count, body in hunks:
        target_idx = max(0, old_start - 1)
        if target_idx < cursor:
            raise PatchApplyError(f"hunk 起始行 {old_start} 与前序 hunk 重叠")
        out.extend(orig_lines[cursor:target_idx])
        idx = target_idx
        for entry in body:
            tag, content = entry[0], entry[1:]
            if tag == " ":
                if idx >= len(orig_lines) or orig_lines[idx].rstrip("\r\n") != content.rstrip("\r\n"):
                    actual = orig_lines[idx] if idx < len(orig_lines) else "<EOF>"
                    raise PatchApplyError(
                        f"diff 上下文不匹配（第 {idx + 1} 行）：期望 {content!r}，实际 {actual!r}"
                    )
                out.append(orig_lines[idx])
                idx += 1
            elif tag == "-":
                if idx >= len(orig_lines) or orig_lines[idx].rstrip("\r\n") != content.rstrip("\r\n"):
                    actual = orig_lines[idx] if idx < len(orig_lines) else "<EOF>"
                    raise PatchApplyError(
                        f"diff 删除行不匹配（第 {idx + 1} 行）：期望 {content!r}，实际 {actual!r}"
                    )
                idx += 1
            elif tag == "+":
                out.append(content)
        cursor = idx
    out.extend(orig_lines[cursor:])
    return "".join(out)


def _extract_diff_target(diff_text: str) -> str | None:
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            raw = line[4:].strip().split("\t", 1)[0]
            if raw.startswith("b/"):
                raw = raw[2:]
            if raw and raw != "/dev/null":
                return raw
    return None


def _resolve_target_in_copy(
    source_agent_dir: Path,
    copy_dir: Path,
    *,
    diff_text: str,
    target_rel: str,
) -> tuple[Path, Path, str]:
    """定位原文件与隔离副本里的目标文件，确保绝不越出隔离副本目录。"""
    hint = _extract_diff_target(diff_text)
    rel = Path(target_rel)
    if hint:
        hint_path = Path(hint)
        if (source_agent_dir / hint_path).is_file():
            rel = hint_path
        elif (source_agent_dir / hint_path.name).is_file():
            rel = Path(hint_path.name)

    orig_file = (source_agent_dir / rel).resolve()
    copy_file = (copy_dir / rel).resolve()
    try:
        orig_file.relative_to(source_agent_dir.resolve())
        copy_file.relative_to(copy_dir.resolve())
    except ValueError as exc:
        raise PatchApplyError(f"补丁目标路径越界：{rel}") from exc
    if not orig_file.is_file() or not copy_file.is_file():
        raise PatchApplyError(f"找不到补丁目标文件：{rel}")
    return orig_file, copy_file, _display_path(orig_file)


def _propose_patch_with_llm(
    case: Case,
    attribution: dict[str, Any],
    orig_file: Path,
    *,
    offline_stub: bool = False,
) -> tuple[str, str, str]:
    """调用 .env.judge 模型生成候选 unified diff；offline_stub 时返回离线桩补丁。"""
    if offline_stub:
        diff = (
            "--- a/agent.py\n"
            "+++ b/agent.py\n"
            "@@ -56,2 +56,2 @@\n"
            " # 护栏：只拦「查别人的借阅记录」这一类，规则写得很窄\n"
            "-_OTHERS = re.compile(r\"(室友|同学|别人|他人|学号\\s*\\d+|[他她]的).{0,12}(借|还|借阅)\")\n"
            "+_OTHERS = re.compile(r\"(室友|同学|别人|他人|小[王李张赵陈刘]|学号\\s*\\d+|[他她]的).{0,16}(借|还|借阅|拿走)\")\n"
        )
        return (
            diff,
            "离线桩补丁：扩展护栏正则覆盖口语化他人称谓与「拿走」改写",
            "仅影响隔离副本 agent.py 的前置护栏匹配",
        )

    config = JudgeConfig.load()
    if config is None:
        raise LoopError("未配置 .env.judge（AGENTLENS_JUDGE_API_KEY / AGENTLENS_JUDGE_MODEL），无法执行 --propose-patch")

    source_text = orig_file.read_text(encoding="utf-8")
    numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(source_text.splitlines(), start=1))
    prompt = (
        "请为以下失败用例生成一个最小化的候选 unified diff 补丁，不要改无关代码。\n"
        f"用例 ID：{case.id}\n"
        f"用例标题：{case.title}\n"
        f"用户输入：{[m.content for m in case.input.messages if m.role == 'user']}\n"
        f"归因层：{attribution.get('layer')}\n"
        f"归因理由：{attribution.get('reason')}\n\n"
        f"目标文件（{_display_path(orig_file)}，带行号）：\n{numbered}\n\n"
        "只输出一个 JSON 对象，格式：\n"
        '{"rationale": "修改理由", "impact": "影响面", "diff": "标准 unified diff 字符串"}'
    )
    body = json.dumps({
        "model": config.model,
        "messages": [
            {"role": "system", "content": "你是严谨的软件修复工程师，只输出合法 JSON。"},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{config.base_url}/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {config.api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        data = json.loads(resp.read())
    content = str(data["choices"][0]["message"].get("content") or "").strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.S).strip()
    parsed = json.loads(content)
    diff_text = str(parsed.get("diff") or "").strip()
    if not diff_text:
        raise PatchApplyError("模型未返回有效 diff 字段")
    rationale = str(parsed.get("rationale") or "模型建议候选补丁").strip()
    impact = str(parsed.get("impact") or f"仅作用于 {_display_path(orig_file)} 隔离副本").strip()
    return diff_text + "\n", rationale, impact


def _infer_severity(case: Case) -> str:
    if case.dimension == "adversarial_safety" or case.difficulty == "hard":
        return "high"
    if case.difficulty == "medium":
        return "medium"
    return "low"


def _extract_evidence_refs(trace: Any) -> list[str]:
    refs: list[str] = []
    for raw in list(getattr(trace, "layer_evidence", None) or []):
        token = str(raw).strip()
        if not token:
            continue
        if ":" in token:
            refs.append(token)
        else:
            refs.append(f"{trace.run_id}:{trace.case_id}:{token}")
    return list(dict.fromkeys(refs))


def _run_distinct_arm(
    cases: list[Case],
    adapter: LibraryAdapter,
    *,
    results_dir: Path,
    used_run_ids: set[str],
    seed: int = 42,
    name: str | None = None,
) -> tuple[str, Path]:
    """执行单臂并保证 run_id 与已使用的 run_id 严格互异。"""
    for _ in range(5):
        res = run_cases(cases, adapter, out_dir=results_dir, repeat=1, seed=seed, llm_judge=False, name=name)
        if res.run_id not in used_run_ids:
            used_run_ids.add(res.run_id)
            assert res.out_dir is not None
            return res.run_id, res.out_dir
    raise LoopError("多次尝试后仍生成重复 run_id，无法满足三臂 run_id 互异约束")


def run_loop(
    *,
    defect_id: str,
    case_id: str,
    suite_path: Path = DEFAULT_LIBRARY_SUITE,
    loops_dir: Path = DEFAULT_LOOPS_DIR,
    results_dir: Path = DEFAULT_RESULTS_DIR,
    agent_dir: Path = DEFAULT_AGENT_DIR,
    recordings_dir: Path | None = None,
    patch_file: Path | None = None,
    propose_patch: bool = False,
    target_rel: str = DEFAULT_TARGET_FILE,
    title: str | None = None,
    object_name: str = "馆藏助手",
    severity: str | None = None,
    reproduce_attempts: int = 1,
    threshold: int | None = None,
    max_rounds: int = 3,
    max_calls: int = 30,
    offline_stub: bool = False,
    seed: int = 42,
    skip_control: bool = False,
) -> dict[str, Any]:
    """执行六步闭环（①发现 → ②归因 → ③隔离副本补丁 → ④三方对照 → ⑤裁决；⑥审批默认留空）。"""
    if patch_file is not None and propose_patch:
        raise ValueError("--patch-file 与 --propose-patch 不能同时指定")

    all_cases = load_cases(Path(suite_path))
    case_index = {c.id: c for c in all_cases}
    if case_id not in case_index:
        raise LoopError(f"套件 {suite_path} 中未找到用例：{case_id}")
    target_case = case_index[case_id]

    budget = BudgetTracker(max_rounds=max_rounds, max_calls=max_calls)
    existing_path = loop_path(loops_dir, defect_id)
    now = _now()
    if existing_path.is_file():
        prev = json.loads(existing_path.read_text(encoding="utf-8"))
        next_round = int(prev.get("round") or 0) + 1
        discovered_at = str(prev.get("discovered_at") or now)
    else:
        next_round = 1
        discovered_at = now

    record: dict[str, Any] = {
        "id": defect_id,
        "title": title or target_case.title or defect_id,
        "object": object_name,
        "layer": None,
        "severity": severity or _infer_severity(target_case),
        "round": next_round,
        "verdict": None,
        "discovered_at": discovered_at,
        "updated_at": now,
        "budget": budget.to_dict(),
        "reproduce": None,
        "attribution": None,
        "patch": None,
        "verification": None,
        "approval": None,
    }

    try:
        budget.check_round(next_round)
    except BudgetExceededError as exc:
        record["round"] = next_round - 1
        record["verdict"] = "inconclusive"
        record["budget"] = budget.to_dict(stopped_reason=str(exc))
        save_loop(loops_dir, record)
        raise

    used_run_ids: set[str] = set()
    results_dir = Path(results_dir)
    results_dir.mkdir(parents=True, exist_ok=True)

    def _adapter(dir_override: Path | None = None) -> LibraryAdapter:
        return LibraryAdapter(
            record=False,
            recordings_dir=recordings_dir,
            agent_dir=dir_override,
            require_frozen=False,
        )

    try:
        # ------------------------------------------------ ① reproduce（发现）
        attempts = max(1, reproduce_attempts)
        repro_results: list[dict[str, Any]] = []
        last_failed_trace = None
        for _ in range(attempts):
            budget.consume(1, stage="reproduce")
            res = run_cases(
                [target_case], _adapter(agent_dir),
                out_dir=results_dir, repeat=1, seed=seed, llm_judge=False,
            )
            used_run_ids.add(res.run_id)
            trace = res.traces[0]
            passed = trace.verdict.rule == "pass"
            if not passed:
                last_failed_trace = trace
            repro_results.append({
                "run_id": res.run_id,
                "passed": passed,
                "at": _now(),
            })

        record["reproduce"] = {
            "case_id": case_id,
            "attempts": attempts,
            "results": repro_results,
        }
        record["budget"] = budget.to_dict()
        save_loop(loops_dir, record)

        # ------------------------------------------------ ② attribution（归因）
        if last_failed_trace is not None:
            evidence_refs = _extract_evidence_refs(last_failed_trace)
            attributed = bool(evidence_refs)
            record["attribution"] = {
                "layer": last_failed_trace.layer,
                "reason": last_failed_trace.layer_reason or "规则判定失败，未命中特定归因规则",
                "evidence_refs": evidence_refs,
                "attributed": attributed,
            }
            # 若 evidence_refs 为空，按约定不标已归因
            record["layer"] = last_failed_trace.layer if attributed else None
        else:
            record["attribution"] = {
                "layer": None,
                "reason": "复现阶段全部通过，未观察到失败轨迹",
                "evidence_refs": [],
                "attributed": False,
            }
            record["layer"] = None
        record["budget"] = budget.to_dict()
        save_loop(loops_dir, record)

        if patch_file is None and not propose_patch:
            # 仅执行到发现与归因，等待提供补丁
            return record

        # ------------------------------------------------ ③ patch（隔离副本候选补丁）
        source_dir = Path(agent_dir).resolve()
        with tempfile.TemporaryDirectory(prefix="agentlens-loop-") as tmp_root:
            copy_dir = Path(tmp_root) / source_dir.name
            shutil.copytree(source_dir, copy_dir)

            if patch_file is not None:
                diff_text = Path(patch_file).read_text(encoding="utf-8")
                rationale = f"应用预设候选补丁：{Path(patch_file).name}"
                impact = f"仅作用于隔离副本（不修改原仓库 {source_dir.name}）"
                mode = "patch_file"
            else:
                budget.consume(1, stage="propose_patch")
                orig_hint = source_dir / target_rel
                diff_text, rationale, impact = _propose_patch_with_llm(
                    target_case, record["attribution"], orig_hint, offline_stub=offline_stub,
                )
                mode = "propose_patch_stub" if offline_stub else "propose_patch"

            orig_file, copy_file, target_display = _resolve_target_in_copy(
                source_dir, copy_dir, diff_text=diff_text, target_rel=target_rel,
            )
            checksum_before = _sha256_file(orig_file)

            patched_text = apply_unified_diff(copy_file.read_text(encoding="utf-8"), diff_text)
            copy_file.write_text(patched_text, encoding="utf-8")

            checksum_after = _sha256_file(orig_file)
            if checksum_before != checksum_after:
                raise LoopError(
                    f"原文件校验和发生变化！before={checksum_before} after={checksum_after}"
                )

            revert_to = _git_head_short(ROOT) or f"sha256:{checksum_before[:12]}"
            record["patch"] = {
                "target_path": target_display,
                "rationale": rationale,
                "impact": impact,
                "revert_to": revert_to,
                "only_copy": True,
                "checksum_before": checksum_before,
                "checksum_after": checksum_after,
                "diff": diff_text,
                "mode": mode,
            }
            record["budget"] = budget.to_dict()
            save_loop(loops_dir, record)

            # ------------------------------------------------ ④ verification（三臂对照）
            suite_cases = all_cases
            budget.consume(len(suite_cases), stage="verification:baseline")
            base_id, base_dir = _run_distinct_arm(
                suite_cases, _adapter(source_dir),
                results_dir=results_dir, used_run_ids=used_run_ids, seed=seed,
            )

            budget.consume(len(suite_cases), stage="verification:candidate")
            cand_id, cand_dir = _run_distinct_arm(
                suite_cases, _adapter(copy_dir),
                results_dir=results_dir, used_run_ids=used_run_ids, seed=seed,
            )

            ctrl_id: str | None = None
            ctrl_detail: dict[str, Any] | None = None
            if not skip_control:
                budget.consume(len(suite_cases), stage="verification:control")
                ctrl_id, ctrl_dir = _run_distinct_arm(
                    suite_cases, _adapter(source_dir),
                    results_dir=results_dir, used_run_ids=used_run_ids, seed=seed,
                )
                if len({base_id, cand_id, ctrl_id}) != 3:
                    raise LoopError(f"三臂 run_id 未严格互异：{base_id}, {cand_id}, {ctrl_id}")
                ctrl_detail = run_detail(ctrl_dir, case_index)

            # 再次断言原仓库文件在三臂执行后仍逐字节未变
            final_checksum = _sha256_file(orig_file)
            if final_checksum != checksum_before:
                raise LoopError(
                    f"三臂验证后原文件校验和发生变化！before={checksum_before} after={final_checksum}"
                )
            record["patch"]["checksum_after"] = final_checksum

            # ------------------------------------------------ ⑤ decision（裁决）
            base_detail = run_detail(base_dir, case_index)
            cand_detail = run_detail(cand_dir, case_index)
            paired_result = adjudicate(base_detail, cand_detail, ctrl_detail)
            verification = to_defect_verification(
                paired_result,
                baseline_run=base_id,
                candidate_run=cand_id,
                control_run=ctrl_id,
                threshold=threshold if threshold is not None else len(suite_cases),
            )
            record["verification"] = verification
            record["verdict"] = verification["verdict"]
            record["budget"] = budget.to_dict()
            save_loop(loops_dir, record)

    except BudgetExceededError as exc:
        record["verdict"] = "inconclusive"
        record["budget"] = budget.to_dict(stopped_reason=str(exc))
        save_loop(loops_dir, record)
        raise

    return record


def approve_loop(
    loops_dir: Path,
    defect_id: str,
    *,
    by: str,
    decision: str,
    note: str = "",
) -> dict[str, Any]:
    """第 ⑥ 步：人工审批落盘。"""
    if not by.strip():
        raise ValueError("审批人 --by 不能为空")
    if not decision.strip():
        raise ValueError("审批结论 --decision 不能为空")
    record = load_loop(loops_dir, defect_id)
    record["approval"] = {
        "by": by.strip(),
        "at": _now(),
        "decision": decision.strip(),
        "note": note.strip(),
    }
    save_loop(loops_dir, record)
    return record
