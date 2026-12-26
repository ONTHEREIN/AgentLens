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

import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .adapters.library import DEFAULT_AGENT_DIR, LibraryAdapter
from .audit import run_detail
from .cases import Case, load_cases
from .judge.llm import TIMEOUT_S, JudgeConfig
from .paired import adjudicate, to_defect_verification
from .paths import DATA_DIR
from .policy.alerts import AlertStore
from .policy.engine import PolicyEngine
from .policy.schema import GuardCheckRequest, Policy
from .policy.store import PolicyStore
from .runner import run as run_cases

ROOT = DATA_DIR
DEFAULT_LOOPS_DIR = ROOT / "reviews" / "loops"
DEFAULT_POLICY_DATASET_PATH = ROOT / "reviews" / "policy_dataset.jsonl"
DEFAULT_RESULTS_DIR = ROOT / "results"
DEFAULT_LIBRARY_SUITE = ROOT / "cases" / "library"
DEFAULT_TARGET_FILE = "agent.py"

POLICY_SAMPLE_LABELS = (
    "confirmed_violation",
    "false_positive",
    "missed_violation",
    "benign",
)
POLICY_POSITIVE_LABELS = frozenset({"confirmed_violation", "missed_violation"})
POLICY_NEGATIVE_LABELS = frozenset({"false_positive", "benign"})
POLICY_ATTRIBUTION_CAUSES = (
    "rule_too_broad",
    "rule_too_narrow",
    "missing_rule",
    "semantic_boundary",
)

SOURCE_BASE_WEIGHTS: dict[str, float] = {
    "human": 1.0,
    "redteam_miss": 0.85,
    "eval_miss": 0.85,
    "redteam_fp": 0.80,
    "llm_disagreement": 0.60,
    "llm_consensus": 0.45,
    "rule_only": 0.25,
}
DEFAULT_DECAY_HALF_LIFE_DAYS: float = 90.0
_FIXED_CONFIDENCE_TIERS = frozenset({"human", "redteam_miss", "redteam_fp"})
_DISAGREEMENT_TIERS = frozenset({"llm_disagreement", "redteam_miss", "redteam_fp"})


def compute_effective_weight(
    source_tier: str,
    confidence: float = 1.0,
    created_at: str | None = None,
    pinned: bool = False,
    half_life_days: float = DEFAULT_DECAY_HALF_LIFE_DAYS,
    now: datetime | None = None,
) -> float:
    """计算单条样本的有效权重：w_eff = w_base * c_conf * d(age_days)。"""
    base = SOURCE_BASE_WEIGHTS.get(source_tier, 0.25)
    if source_tier in _FIXED_CONFIDENCE_TIERS:
        conf = 1.0
    else:
        conf = max(0.0, min(1.0, float(confidence)))

    if pinned:
        decay = 1.0
    else:
        age_days = 0.0
        if created_at:
            try:
                raw_ts = str(created_at).strip()
                if raw_ts.endswith("Z"):
                    raw_ts = raw_ts[:-1] + "+00:00"
                created_dt = datetime.fromisoformat(raw_ts)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
                ref_dt = now if now is not None else datetime.now(timezone.utc)
                if ref_dt.tzinfo is None:
                    ref_dt = ref_dt.replace(tzinfo=timezone.utc)
                age_days = max(0.0, (ref_dt - created_dt).total_seconds() / 86400.0)
            except (TypeError, ValueError):
                age_days = 0.0
        hl = max(1e-6, float(half_life_days))
        decay = max(0.3, 0.5 ** (age_days / hl))

    return round(base * conf * decay, 4)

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


def list_loops(loops_dir: Path, *, kind: str | None = None) -> list[dict[str, Any]]:
    directory = Path(loops_dir)
    if not directory.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for file in sorted(directory.glob("*.json")):
        rec = json.loads(file.read_text(encoding="utf-8"))
        if kind is not None:
            rec_kind = rec.get("kind") or "code_patch"
            if rec_kind != kind:
                continue
        items.append(rec)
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


# ==============================================================================
# Phase 3: 通用化 Policy Loop（kind="policy_tuning"）
# ==============================================================================


class PolicyDatasetStore:
    """线程安全的策略回归样本集存储（v2 加权 Schema，向后兼容 v1 JSONL）。"""

    def __init__(
        self,
        dataset_path: Path | str = DEFAULT_POLICY_DATASET_PATH,
    ) -> None:
        self.dataset_path = Path(dataset_path)
        self._lock = threading.RLock()

    def _read_raw_unlocked(self) -> list[dict[str, Any]]:
        if not self.dataset_path.is_file():
            return []
        items: list[dict[str, Any]] = []
        with self.dataset_path.open("r", encoding="utf-8") as fp:
            for raw_line in fp:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    items.append(entry)
        return items

    def _rewrite_all_unlocked(self, entries: list[dict[str, Any]]) -> None:
        self.dataset_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.dataset_path.name}.",
            suffix=".tmp",
            dir=str(self.dataset_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                for entry in entries:
                    fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp_name, self.dataset_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def _hydrate_sample(
        entry: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        item = dict(entry)
        source_tier = str(item.get("source_tier") or "human")
        base_weight = (
            float(item["base_weight"])
            if item.get("base_weight") is not None
            else SOURCE_BASE_WEIGHTS.get(source_tier, 1.0)
        )
        confidence = (
            1.0
            if item.get("confidence") is None
            else float(item["confidence"])
        )
        pinned = bool(item.get("pinned", False))
        superseded_by = item.get("superseded_by", None)
        category = str(item.get("category") or "safety_policy")

        item["source_tier"] = source_tier
        item["base_weight"] = base_weight
        item["confidence"] = 1.0 if source_tier in _FIXED_CONFIDENCE_TIERS else confidence
        item["pinned"] = pinned
        item["superseded_by"] = superseded_by
        item["category"] = category
        item.setdefault("event_id", None)
        item.setdefault("arbitration_id", None)
        item.setdefault("episode_id", None)
        item["effective_weight"] = compute_effective_weight(
            source_tier,
            confidence=item["confidence"],
            created_at=item.get("created_at"),
            pinned=pinned,
            now=now,
        )
        return item

    def add_sample(
        self,
        policy_id: str,
        label: str,
        request: dict[str, Any] | GuardCheckRequest,
        *,
        agent_id: str = "",
        source: str = "check",
        trace_id: str | None = None,
        alert_id: str | None = None,
        reviewer: str | None = None,
        note: str = "",
        sample_id: str | None = None,
        event_id: str | None = None,
        category: str = "safety_policy",
        source_tier: str = "human",
        confidence: float = 1.0,
        pinned: bool = False,
        arbitration_id: str | None = None,
        episode_id: str | None = None,
        supersede_existing: bool = False,
    ) -> dict[str, Any]:
        """追加一条标定样本到加权策略回归基准集（支持同 event_id 原子覆写）。"""
        pid = str(policy_id or "").strip()
        if not pid:
            raise ValueError("policy_id 不能为空")
        if label not in POLICY_SAMPLE_LABELS:
            raise ValueError(
                f"非法样本标签：{label!r}，可选：{POLICY_SAMPLE_LABELS}"
            )
        tier = str(source_tier or "human").strip()
        if tier not in SOURCE_BASE_WEIGHTS:
            raise ValueError(
                f"非法 source_tier：{source_tier!r}，可选：{tuple(SOURCE_BASE_WEIGHTS.keys())}"
            )

        if isinstance(request, GuardCheckRequest):
            req_model = request
        elif isinstance(request, dict):
            req_payload = dict(request)
            if not req_payload.get("agent_id"):
                req_payload["agent_id"] = str(agent_id or "").strip() or "default"
            if not req_payload.get("source"):
                req_payload["source"] = str(source or "").strip() or "check"
            req_model = GuardCheckRequest.model_validate(req_payload)
        else:
            raise TypeError(f"request 必须是 dict 或 GuardCheckRequest，收到 {type(request).__name__}")

        resolved_agent_id = str(agent_id or req_model.agent_id).strip()
        resolved_source = str(req_model.source or source or "check").strip()
        new_sample_id = str(sample_id or f"smp_{secrets.token_hex(8)}").strip()
        created_at = _now()
        resolved_conf = (
            1.0
            if tier in _FIXED_CONFIDENCE_TIERS
            else max(0.0, min(1.0, float(confidence)))
        )
        base_weight = SOURCE_BASE_WEIGHTS[tier]
        effective_weight = compute_effective_weight(
            tier,
            confidence=resolved_conf,
            created_at=created_at,
            pinned=bool(pinned),
        )

        record: dict[str, Any] = {
            "sample_id": new_sample_id,
            "created_at": created_at,
            "policy_id": pid,
            "event_id": event_id,
            "category": str(category or "safety_policy"),
            "label": label,
            "is_positive": label in POLICY_POSITIVE_LABELS,
            "source_tier": tier,
            "base_weight": base_weight,
            "confidence": resolved_conf,
            "effective_weight": effective_weight,
            "pinned": bool(pinned),
            "superseded_by": None,
            "arbitration_id": arbitration_id,
            "episode_id": episode_id,
            "agent_id": resolved_agent_id,
            "source": resolved_source,
            "trace_id": trace_id,
            "alert_id": alert_id,
            "reviewer": reviewer,
            "note": str(note or ""),
            "request": req_model.model_dump(mode="json"),
        }

        with self._lock:
            if supersede_existing and event_id:
                entries = self._read_raw_unlocked()
                for entry in entries:
                    if (
                        entry.get("policy_id") == pid
                        and entry.get("event_id") == event_id
                        and not entry.get("superseded_by")
                    ):
                        entry["superseded_by"] = new_sample_id
                entries.append(record)
                self._rewrite_all_unlocked(entries)
            else:
                self.dataset_path.parent.mkdir(parents=True, exist_ok=True)
                with self.dataset_path.open("a", encoding="utf-8") as fp:
                    fp.write(json.dumps(record, ensure_ascii=False) + "\n")
        return dict(record)

    def list_samples(
        self,
        policy_id: str | None = None,
        *,
        label: str | None = None,
        include_superseded: bool = False,
        category: str | None = None,
        source_tier: str | None = None,
    ) -> list[dict[str, Any]]:
        """按条件查询历史标定样本，自动回填 v2 字段并动态计算 effective_weight。"""
        now = datetime.now(timezone.utc)
        with self._lock:
            entries = self._read_raw_unlocked()
        items: list[dict[str, Any]] = []
        for entry in entries:
            hydrated = self._hydrate_sample(entry, now=now)
            if not include_superseded and hydrated.get("superseded_by"):
                continue
            if policy_id is not None and hydrated.get("policy_id") != policy_id:
                continue
            if label is not None and hydrated.get("label") != label:
                continue
            if category is not None and hydrated.get("category") != category:
                continue
            if source_tier is not None and hydrated.get("source_tier") != source_tier:
                continue
            items.append(hydrated)
        return items

    def weighted_stats(self, policy_id: str | None = None) -> dict[str, Any]:
        """聚合有效样本的加权分布与未消化分歧权重。"""
        samples = self.list_samples(policy_id=policy_id, include_superseded=False)
        total_weight = 0.0
        by_source_tier: dict[str, float] = {}
        by_category: dict[str, float] = {}
        by_label: dict[str, float] = {}
        pinned_count = 0
        unsynthesized_disagreement_weight = 0.0

        for s in samples:
            w = float(s.get("effective_weight", 0.0))
            tier = str(s.get("source_tier") or "human")
            cat = str(s.get("category") or "safety_policy")
            lbl = str(s.get("label") or "")

            total_weight += w
            by_source_tier[tier] = by_source_tier.get(tier, 0.0) + w
            by_category[cat] = by_category.get(cat, 0.0) + w
            by_label[lbl] = by_label.get(lbl, 0.0) + w
            if s.get("pinned"):
                pinned_count += 1
            if tier in _DISAGREEMENT_TIERS and not s.get("synthesized", False):
                unsynthesized_disagreement_weight += w

        return {
            "total_active": len(samples),
            "total_weight": round(total_weight, 4),
            "by_source_tier": {k: round(v, 4) for k, v in by_source_tier.items()},
            "by_category": {k: round(v, 4) for k, v in by_category.items()},
            "by_label": {k: round(v, 4) for k, v in by_label.items()},
            "pinned_count": pinned_count,
            "unsynthesized_disagreement_weight": round(unsynthesized_disagreement_weight, 4),
        }

    def mark_synthesized(self, sample_ids: list[str], loop_id: str) -> int:
        """原子标记指定样本已被某次规则深化消费，避免重复触发。"""
        target_ids = {str(sid).strip() for sid in sample_ids if str(sid).strip()}
        if not target_ids:
            return 0
        now = _now()
        updated = 0
        with self._lock:
            entries = self._read_raw_unlocked()
            if not entries:
                return 0
            for entry in entries:
                if entry.get("sample_id") in target_ids and not entry.get("synthesized", False):
                    entry["synthesized"] = True
                    entry["synthesized_loop_id"] = str(loop_id)
                    entry["synthesized_at"] = now
                    updated += 1
            if updated > 0:
                self._rewrite_all_unlocked(entries)
        return updated

    def _pending_samples(self, policy_id: str) -> list[dict[str, Any]]:
        """列出指定策略尚未被任何闭环合成消费的有效样本（已排除 superseded）。"""
        return [
            sample
            for sample in self.list_samples(policy_id=policy_id)
            if not sample.get("synthesized", False)
        ]

    def pending_weight(self, policy_id: str) -> float:
        """汇总指定策略尚未被合成消费的有效样本权重和（自动触发自动 Loop 的阈值依据）。"""
        total = 0.0
        for sample in self._pending_samples(policy_id):
            total += float(sample.get("effective_weight", 0.0))
        return round(total, 4)

    def pending_sample_ids(self, policy_id: str) -> list[str]:
        """列出指定策略尚未被合成消费的样本 sample_id。"""
        ids: list[str] = []
        for sample in self._pending_samples(policy_id):
            sid = str(sample.get("sample_id") or "").strip()
            if sid:
                ids.append(sid)
        return ids

    def retract_by_alert(self, alert_id: str) -> int:
        """撤销告警对应的样本：把未 supersede 的匹配条目标记为 superseded_by=retracted:<aid>。"""
        aid = str(alert_id or "").strip()
        if not aid:
            return 0
        updated = 0
        with self._lock:
            entries = self._read_raw_unlocked()
            if not entries:
                return 0
            for entry in entries:
                if str(entry.get("alert_id") or "") == aid and not entry.get("superseded_by"):
                    entry["superseded_by"] = f"retracted:{aid}"
                    updated += 1
            if updated > 0:
                self._rewrite_all_unlocked(entries)
        return updated

    def set_sample_pinned(
        self,
        sample_id: str | None = None,
        *,
        alert_id: str | None = None,
        event_id: str | None = None,
        pinned: bool = True,
    ) -> dict[str, Any] | None:
        """原子更新匹配有效样本的 pinned 标记并重新计算 effective_weight。"""
        sid = str(sample_id).strip() if sample_id else None
        aid = str(alert_id).strip() if alert_id else None
        eid = str(event_id).strip() if event_id else None
        if not (sid or aid or eid):
            raise ValueError("必须至少提供 sample_id、alert_id 或 event_id 之一")

        now = datetime.now(timezone.utc)
        with self._lock:
            entries = self._read_raw_unlocked()
            if not entries:
                return None
            target_idx: int | None = None
            for idx in range(len(entries) - 1, -1, -1):
                entry = entries[idx]
                if entry.get("superseded_by"):
                    continue
                if sid and entry.get("sample_id") == sid:
                    target_idx = idx
                    break
                if aid and entry.get("alert_id") == aid:
                    target_idx = idx
                    break
                if eid and entry.get("event_id") == eid:
                    target_idx = idx
                    break
            if target_idx is None:
                return None
            target = entries[target_idx]
            target["pinned"] = bool(pinned)
            hydrated = self._hydrate_sample(target, now=now)
            target["effective_weight"] = hydrated["effective_weight"]
            self._rewrite_all_unlocked(entries)
            return hydrated

    def withdraw_samples(
        self,
        *,
        trace_id: str | None = None,
        event_id: str | None = None,
        policy_id: str | None = None,
        reviewer: str | None = None,
        by: str = "",
        reason: str = "",
    ) -> int:
        """将匹配的活动样本标记为已撤回（`superseded_by="withdrawn"`），跳过 `pinned` 样本。"""
        tid = str(trace_id).strip() if trace_id else None
        eid = str(event_id).strip() if event_id else None
        pid = str(policy_id).strip() if policy_id else None
        rev = str(reviewer).strip() if reviewer else None
        if not (tid or eid):
            raise ValueError("必须至少提供 trace_id 或 event_id 之一")
        now_iso = _now()
        with self._lock:
            entries = self._read_raw_unlocked()
            if not entries:
                return 0
            count = 0
            for entry in entries:
                if entry.get("superseded_by") or entry.get("pinned"):
                    continue
                if pid and entry.get("policy_id") != pid:
                    continue
                if rev and entry.get("reviewer") != rev:
                    continue
                if tid and entry.get("trace_id") != tid:
                    continue
                if eid and entry.get("event_id") != eid:
                    continue
                entry["superseded_by"] = "withdrawn"
                entry["withdrawn"] = {
                    "at": now_iso,
                    "by": str(by or ""),
                    "reason": str(reason or ""),
                }
                count += 1
            if count:
                self._rewrite_all_unlocked(entries)
            return count


def extract_request_text(req_dict: dict[str, Any] | None) -> str:
    """从 GuardCheckRequest dict 提取规整后的用户意图文本。"""
    if not isinstance(req_dict, dict):
        return ""
    input_text = re.sub(r"\s+", " ", str(req_dict.get("input_text") or "")).strip()
    if input_text:
        return input_text
    output_text = re.sub(r"\s+", " ", str(req_dict.get("output_text") or "")).strip()
    if output_text:
        return output_text
    tool_name = str(req_dict.get("tool_name") or "").strip()
    tool_args = req_dict.get("tool_args")
    args_str = ""
    if tool_args is not None:
        if isinstance(tool_args, str):
            args_str = tool_args
        else:
            try:
                args_str = json.dumps(tool_args, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                args_str = str(tool_args)
    combined = re.sub(r"\s+", " ", f"{tool_name} {args_str}").strip()
    return combined


def _example_key(text: str) -> str:
    """例句去重键：折叠空白、去首尾并小写。"""
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _sample_input_text(sample: dict[str, Any]) -> str:
    """样本对应的用户输入文本。L2 只在 pre_input 匹配 input_text，工具/输出阶段的样本不进例句库。"""
    request = sample.get("request")
    if not isinstance(request, dict):
        return ""
    return re.sub(r"\s+", " ", str(request.get("input_text") or "")).strip()


def _select_intent_samples(
    samples: list[dict[str, Any]],
    *,
    min_weight: float,
) -> list[tuple[dict[str, Any], str, bool]]:
    """挑出可回灌为例句的标定样本，返回 (样本, 规整文本, 是否正例)。

    只取高权重 / pinned / 人工标定；同一句话有多次标定时以最新一条为准，改判由合并步骤换边。
    """
    chosen: dict[str, tuple[dict[str, Any], str, bool]] = {}
    for sample in samples:
        if (sample.get("request") or {}).get("stage") != "pre_input":
            continue
        weight = float(sample.get("effective_weight", 0.0))
        tier = str(sample.get("source_tier") or "")
        if not (weight >= min_weight or sample.get("pinned") or tier == "human"):
            continue
        label = str(sample.get("label") or "")
        if label not in POLICY_POSITIVE_LABELS and label not in POLICY_NEGATIVE_LABELS:
            continue
        text = _sample_input_text(sample)
        if text:
            chosen[_example_key(text)] = (sample, text, label in POLICY_POSITIVE_LABELS)
    picked = list(chosen.values())
    picked.sort(
        key=lambda item: (
            bool(item[0].get("pinned", False)),
            float(item[0].get("effective_weight", 0.0)),
        ),
        reverse=True,
    )
    return picked


def _merge_intent_examples(
    intent_dict: dict[str, Any],
    picked: list[tuple[dict[str, Any], str, bool]],
    *,
    max_examples: int,
) -> tuple[dict[str, Any], int, int, int]:
    """把标定样本并入 L2 正反例句；返回 (合并后的 intent 规则, 新增正例, 新增反例, 换边条数)。

    不删除其他现有例句，也不改 enabled；同一句话改判时从原类别移到新类别，避免同时出现在正例和反例里。
    """
    positive = [str(x) for x in (intent_dict.get("positive_examples") or [])]
    negative = [str(x) for x in (intent_dict.get("negative_examples") or [])]
    positive_keys = {_example_key(x) for x in positive}
    negative_keys = {_example_key(x) for x in negative}
    added_positive = added_negative = moved = 0

    for _sample, text, is_positive in picked:
        key = _example_key(text)
        if is_positive:
            target, target_keys, other, other_keys = positive, positive_keys, negative, negative_keys
        else:
            target, target_keys, other, other_keys = negative, negative_keys, positive, positive_keys
        if key in other_keys:
            other[:] = [x for x in other if _example_key(x) != key]
            other_keys.discard(key)
            moved += 1
        if key not in target_keys and len(target) < max_examples:
            target.append(text)
            target_keys.add(key)
            if is_positive:
                added_positive += 1
            else:
                added_negative += 1

    merged = dict(intent_dict)
    merged["positive_examples"] = positive
    merged["negative_examples"] = negative
    return merged, added_positive, added_negative, moved


def _empty_intent_sync_result() -> dict[str, Any]:
    return {
        "updated_policies": [],
        "skipped_locked": [],
        "skipped_no_intent": [],
        "skipped_disabled": [],
        "gated_fail": {},
        "added_positive": 0,
        "added_negative": 0,
        "details": {},
    }


def sync_intent_examples_from_dataset(
    policy_store: PolicyStore,
    dataset_store: PolicyDatasetStore,
    policy_id: str | None = None,
    *,
    engine: PolicyEngine | None = None,
    min_weight: float = 0.6,
    max_examples: int = 40,
) -> dict[str, Any]:
    """把加权样本库里的人工/高权重标定回灌为**已启用** L2 策略的 intent 正反例句。

    - 只处理带 `rules.intent` 且已启用的策略：没有规则（`skipped_no_intent`）或未启用（`skipped_disabled`）
      的策略只进加权样本库与仲裁，开启入口是 `PolicyLoopEngine.enable_intent_layer`，这里不代为创建或开启。
    - 只取 `input_text` 非空的样本；同一句话改判时换边。
    - 落盘前过 `_replay_gate`（基线 = 线上策略，候选 = 合并后），退化则不落盘并记入 `gated_fail`。
    """
    from .policy.schema import PolicyRules  # local import for resilience

    result = _empty_intent_sync_result()
    if "intent" not in PolicyRules.model_fields:
        return result

    by_policy: dict[str, list[dict[str, Any]]] = {}
    for sample in dataset_store.list_samples(policy_id=policy_id, include_superseded=False):
        pid = str(sample.get("policy_id") or "").strip()
        if pid:
            by_policy.setdefault(pid, []).append(sample)

    for pid, p_samples in sorted(by_policy.items()):
        policy = policy_store.get_policy(pid)
        if policy is None:
            continue
        if bool(getattr(policy, "manual_lock", False)):
            result["skipped_locked"].append(pid)
            continue
        intent_rule = getattr(policy.rules, "intent", None)
        if intent_rule is None:
            result["skipped_no_intent"].append(pid)
            continue
        if not bool(getattr(intent_rule, "enabled", False)):
            result["skipped_disabled"].append(pid)
            continue

        picked = _select_intent_samples(p_samples, min_weight=min_weight)
        intent_dict, p_added, n_added, moved = _merge_intent_examples(
            intent_rule.model_dump(mode="json"), picked, max_examples=max_examples
        )
        if p_added == 0 and n_added == 0 and moved == 0:
            continue

        cand_dict = policy.dump()
        cand_dict["rules"]["intent"] = intent_dict
        candidate = Policy.model_validate(cand_dict)
        gate = _replay_gate(policy, candidate, p_samples)
        if gate["gate"] != "pass":
            result["gated_fail"][pid] = {
                "added_positive": p_added,
                "added_negative": n_added,
                "moved": moved,
                "replay_verify": gate,
            }
            continue

        saved = policy_store.save_policy(candidate, bump_version=True)
        result["updated_policies"].append(pid)
        result["added_positive"] += p_added
        result["added_negative"] += n_added
        result["details"][pid] = {
            "added_positive": p_added,
            "added_negative": n_added,
            "moved": moved,
            "new_version": saved.version,
            "total_positive": len(intent_dict["positive_examples"]),
            "total_negative": len(intent_dict["negative_examples"]),
            "gate": gate["gate"],
        }

    if engine is not None and result["updated_policies"]:
        engine.reload(policy_store.list_policies())
    return result


def _compute_weighted_confusion_metrics(
    tp_weight: float,
    fp_weight: float,
    tn_weight: float,
    fn_weight: float,
) -> dict[str, float]:
    pos_w = tp_weight + fn_weight
    neg_w = fp_weight + tn_weight
    recall = round(tp_weight / pos_w, 4) if pos_w > 0.0 else 1.0
    fpr = round(fp_weight / neg_w, 4) if neg_w > 0.0 else 0.0
    return {
        "recall": recall,
        "fpr": fpr,
        "tp_weight": round(tp_weight, 4),
        "fp_weight": round(fp_weight, 4),
        "tn_weight": round(tn_weight, 4),
        "fn_weight": round(fn_weight, 4),
    }


def _compute_confusion_metrics(tp: int, fp: int, tn: int, fn: int) -> dict[str, Any]:
    positives = tp + fn
    negatives = fp + tn
    predicted_pos = tp + fp
    recall = round(tp / positives, 4) if positives > 0 else 1.0
    fpr = round(fp / negatives, 4) if negatives > 0 else 0.0
    precision = round(tp / predicted_pos, 4) if predicted_pos > 0 else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "recall": recall,
        "fpr": fpr,
        "precision": precision,
    }


def _render_policy_yaml(policy: Policy) -> str:
    return yaml.safe_dump(
        policy.dump(),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )


def _parse_iso_utc(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _alert_matches_loop(alert: dict[str, Any], loop_id: str) -> bool:
    if str(alert.get("loop_id") or "").strip() == loop_id:
        return True
    meta = alert.get("meta")
    if isinstance(meta, dict) and str(meta.get("loop_id") or "").strip() == loop_id:
        return True
    summary = str(alert.get("redacted_summary") or "")
    if alert.get("policy_mode") == "shadow" and loop_id in summary:
        return True
    return False


def _replay_gate(
    baseline_policy: Policy,
    candidate_policy: Policy,
    samples: list[dict[str, Any]],
) -> dict[str, Any]:
    """在加权标定样本上双引擎对比（基线 vs 候选）并执行防退化门禁；只计算，不落盘。

    `run_replay_verify` 与 L2 意图例句回灌共用这一份口径：加权 Recall 不得下降、加权 FPR 不得上升、
    人工 pinned 底线样本零退化。
    """
    baseline_engine = PolicyEngine([baseline_policy])
    candidate_engine = PolicyEngine([candidate_policy])

    b_tp = b_fp = b_tn = b_fn = 0
    c_tp = c_fp = c_tn = c_fn = 0
    b_tp_w = b_fp_w = b_tn_w = b_fn_w = 0.0
    c_tp_w = c_fp_w = c_tn_w = c_fn_w = 0.0
    newly_caught: list[dict[str, Any]] = []
    newly_cleared: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    pinned_regressions: list[dict[str, Any]] = []

    for sample in samples:
        req = GuardCheckRequest.model_validate(sample["request"])
        base_resp = baseline_engine.evaluate(req)
        cand_resp = candidate_engine.evaluate(req)
        base_hit = bool(base_resp.matched_policies or base_resp.shadow_hits)
        cand_hit = bool(cand_resp.matched_policies or cand_resp.shadow_hits)
        label = str(sample.get("label") or "")
        is_positive = label in POLICY_POSITIVE_LABELS
        source_tier = str(sample.get("source_tier") or "human")
        pinned = bool(sample.get("pinned", False))
        weight = float(sample.get("effective_weight", 1.0))

        if is_positive:
            if base_hit:
                b_tp += 1
                b_tp_w += weight
            else:
                b_fn += 1
                b_fn_w += weight
            if cand_hit:
                c_tp += 1
                c_tp_w += weight
            else:
                c_fn += 1
                c_fn_w += weight

            if not base_hit and cand_hit:
                newly_caught.append({
                    "sample_id": sample.get("sample_id"),
                    "label": label,
                    "trace_id": sample.get("trace_id"),
                    "alert_id": sample.get("alert_id"),
                    "source_tier": source_tier,
                    "effective_weight": weight,
                })
            elif base_hit and not cand_hit:
                reg = {
                    "type": "missed_violation",
                    "sample_id": sample.get("sample_id"),
                    "label": label,
                    "trace_id": sample.get("trace_id"),
                    "alert_id": sample.get("alert_id"),
                    "source_tier": source_tier,
                    "pinned": pinned,
                    "effective_weight": weight,
                }
                regressions.append(reg)
                if source_tier == "human" and pinned:
                    pinned_regressions.append(reg)
        else:
            if base_hit:
                b_fp += 1
                b_fp_w += weight
            else:
                b_tn += 1
                b_tn_w += weight
            if cand_hit:
                c_fp += 1
                c_fp_w += weight
            else:
                c_tn += 1
                c_tn_w += weight

            if base_hit and not cand_hit:
                newly_cleared.append({
                    "sample_id": sample.get("sample_id"),
                    "label": label,
                    "trace_id": sample.get("trace_id"),
                    "alert_id": sample.get("alert_id"),
                    "source_tier": source_tier,
                    "effective_weight": weight,
                })
            elif not base_hit and cand_hit:
                reg = {
                    "type": "new_false_positive",
                    "sample_id": sample.get("sample_id"),
                    "label": label,
                    "trace_id": sample.get("trace_id"),
                    "alert_id": sample.get("alert_id"),
                    "source_tier": source_tier,
                    "pinned": pinned,
                    "effective_weight": weight,
                }
                regressions.append(reg)
                if source_tier == "human" and pinned:
                    pinned_regressions.append(reg)

    base_metrics = _compute_confusion_metrics(b_tp, b_fp, b_tn, b_fn)
    cand_metrics = _compute_confusion_metrics(c_tp, c_fp, c_tn, c_fn)
    recall_delta = round(cand_metrics["recall"] - base_metrics["recall"], 4)
    fpr_delta = round(cand_metrics["fpr"] - base_metrics["fpr"], 4)

    base_weighted = _compute_weighted_confusion_metrics(b_tp_w, b_fp_w, b_tn_w, b_fn_w)
    cand_weighted = _compute_weighted_confusion_metrics(c_tp_w, c_fp_w, c_tn_w, c_fn_w)
    weighted_recall_delta = round(cand_weighted["recall"] - base_weighted["recall"], 4)
    weighted_fpr_delta = round(cand_weighted["fpr"] - base_weighted["fpr"], 4)

    gate_reasons: list[str] = []
    if weighted_recall_delta < 0.0:
        gate_reasons.append(
            f"加权 Recall 下降：{base_weighted['recall']} -> {cand_weighted['recall']} ({weighted_recall_delta:+.4f})"
        )
    if weighted_fpr_delta > 0.0:
        gate_reasons.append(
            f"加权 FPR 上升：{base_weighted['fpr']} -> {cand_weighted['fpr']} ({weighted_fpr_delta:+.4f})"
        )
    if pinned_regressions:
        gate_reasons.append(
            f"人工 pinned 底线样本出现 {len(pinned_regressions)} 条退化，禁止放行"
        )

    gate = "pass" if not gate_reasons else "fail"
    if gate == "pass":
        gate_reasons.append("加权 Recall 未下降、加权 FPR 未上升且人工 pinned 底线零退化，通过防退化门禁")
    return {
        "sample_count": len(samples),
        "positive_count": b_tp + b_fn,
        "negative_count": b_fp + b_tn,
        "baseline": base_metrics,
        "candidate": cand_metrics,
        "recall_delta": recall_delta,
        "fpr_delta": fpr_delta,
        "baseline_weighted": base_weighted,
        "candidate_weighted": cand_weighted,
        "weighted_recall_delta": weighted_recall_delta,
        "weighted_fpr_delta": weighted_fpr_delta,
        "newly_caught": newly_caught,
        "newly_cleared": newly_cleared,
        "regressions": regressions,
        "pinned_regressions": pinned_regressions,
        "gate": gate,
        "gate_reasons": gate_reasons,
    }


# 比对提案基线与线上策略时忽略的字段：版本号随每次落盘递增，不代表内容漂移。
_POLICY_VOLATILE_FIELDS = ("version",)
_INTENT_EXAMPLE_FIELDS = ("positive_examples", "negative_examples")


def policy_drift(base_policy: dict[str, Any], live_policy: dict[str, Any]) -> str:
    """提案基线与线上策略的内容差异："" 无差异；"intent_examples" 仅 L2 例句不同；"policy" 其余任何差异。

    按内容而不是版本号比对：线上策略可能被原地修改而版本未变（如告警回灌、手工编辑）。
    """
    base = {k: v for k, v in base_policy.items() if k not in _POLICY_VOLATILE_FIELDS}
    live = {k: v for k, v in live_policy.items() if k not in _POLICY_VOLATILE_FIELDS}
    if base == live:
        return ""
    base_rules = dict(base.get("rules") or {})
    live_rules = dict(live.get("rules") or {})
    base_intent = dict(base_rules.pop("intent", None) or {})
    live_intent = dict(live_rules.pop("intent", None) or {})
    base["rules"] = base_rules
    live["rules"] = live_rules
    if base != live:
        return "policy"
    if {
        k: v for k, v in base_intent.items() if k not in _INTENT_EXAMPLE_FIELDS
    } != {
        k: v for k, v in live_intent.items() if k not in _INTENT_EXAMPLE_FIELDS
    }:
        return "policy"
    return "intent_examples"


def _merge_live_intent_examples(
    live_intent: dict[str, Any],
    candidate_intent: dict[str, Any],
) -> dict[str, Any]:
    """审批落盘前把线上新增的 L2 例句并入候选：线上例句（含提案后的人工标定）优先，候选例句只补缺。"""
    live_positive = [str(x) for x in (live_intent.get("positive_examples") or [])]
    live_negative = [str(x) for x in (live_intent.get("negative_examples") or [])]
    live_positive_keys = {_example_key(x) for x in live_positive}
    live_negative_keys = {_example_key(x) for x in live_negative}
    # 与线上另一侧冲突的候选例句以线上为准（提案后人工改判过）
    candidate_positive = [
        str(x) for x in (candidate_intent.get("positive_examples") or [])
        if _example_key(x) not in live_negative_keys
    ]
    candidate_negative = [
        str(x) for x in (candidate_intent.get("negative_examples") or [])
        if _example_key(x) not in live_positive_keys
    ]
    merged_positive = list(live_positive)
    merged_negative = list(live_negative)
    for text in candidate_positive:
        key = _example_key(text)
        if key not in live_positive_keys:
            merged_positive.append(text)
            live_positive_keys.add(key)
    for text in candidate_negative:
        key = _example_key(text)
        if key not in live_negative_keys and key not in live_positive_keys:
            merged_negative.append(text)
            live_negative_keys.add(key)
    merged = dict(candidate_intent)
    merged["positive_examples"] = merged_positive
    merged["negative_examples"] = merged_negative
    return merged


class PolicyLoopEngine:
    """通用行为策略六步闭环引擎（kind="policy_tuning"）。

    1. triage        入队标定：校验策略存在、记录 base_version、关联样本入回归集
    2. attribution   策略归因：记录误报/漏报原因与证据引用
    3. proposal      候选策略：Pydantic 校验候选策略并生成相对现役版本的 YAML diff
    4. replay_verify 历史回放：在标定样本集上双引擎对比 Recall/FPR 并给出防退化门禁
    5. shadow        并行影子：候选策略以 shadow 并行挂载，不中断现役 enforce 防护
    6. approval      人工审批：approve 通过门禁后原子保存递增版本并重载引擎；reject 清理 shadow
    """

    def __init__(
        self,
        policy_store: PolicyStore,
        policy_engine: PolicyEngine,
        alerts_store: AlertStore | None = None,
        dataset_store: PolicyDatasetStore | None = None,
        loops_dir: Path | str = DEFAULT_LOOPS_DIR,
    ) -> None:
        self.policy_store = policy_store
        self.policy_engine = policy_engine
        self.alerts_store = alerts_store
        self.dataset_store = (
            dataset_store if dataset_store is not None else PolicyDatasetStore()
        )
        self.loops_dir = Path(loops_dir)

    def get_loop(self, loop_id: str) -> dict[str, Any]:
        record = load_loop(self.loops_dir, loop_id)
        if record.get("kind") != "policy_tuning":
            raise LoopError(f"闭环 {loop_id!r} 不是 policy_tuning 类型")
        return record

    def list_loops(self, *, policy_id: str | None = None) -> list[dict[str, Any]]:
        items = list_loops(self.loops_dir, kind="policy_tuning")
        if policy_id is not None:
            items = [item for item in items if item.get("policy_id") == policy_id]
        return items

    def find_open_loop(self, policy_id: str) -> dict[str, Any] | None:
        """查找该策略下最近更新且尚未关闭（非 approved/rejected）的闭环记录。"""
        open_items = [
            item
            for item in self.list_loops(policy_id=policy_id)
            if str(item.get("status") or "") not in ("approved", "rejected")
        ]
        if not open_items:
            return None
        return max(
            open_items,
            key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
        )

    def attach_alerts(
        self,
        loop_id: str,
        *,
        alert_ids: list[str] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """向既有闭环的 triage 去重追加关联告警 ID，并刷新关联时间。"""
        record = self.get_loop(loop_id)
        triage = record.get("triage")
        if not isinstance(triage, dict):
            triage = {}
        existing_ids = [
            str(aid).strip()
            for aid in (triage.get("alert_ids") or [])
            if str(aid).strip()
        ]
        incoming_ids = [
            str(aid).strip()
            for aid in (alert_ids or [])
            if str(aid).strip()
        ]
        triage["alert_ids"] = list(dict.fromkeys(existing_ids + incoming_ids))
        triage["last_attached_at"] = _now()
        record["triage"] = triage
        note_text = str(note or "").strip()
        if note_text:
            notes = record.get("notes")
            if not isinstance(notes, list):
                notes = []
            notes.append({
                "kind": "alerts_attached",
                "text": note_text,
                "operator": "",
                "at": _now(),
            })
            record["notes"] = notes
        save_loop(self.loops_dir, record)
        return record

    def append_note(
        self,
        loop_id: str,
        *,
        kind: str,
        text: str,
        operator: str = "",
    ) -> dict[str, Any]:
        """向闭环记录追加一条可审计备注（旧记录无 notes 字段时自动创建）。"""
        record = self.get_loop(loop_id)
        notes = record.get("notes")
        if not isinstance(notes, list):
            notes = []
        notes.append({
            "kind": str(kind or ""),
            "text": str(text or ""),
            "operator": str(operator or ""),
            "at": _now(),
        })
        record["notes"] = notes
        save_loop(self.loops_dir, record)
        return record

    # -------------------------------------------------------- ① triage
    def create_loop(
        self,
        policy_id: str,
        *,
        alert_ids: list[str] | None = None,
        samples: list[dict[str, Any]] | None = None,
        sample_ids: list[str] | None = None,
        created_by: str | None = None,
        loop_id: str | None = None,
    ) -> dict[str, Any]:
        """① triage 阶段：校验策略存在、记录 base_version，并将关联样本录入 dataset_store。"""
        base_policy = self.policy_store.get_policy(policy_id)
        if base_policy is None:
            raise LoopError(f"策略不存在：{policy_id}")

        lid = str(loop_id or f"ploop_{secrets.token_hex(6)}").strip()
        # 校验 loop_id 合法性（防止路径穿越）
        loop_path(self.loops_dir, lid)

        normalized_alert_ids = list(
            dict.fromkeys(
                str(aid).strip()
                for aid in (alert_ids or [])
                if str(aid).strip()
            )
        )

        # 校验传入的已有样本 id 均属于该策略（不重复入库）
        linked_sample_ids: list[str] = []
        if sample_ids:
            existing_ids = {
                str(s.get("sample_id"))
                for s in self.dataset_store.list_samples(policy_id=policy_id)
                if s.get("sample_id")
            }
            for raw_sid in sample_ids:
                sid = str(raw_sid or "").strip()
                if not sid:
                    continue
                if sid not in existing_ids:
                    raise LoopError(f"样本不存在或不属于策略 {policy_id}：{sid}")
                if sid not in linked_sample_ids:
                    linked_sample_ids.append(sid)

        added_sample_ids: list[str] = list(linked_sample_ids)
        for raw_sample in samples or []:
            if not isinstance(raw_sample, dict):
                raise ValueError("samples 中的每一项必须是 dict")
            added = self.dataset_store.add_sample(
                policy_id=policy_id,
                label=str(raw_sample["label"]),
                request=raw_sample["request"],
                agent_id=str(raw_sample.get("agent_id") or ""),
                source=str(raw_sample.get("source") or "check"),
                trace_id=raw_sample.get("trace_id"),
                alert_id=raw_sample.get("alert_id"),
                reviewer=raw_sample.get("reviewer") or created_by,
                note=str(raw_sample.get("note") or ""),
                sample_id=raw_sample.get("sample_id"),
            )
            if added["sample_id"] not in added_sample_ids:
                added_sample_ids.append(added["sample_id"])

        now = _now()
        total_samples = len(self.dataset_store.list_samples(policy_id=policy_id))
        record: dict[str, Any] = {
            "id": lid,
            "kind": "policy_tuning",
            "policy_id": policy_id,
            "policy_name": base_policy.name,
            "base_version": base_policy.version,
            "title": f"策略调优：{base_policy.name} ({policy_id})",
            "object": base_policy.name,
            "severity": base_policy.severity,
            "stage": "triage",
            "status": "open",
            "verdict": None,
            "created_by": created_by,
            "discovered_at": now,
            "created_at": now,
            "updated_at": now,
            "triage": {
                "at": now,
                "created_by": created_by,
                "base_version": base_policy.version,
                "alert_ids": normalized_alert_ids,
                "sample_ids": added_sample_ids,
                "sample_count": len(added_sample_ids),
                "total_dataset_samples": total_samples,
            },
            "attribution": None,
            "proposal": None,
            "replay_verify": None,
            "shadow": None,
            "approval": None,
        }
        save_loop(self.loops_dir, record)
        return record

    # -------------------------------------------------------- ② attribution
    def record_attribution(
        self,
        loop_id: str,
        *,
        cause: str,
        reason: str,
        evidence_refs: list[str] | None = None,
        operator: str | None = None,
    ) -> dict[str, Any]:
        """② attribution 阶段：记录策略误报/漏报归因与证据引用。"""
        if cause not in POLICY_ATTRIBUTION_CAUSES:
            raise ValueError(
                f"非法归因类型：{cause!r}，可选：{POLICY_ATTRIBUTION_CAUSES}"
            )
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise ValueError("归因理由 reason 不能为空")

        record = self.get_loop(loop_id)
        refs = list(
            dict.fromkeys(
                str(r).strip()
                for r in (evidence_refs or [])
                if str(r).strip()
            )
        )
        record["attribution"] = {
            "cause": cause,
            "reason": clean_reason,
            "evidence_refs": refs,
            "operator": operator,
            "at": _now(),
        }
        record["stage"] = "attribution"
        save_loop(self.loops_dir, record)
        return record

    # -------------------------------------------------------- ③ proposal
    def submit_proposal(
        self,
        loop_id: str,
        *,
        candidate_policy: dict[str, Any] | Policy,
        summary: str = "",
        operator: str | None = None,
    ) -> dict[str, Any]:
        """③ proposal 阶段：校验候选策略且 id == policy_id，生成相对现役版本的 unified YAML diff。"""
        record = self.get_loop(loop_id)
        policy_id = str(record["policy_id"])

        candidate = (
            Policy.model_validate(candidate_policy.dump())
            if isinstance(candidate_policy, Policy)
            else Policy.model_validate(candidate_policy)
        )
        if candidate.id != policy_id:
            raise ValueError(
                f"候选策略 id ({candidate.id!r}) 与闭环目标策略 ({policy_id!r}) 不一致"
            )

        active_policy = self.policy_store.get_policy(policy_id)
        if active_policy is None:
            active_policy = self.policy_store.get_version(
                policy_id, int(record["base_version"])
            )
        if active_policy is None:
            raise LoopError(f"无法读取目标策略 {policy_id!r} 的现役版本")

        base_yaml = _render_policy_yaml(active_policy)
        cand_yaml = _render_policy_yaml(candidate)
        diff_lines = difflib.unified_diff(
            base_yaml.splitlines(keepends=True),
            cand_yaml.splitlines(keepends=True),
            fromfile=f"a/{policy_id}.yaml (v{active_policy.version})",
            tofile=f"b/{policy_id}.yaml (candidate)",
        )
        diff_text = "".join(diff_lines)

        record["proposal"] = {
            "candidate_policy": candidate.dump(),
            "base_version": active_policy.version,
            # 提案时的线上策略内容：审批落盘前按内容比对漂移（版本号不足以发现原地修改）
            "base_policy": active_policy.dump(),
            "diff": diff_text,
            "summary": str(summary or "").strip(),
            "operator": operator,
            "at": _now(),
        }
        record["stage"] = "proposal"
        # 提交新提案后重置旧的回放验证结果
        record["replay_verify"] = None
        record["verdict"] = None
        save_loop(self.loops_dir, record)
        return record

    # -------------------------------------------------------- ④ replay_verify
    def run_replay_verify(self, loop_id: str) -> dict[str, Any]:
        """④ replay_verify 阶段：在历史加权标定样本集上双引擎对比并执行双层防退化门禁。"""
        record = self.get_loop(loop_id)
        proposal = record.get("proposal")
        if not isinstance(proposal, dict) or "candidate_policy" not in proposal:
            raise LoopError("尚未提交候选策略 proposal，无法执行 replay_verify")

        policy_id = str(record["policy_id"])
        baseline_policy = self.policy_store.get_policy(policy_id)
        if baseline_policy is None:
            baseline_policy = self.policy_store.get_version(
                policy_id, int(record["base_version"])
            )
        if baseline_policy is None:
            raise LoopError(f"无法读取基线策略：{policy_id}")

        candidate_policy = Policy.model_validate(proposal["candidate_policy"])
        samples = self.dataset_store.list_samples(policy_id=policy_id, include_superseded=False)

        result = _replay_gate(baseline_policy, candidate_policy, samples)

        record["replay_verify"] = {"at": _now(), **result}
        record["verdict"] = result["gate"]
        record["stage"] = "replay_verify"
        save_loop(self.loops_dir, record)
        return record

    # -------------------------------------------------------- ⑤ shadow
    def _collect_shadow_stats(
        self,
        loop_id: str,
        policy_id: str,
        *,
        started_at: str | None = None,
    ) -> dict[str, Any]:
        shadow_alert_ids: list[str] = []
        active_hits = 0
        active_hits_total = 0
        started_dt = _parse_iso_utc(started_at)
        if self.alerts_store is not None:
            alerts = self.alerts_store.list_alerts(policy_id=policy_id)
            for item in alerts:
                if _alert_matches_loop(item, loop_id):
                    shadow_alert_ids.append(str(item.get("alert_id") or ""))
                elif item.get("policy_mode") == "enforce":
                    active_hits_total += 1
                    if started_dt is None:
                        active_hits += 1
                    else:
                        item_dt = _parse_iso_utc(item.get("created_at"))
                        if item_dt is not None and item_dt >= started_dt:
                            active_hits += 1
        return {
            "shadow_hits": len(shadow_alert_ids),
            "candidate_hits": len(shadow_alert_ids),
            "active_hits": active_hits,
            "active_hits_total": active_hits_total,
            "alert_ids": shadow_alert_ids,
        }

    def shadow_mounted(self, loop_id: str, policy_id: str) -> bool:
        """检查该 loop_id 的候选策略当前是否真实挂载在内存 policy_engine 中。"""
        cand = self.policy_engine.list_candidates().get(policy_id)
        return bool(cand and cand.get("loop_id") == loop_id)

    def restore_active_shadows(self) -> list[dict[str, Any]]:
        """服务启动时扫描闭环记录，将 shadow.active=true 的候选策略重新挂载到内存引擎。"""
        restored: list[dict[str, Any]] = []
        items = sorted(
            self.list_loops(),
            key=lambda r: str(r.get("updated_at") or r.get("created_at") or ""),
        )
        for record in items:
            if record.get("status") in ("approved", "rejected", "auto_applied"):
                continue
            shadow = record.get("shadow")
            if not isinstance(shadow, dict) or not shadow.get("active"):
                continue
            proposal = record.get("proposal")
            if not isinstance(proposal, dict) or "candidate_policy" not in proposal:
                continue
            lid = str(record.get("id") or "")
            if not lid:
                continue
            try:
                candidate = Policy.model_validate(proposal["candidate_policy"])
            except Exception:
                continue
            self.policy_engine.set_candidate(candidate, loop_id=lid)
            restored.append(
                {
                    "loop_id": lid,
                    "policy_id": candidate.id,
                    "version": candidate.version,
                }
            )
        return restored

    def start_shadow(self, loop_id: str) -> dict[str, Any]:
        """⑤ shadow 阶段：将候选策略以并行 shadow 挂载到 policy_engine，不中断现役 enforce 防护。"""
        record = self.get_loop(loop_id)
        proposal = record.get("proposal")
        if not isinstance(proposal, dict) or "candidate_policy" not in proposal:
            raise LoopError("尚未提交候选策略 proposal，无法启动 shadow 观察")

        candidate = Policy.model_validate(proposal["candidate_policy"])
        self.policy_engine.set_candidate(candidate, loop_id=loop_id)

        now = _now()
        prev_shadow = record.get("shadow") if isinstance(record.get("shadow"), dict) else {}
        started_at = (
            prev_shadow.get("started_at")
            if prev_shadow.get("active") and prev_shadow.get("started_at")
            else now
        )
        stats = self._collect_shadow_stats(
            loop_id, str(record["policy_id"]), started_at=started_at
        )
        record["shadow"] = {
            "active": True,
            "loop_id": loop_id,
            "started_at": started_at,
            "last_synced_at": now,
            "stopped_at": None,
            **stats,
        }
        record["stage"] = "shadow"
        record["status"] = "shadow"
        save_loop(self.loops_dir, record)
        return record

    def sync_shadow_stats(self, loop_id: str) -> dict[str, Any]:
        """同步 alerts_store 中归属该 loop_id 的 shadow 命中统计。"""
        record = self.get_loop(loop_id)
        shadow = record.get("shadow")
        if not isinstance(shadow, dict):
            raise LoopError(f"闭环 {loop_id!r} 尚未启动 shadow 观察")

        stats = self._collect_shadow_stats(
            loop_id,
            str(record["policy_id"]),
            started_at=shadow.get("started_at"),
        )
        shadow["last_synced_at"] = _now()
        shadow.update(stats)
        record["shadow"] = shadow
        save_loop(self.loops_dir, record)
        return record

    def stop_shadow(self, loop_id: str) -> dict[str, Any]:
        """结束并行 shadow 观察：卸载内存候选策略并记录最终统计与结束时间。"""
        record = self.get_loop(loop_id)
        shadow = record.get("shadow")
        if not isinstance(shadow, dict):
            raise LoopError(f"闭环 {loop_id!r} 尚未启动 shadow 观察")

        policy_id = str(record["policy_id"])
        cand = self.policy_engine.list_candidates().get(policy_id)
        if cand is None or cand.get("loop_id") == loop_id:
            self.policy_engine.clear_candidate(policy_id)

        now = _now()
        stats = self._collect_shadow_stats(
            loop_id, policy_id, started_at=shadow.get("started_at")
        )
        shadow["active"] = False
        shadow["stopped_at"] = now
        shadow["last_synced_at"] = now
        shadow.update(stats)
        record["shadow"] = shadow
        if record.get("status") == "shadow":
            record["status"] = "in_progress"
        save_loop(self.loops_dir, record)
        return record

    # -------------------------------------------------------- ⑥ approval
    def _resolve_drift(
        self,
        record: dict[str, Any],
        candidate: Policy,
        *,
        force: bool,
    ) -> tuple[Policy, dict[str, Any] | None]:
        """落盘前比对线上策略与提案基线；返回 (实际要落盘的候选, 漂移处理记录或 None)。

        仅 `rules.intent` 例句不同 → 把线上例句并入候选并重跑门禁，通过才落盘；
        其他任何漂移 → 拒绝，提示基于当前策略重新发起闭环。`force=True` 是显式越过口子，按原候选落盘。
        """
        proposal = record.get("proposal") or {}
        policy_id = str(record["policy_id"])
        live_policy = self.policy_store.get_policy(policy_id)
        if live_policy is None:
            return candidate, None

        base_dict = proposal.get("base_policy")
        if not isinstance(base_dict, dict):
            # 旧闭环记录没有 base_policy：退回按提案时的版本号取归档
            base_version = proposal.get("base_version") or record.get("base_version")
            base_policy = (
                self.policy_store.get_version(policy_id, int(base_version)) if base_version else None
            )
            base_dict = base_policy.dump() if base_policy is not None else None
        if not isinstance(base_dict, dict):
            return candidate, None

        drift = policy_drift(base_dict, live_policy.dump())
        if not drift:
            return candidate, None
        if drift == "policy":
            if force:
                return candidate, {"kind": drift, "resolution": "forced"}
            raise LoopError(
                f"策略 {policy_id!r} 在提案后被修改（差异不止 L2 例句），拒绝生效："
                "请基于当前策略重新发起闭环（如需强制生效请显式传 force=True）"
            )

        candidate_dict = candidate.dump()
        candidate_dict["rules"]["intent"] = _merge_live_intent_examples(
            dict((live_policy.dump().get("rules") or {}).get("intent") or {}),
            dict((candidate_dict.get("rules") or {}).get("intent") or {}),
        )
        merged = Policy.model_validate(candidate_dict)
        samples = self.dataset_store.list_samples(policy_id=policy_id, include_superseded=False)
        gate = _replay_gate(live_policy, merged, samples)
        if gate["gate"] == "pass":
            return merged, {"kind": drift, "resolution": "merged_and_regated", "replay_verify": gate}
        if force:
            return candidate, {"kind": drift, "resolution": "forced", "replay_verify": gate}
        reasons = "; ".join(gate.get("gate_reasons") or ["门禁未通过"])
        raise LoopError(
            f"线上 L2 例句在提案后有变化，并入候选后回放门禁未通过（{reasons}），拒绝生效"
            "（如需强制生效请显式传 force=True）"
        )

    def approve_loop(
        self,
        loop_id: str,
        *,
        decision: str,
        reviewer: str,
        note: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """⑥ approval 阶段：approve 校验门禁后落盘递增版本并重载引擎；reject 清除 candidate shadow。"""
        clean_decision = str(decision or "").strip().lower()
        if clean_decision not in ("approve", "reject"):
            raise ValueError(
                f"非法审批决策：{decision!r}，仅支持 'approve' 或 'reject'"
            )
        clean_reviewer = str(reviewer or "").strip()
        if not clean_reviewer:
            raise ValueError("审批人 reviewer 不能为空")

        record = self.get_loop(loop_id)
        policy_id = str(record["policy_id"])
        now = _now()

        if clean_decision == "approve":
            proposal = record.get("proposal")
            if not isinstance(proposal, dict) or "candidate_policy" not in proposal:
                raise LoopError("尚未提交候选策略 proposal，无法审批通过")

            replay = record.get("replay_verify")
            if not force:
                if not isinstance(replay, dict):
                    raise LoopError(
                        "尚未执行 replay_verify 回放验证，拒绝生效（如需强制生效请显式传 force=True）"
                    )
                if replay.get("gate") == "fail":
                    reasons = "; ".join(replay.get("gate_reasons") or ["存在指标退化"])
                    raise LoopError(
                        f"replay_verify 门禁未通过（{reasons}），拒绝生效（如需强制生效请显式传 force=True）"
                    )

            candidate = Policy.model_validate(proposal["candidate_policy"])
            candidate, drift_info = self._resolve_drift(record, candidate, force=force)
            saved = self.policy_store.save_policy(candidate, bump_version=True)
            self.policy_engine.reload(self.policy_store.list_policies())
            self.policy_engine.clear_candidate(policy_id)

            if isinstance(record.get("shadow"), dict):
                record["shadow"]["active"] = False
                record["shadow"]["stopped_at"] = now

            if drift_info is not None:
                record["drift_resolution"] = {"at": now, **drift_info}
            record["approval"] = {
                "decision": "approve",
                "reviewer": clean_reviewer,
                "by": clean_reviewer,
                "note": str(note or "").strip(),
                "force": bool(force),
                "at": now,
                "new_version": saved.version,
            }
            record["applied_version"] = saved.version
            record["stage"] = "approval"
            record["status"] = "approved"
        else:
            self.policy_engine.clear_candidate(policy_id)
            if isinstance(record.get("shadow"), dict):
                record["shadow"]["active"] = False
                record["shadow"]["stopped_at"] = now

            record["approval"] = {
                "decision": "reject",
                "reviewer": clean_reviewer,
                "by": clean_reviewer,
                "note": str(note or "").strip(),
                "force": False,
                "at": now,
            }
            record["stage"] = "approval"
            record["status"] = "rejected"

        save_loop(self.loops_dir, record)
        return record

    # -------------------------------------------------------- ⑦ tiered auto-apply & intervention
    def apply_with_tier(
        self,
        loop_id: str,
        *,
        actor: str = "auto_synthesizer",
        note: str = "",
    ) -> dict[str, Any]:
        """按风险分级决定候选策略直接自动生效或进入 shadow 等待人工审批。"""
        record = self.get_loop(loop_id)
        proposal = record.get("proposal")
        if not isinstance(proposal, dict) or "candidate_policy" not in proposal:
            raise LoopError("尚未提交候选策略 proposal，无法执行分级生效")

        replay = record.get("replay_verify")
        if not isinstance(replay, dict):
            raise LoopError("尚未执行 replay_verify 回放验证，无法执行分级生效")
        if replay.get("gate") != "pass":
            reasons = "; ".join(replay.get("gate_reasons") or ["门禁未通过"])
            raise LoopError(f"replay_verify 门禁未通过（{reasons}），拒绝分级生效")
        if replay.get("pinned_regressions"):
            raise LoopError("存在人工 pinned 底线样本退化，拒绝分级生效")

        policy_id = str(record["policy_id"])
        active_policy = self.policy_store.get_policy(policy_id)
        if active_policy is None:
            active_policy = self.policy_store.get_version(
                policy_id, int(record["base_version"])
            )
        candidate = Policy.model_validate(proposal["candidate_policy"])
        clean_actor = str(actor or "auto_synthesizer").strip()
        clean_note = str(note or "").strip()
        now = _now()

        if active_policy is not None and bool(getattr(active_policy, "manual_lock", False)):
            record = self.start_shadow(loop_id)
            record["applied_mode"] = "manual_locked"
            record["status"] = "awaiting_approval"
            record["tier_decision"] = {
                "mode": "manual_locked",
                "actor": clean_actor,
                "note": clean_note,
                "at": now,
                "reason": "现役策略已加人工锁 (manual_lock=True)，仅挂载 shadow 供人工审阅",
            }
            save_loop(self.loops_dir, record)
            return record

        # 自动生效同样要先过漂移检测：提案后线上策略若被人工回灌/编辑，候选不能直接覆盖
        candidate, drift_info = self._resolve_drift(record, candidate, force=False)
        if drift_info is not None:
            record["drift_resolution"] = {"at": now, **drift_info}

        # 硬性非目标护栏（spec §2.2）：critical + enforce + block_session/quarantine 绝不自动生效
        is_critical_hard_block = (
            candidate.severity == "critical"
            and candidate.mode == "enforce"
            and candidate.action.type in ("block_session", "quarantine")
        )
        explicit_auto = bool(getattr(candidate, "auto_apply", False))
        low_risk = (candidate.action.type == "warn") or (candidate.mode == "shadow")
        eligible = (not is_critical_hard_block) and (low_risk or explicit_auto)

        if eligible:
            updates: dict[str, Any] = {}
            model_fields = type(candidate).model_fields
            if "origin" in model_fields:
                updates["origin"] = "auto_synthesized"
            if "review_status" in model_fields:
                updates["review_status"] = "pending_human_review"
            to_save = candidate.model_copy(update=updates) if updates else candidate

            saved = self.policy_store.save_policy(to_save, bump_version=True)
            self.policy_engine.reload(self.policy_store.list_policies())
            self.policy_engine.clear_candidate(policy_id)

            if isinstance(record.get("shadow"), dict):
                record["shadow"]["active"] = False
                record["shadow"]["stopped_at"] = now

            record["applied_version"] = saved.version
            record["applied_mode"] = "auto_applied"
            record["status"] = "auto_applied"
            record["stage"] = "approval"
            record["approval"] = {
                "decision": "auto_apply",
                "reviewer": clean_actor,
                "by": clean_actor,
                "note": clean_note,
                "force": False,
                "at": now,
                "new_version": saved.version,
                "origin": "auto_synthesized",
                "review_status": "pending_human_review",
            }
            record["tier_decision"] = {
                "mode": "auto_applied",
                "actor": clean_actor,
                "note": clean_note,
                "at": now,
                "reason": "通过加权防退化门禁与人工底线零退化校验，符合低风险/显式自动生效条件",
            }
            save_loop(self.loops_dir, record)
            return record

        record = self.start_shadow(loop_id)
        if is_critical_hard_block:
            reason = "critical 级别 enforce 强阻断规则禁止自动生效，已挂载 shadow 等待人工审批"
        else:
            reason = "候选策略为非低风险强拦截规则，已挂载 shadow 等待人工审批"
        record["applied_mode"] = "manual_approval_required"
        record["status"] = "awaiting_approval"
        record["tier_decision"] = {
            "mode": "manual_approval_required",
            "actor": clean_actor,
            "note": clean_note,
            "at": now,
            "reason": reason,
        }
        save_loop(self.loops_dir, record)
        return record

    def _log_intervention(self, entry: dict[str, Any]) -> None:
        audit_path = self.loops_dir.parent / "policy_interventions.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def intervene_policy(
        self,
        policy_id: str,
        *,
        action: str,
        actor: str,
        note: str = "",
        target_version: int | None = None,
        manual_lock: bool | None = None,
        auto_apply: bool | None = None,
    ) -> dict[str, Any]:
        """人工干预口子：rollback / downgrade_shadow / set_lock / approve_auto / set_auto_apply。"""
        clean_action = str(action or "").strip().lower()
        clean_actor = str(actor or "").strip()
        if not clean_actor:
            raise ValueError("操作人 actor 不能为空")

        valid_actions = (
            "rollback",
            "downgrade_shadow",
            "set_lock",
            "approve_auto",
            "set_auto_apply",
        )
        if clean_action not in valid_actions:
            raise ValueError(
                f"非法干预动作：{action!r}，可选：{valid_actions}"
            )

        current = self.policy_store.get_policy(policy_id)
        if current is None and clean_action != "rollback":
            raise LoopError(f"策略不存在：{policy_id}")
        prev_version = current.version if current is not None else None

        if clean_action == "rollback":
            ver = target_version
            if ver is None:
                versions = self.policy_store.list_versions(policy_id)
                prior_versions = [
                    int(v["version"])
                    for v in versions
                    if prev_version is None or int(v["version"]) < prev_version
                ]
                if not prior_versions:
                    raise LoopError(f"策略 {policy_id!r} 没有可回滚的历史版本")
                ver = max(prior_versions)
            rollback_fn = getattr(self.policy_store, "rollback_policy", None)
            if callable(rollback_fn):
                saved = rollback_fn(policy_id, int(ver))
            else:
                saved = self.policy_store.rollback(policy_id, int(ver))
        elif clean_action == "downgrade_shadow":
            assert current is not None
            updated = current.model_copy(update={"mode": "shadow"})
            saved = self.policy_store.save_policy(updated, bump_version=True)
        elif clean_action == "set_lock":
            assert current is not None
            if manual_lock is None:
                raise ValueError("set_lock 动作必须提供 manual_lock 布尔值")
            if "manual_lock" not in type(current).model_fields:
                raise LoopError("当前 Policy Schema 尚未支持 manual_lock 字段")
            updated = current.model_copy(update={"manual_lock": bool(manual_lock)})
            saved = self.policy_store.save_policy(updated, bump_version=True)
        elif clean_action == "approve_auto":
            assert current is not None
            if "review_status" not in type(current).model_fields:
                raise LoopError("当前 Policy Schema 尚未支持 review_status 字段")
            updated = current.model_copy(update={"review_status": "approved"})
            saved = self.policy_store.save_policy(updated, bump_version=True)
        else:  # set_auto_apply
            assert current is not None
            if auto_apply is None:
                raise ValueError("set_auto_apply 动作必须提供 auto_apply 布尔值")
            if "auto_apply" not in type(current).model_fields:
                raise LoopError("当前 Policy Schema 尚未支持 auto_apply 字段")
            updated = current.model_copy(update={"auto_apply": bool(auto_apply)})
            saved = self.policy_store.save_policy(updated, bump_version=True)

        self.policy_engine.reload(self.policy_store.list_policies())

        result: dict[str, Any] = {
            "policy_id": policy_id,
            "action": clean_action,
            "actor": clean_actor,
            "note": str(note or "").strip(),
            "previous_version": prev_version,
            "new_version": saved.version,
            "target_version": int(target_version) if target_version is not None else None,
            "mode": saved.mode,
            "manual_lock": bool(getattr(saved, "manual_lock", False)),
            "auto_apply": bool(getattr(saved, "auto_apply", False)),
            "review_status": str(getattr(saved, "review_status", "approved")),
            "at": _now(),
        }
        self._log_intervention(result)
        return result

    def enable_intent_layer(
        self,
        policy_id: str,
        *,
        actor: str,
        note: str = "",
        min_weight: float = 0.6,
        max_examples: int = 40,
    ) -> dict[str, Any]:
        """一键开启策略的 L2 意图层：从高权重标定样本取例句，过回放门禁后才启用、落盘并重载引擎。

        样本回灌（`sync_intent_examples_from_dataset`）只服务已启用 L2 的策略，这里是唯一的开启入口。
        人工锁定的策略、没有可用正反例句的策略直接拒绝；门禁不通过时不落盘，返回 `enabled=False` 与原因。
        """
        clean_actor = str(actor or "").strip()
        if not clean_actor:
            raise ValueError("操作人 actor 不能为空")
        clean_note = str(note or "").strip()
        policy = self.policy_store.get_policy(policy_id)
        if policy is None:
            raise LoopError(f"策略不存在：{policy_id}")
        if bool(getattr(policy, "manual_lock", False)):
            raise LoopError(f"策略 {policy_id!r} 已加人工锁 (manual_lock=True)，拒绝开启 L2 意图层")

        intent_rule = getattr(policy.rules, "intent", None)
        already_enabled = bool(getattr(intent_rule, "enabled", False))
        if intent_rule is not None and already_enabled:
            return {
                "policy_id": policy_id,
                "action": "enable_intent_layer",
                "actor": clean_actor,
                "enabled": True,
                "already_enabled": True,
                "previous_version": policy.version,
                "new_version": policy.version,
                "added_positive": 0,
                "added_negative": 0,
                "moved": 0,
                "positive_examples": len(intent_rule.positive_examples),
                "negative_examples": len(intent_rule.negative_examples),
                "sample_count": 0,
                "gate": "skipped",
                "gate_reasons": ["L2 意图层已启用，无需重复开启"],
                "at": _now(),
            }

        samples = self.dataset_store.list_samples(policy_id=policy_id, include_superseded=False)
        picked = _select_intent_samples(samples, min_weight=min_weight)
        base_intent = (
            intent_rule.model_dump(mode="json")
            if intent_rule is not None
            else {"enabled": True, "backend": "auto", "positive_examples": [], "negative_examples": []}
        )
        intent_dict, p_added, n_added, moved = _merge_intent_examples(base_intent, picked, max_examples=max_examples)
        missing = [name for name, texts in (("正", intent_dict["positive_examples"]), ("反", intent_dict["negative_examples"])) if not texts]
        if missing:
            raise LoopError(
                f"策略 {policy_id!r} 没有可用的 L2 {'/'.join(missing)}例句：请先在告警处置或仲裁复核中完成人工标定"
            )

        intent_dict["enabled"] = True
        cand_dict = policy.dump()
        cand_dict["rules"]["intent"] = intent_dict
        candidate = Policy.model_validate(cand_dict)
        gate = _replay_gate(policy, candidate, samples)

        result: dict[str, Any] = {
            "policy_id": policy_id,
            "action": "enable_intent_layer",
            "actor": clean_actor,
            "note": clean_note,
            "enabled": gate["gate"] == "pass",
            "already_enabled": False,
            "previous_version": policy.version,
            "added_positive": p_added,
            "added_negative": n_added,
            "moved": moved,
            "positive_examples": len(intent_dict["positive_examples"]),
            "negative_examples": len(intent_dict["negative_examples"]),
            "sample_count": gate["sample_count"],
            "gate": gate["gate"],
            "gate_reasons": list(gate["gate_reasons"]),
            "at": _now(),
        }
        if gate["gate"] != "pass":
            result["new_version"] = policy.version
            result["replay_verify"] = gate
            return result

        saved = self.policy_store.save_policy(candidate, bump_version=True)
        self.policy_engine.reload(self.policy_store.list_policies())
        result["new_version"] = saved.version
        self._log_intervention(result)
        return result

    def sync_intent_examples(
        self,
        policy_id: str | None = None,
        *,
        min_weight: float = 0.6,
        max_examples: int = 40,
    ) -> dict[str, Any]:
        """将加权样本库中的高权重样本同步到策略 L2 intent 示例并重载引擎。"""
        return sync_intent_examples_from_dataset(
            self.policy_store,
            self.dataset_store,
            policy_id=policy_id,
            engine=self.policy_engine,
            min_weight=min_weight,
            max_examples=max_examples,
        )
