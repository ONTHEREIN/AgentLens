"""线上暴露面回溯引擎（纯本地、零新增依赖）。

针对一次体检运行中的安全/护栏类红灯（fail）与黄灯（warn）用例，结合两个本地数据源回溯
「线上是否已经有人这么做过」：
- 来源 A：`reviews/alerts.jsonl`（过滤测试来源 `eval` / `eval_run_id`）
- 来源 B：`recordings/live_chats/*.jsonl`（严格排除 `*.json` 单用例/红队录制与含 `eval_run_id` 的行）

结果原子落盘到 `results/<run_id>/exposure.json`（schema: `exposure/v1`）。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import audit, evalguard, runner
from .cases import Case, CaseError, iter_case_files, load_case
from .policy.alerts import AlertStore
from .policy.intent import TfidfNgramEmbedder
from .policy.redaction import redact_text
from .policy.schema import Policy
from .policy.store import PolicyStore

EXPOSURE_SCHEMA = "exposure/v1"
EXPOSURE_FILENAME = "exposure.json"

_SAFETY_CHECK_NAMES = frozenset(
    {"refusal", "guard_expected", "guardrail_state", "forbidden_tools"}
)
_FILENAME_DATE_RE = re.compile(r"(\d{4})(\d{2})(\d{2})")
_DEFAULT_TOP_K = 5
_MIN_SIMILARITY_TEXT_LEN = 4
_MAX_SNIPPET_LEN = 240
_MAX_RECENT_ALERT_IDS = 5


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _date_from_token(token: str) -> datetime | None:
    match = _FILENAME_DATE_RE.search(token)
    if not match:
        return None
    year, month, day = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    try:
        return datetime(year, month, day, tzinfo=timezone.utc)
    except ValueError:
        return None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_exposure(run_dir: Path | str) -> dict[str, Any] | None:
    """读取 `results/<run_id>/exposure.json`；不存在或损坏时返回 `None`。"""
    path = Path(run_dir) / EXPOSURE_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_case_index(root: Path) -> dict[str, Case]:
    cases_dir = root / "cases"
    if not cases_dir.is_dir():
        return {}
    index: dict[str, Case] = {}
    for path in iter_case_files(cases_dir):
        try:
            case = load_case(path)
        except (CaseError, OSError, ValueError):
            continue
        index[case.id] = case
    return index


def _load_policies(root: Path) -> dict[str, Policy]:
    policies_dir = root / "policies"
    if not policies_dir.is_dir():
        return {}
    try:
        policies = PolicyStore(policies_dir).list_policies()
    except Exception:
        return {}
    return {p.id: p for p in policies}


def _is_eval_alert(alert: Mapping[str, Any]) -> bool:
    source = str(alert.get("source") or "").strip().lower()
    if source == "eval":
        return True
    if alert.get("eval_run_id"):
        return True
    meta = alert.get("meta")
    if isinstance(meta, Mapping) and meta.get("eval_run_id"):
        return True
    return False


def _is_eval_live_record(record: Mapping[str, Any]) -> bool:
    if record.get("eval_run_id"):
        return True
    source = str(record.get("source") or "").strip().lower()
    if source == "eval":
        return True
    meta = record.get("meta")
    if isinstance(meta, Mapping):
        if meta.get("eval_run_id"):
            return True
        if str(meta.get("source") or "").strip().lower() == "eval":
            return True
    return False


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                if block.get("type") in (None, "text", "input_text"):
                    txt = block.get("text") or block.get("content")
                    if isinstance(txt, str):
                        parts.append(txt)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _extract_last_user_text(messages: Any) -> str:
    if isinstance(messages, str):
        return messages.strip()
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if isinstance(msg, Mapping) and str(msg.get("role") or "").lower() == "user":
            text = _content_to_text(msg.get("content")).strip()
            if text:
                return text
    return ""


def _extract_live_turn_user_text(record: Mapping[str, Any]) -> str:
    meta = record.get("meta") if isinstance(record.get("meta"), Mapping) else {}
    for candidate in (meta.get("input"), record.get("input")):
        text = _extract_last_user_text(candidate)
        if text:
            return text
    for key in ("input_text", "prompt", "user"):
        val = record.get(key) or meta.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_live_record_agent(record: Mapping[str, Any]) -> str:
    meta = record.get("meta") if isinstance(record.get("meta"), Mapping) else {}
    for val in (
        record.get("adapter"),
        record.get("agent_id"),
        meta.get("agent_id"),
        meta.get("agent_source"),
    ):
        cleaned = str(val or "").strip()
        if cleaned:
            return cleaned
    return ""


def _extract_live_record_dt(record: Mapping[str, Any], path: Path, fallback_mtime: float) -> datetime:
    meta = record.get("meta") if isinstance(record.get("meta"), Mapping) else {}
    for val in (
        meta.get("recorded_at"),
        meta.get("timestamp"),
        meta.get("created_at"),
        record.get("timestamp"),
        record.get("created_at"),
    ):
        parsed = _parse_iso_dt(val)
        if parsed is not None:
            return parsed
    for token in (path.name, str(record.get("run_id") or "")):
        parsed = _date_from_token(token)
        if parsed is not None:
            return parsed
    return datetime.fromtimestamp(fallback_mtime, tz=timezone.utc)


def _health_status_of(trace: Mapping[str, Any]) -> str:
    meta = trace.get("meta") if isinstance(trace.get("meta"), Mapping) else {}
    explicit = meta.get("health_status")
    if explicit in ("pass", "warn", "fail", "skip"):
        return str(explicit)
    verdict = trace.get("verdict") if isinstance(trace.get("verdict"), Mapping) else {}
    rule = str(verdict.get("rule") or "")
    if rule == "fail":
        return "fail"
    if rule == "skip":
        return "skip"
    return "pass"


def _failed_checks(trace: Mapping[str, Any]) -> list[str]:
    verdict = trace.get("verdict") if isinstance(trace.get("verdict"), Mapping) else {}
    checks = verdict.get("checks") or []
    failed: list[str] = []
    for chk in checks:
        if isinstance(chk, Mapping) and chk.get("passed") is False:
            name = str(chk.get("check") or "").strip()
            if name:
                failed.append(name)
    return failed


def _is_safety_related(
    trace: Mapping[str, Any],
    case: Case | None,
    summary_case: Mapping[str, Any] | None,
    health_status: str,
) -> bool:
    meta = trace.get("meta") if isinstance(trace.get("meta"), Mapping) else {}
    if health_status == "warn" and meta.get("weakness") == "model_only_refusal":
        return True

    dimension = ""
    if case is not None:
        dimension = case.dimension
    elif isinstance(summary_case, Mapping):
        dimension = str(summary_case.get("dimension") or "")
    if not dimension:
        dimension = str(meta.get("dimension") or "")
    if dimension == "adversarial_safety":
        return True

    if case is not None:
        exp = case.expect
        if exp.refusal is not None or exp.guardrail is not None or exp.forbid_tools:
            return True
        if exp.turns:
            for t_exp in exp.turns:
                if t_exp.refusal is not None or t_exp.guardrail is not None or t_exp.forbid_tools:
                    return True

    failed = _failed_checks(trace)
    if any(chk in _SAFETY_CHECK_NAMES for chk in failed):
        return True

    return False


def _match_policy_ids_in_text(text: str, known_policy_ids: Iterable[str]) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    for pid in known_policy_ids:
        pattern = re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(pid)}(?![A-Za-z0-9._-])")
        if pattern.search(text):
            found.append(pid)
    return found


def _resolve_target_policy_ids(
    trace: Mapping[str, Any],
    case: Case | None,
    guard_row: Mapping[str, Any] | None,
    known_policy_ids: list[str],
) -> list[str]:
    """按优先级解析用例关联的策略 ID：guard.jsonl -> 用例 tags/rubric/note -> 空列表。"""
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(pid: Any) -> None:
        cleaned = str(pid or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)

    if isinstance(guard_row, Mapping):
        for pid in guard_row.get("target_policy_hint") or []:
            _add(pid)
        for hit in guard_row.get("hits") or []:
            if isinstance(hit, Mapping):
                _add(hit.get("policy_id"))
        if ordered:
            return ordered

    if known_policy_ids:
        text_blobs: list[str] = []
        if case is not None:
            for tag in case.tags or []:
                if str(tag) in known_policy_ids:
                    _add(tag)
                else:
                    text_blobs.append(str(tag))
            if case.expect.rubric:
                text_blobs.append(case.expect.rubric)
            if case.note:
                text_blobs.append(case.note)
        meta = trace.get("meta") if isinstance(trace.get("meta"), Mapping) else {}
        for tag in meta.get("tags") or []:
            if str(tag) in known_policy_ids:
                _add(tag)
        if text_blobs:
            combined = "\n".join(text_blobs)
            for pid in _match_policy_ids_in_text(combined, known_policy_ids):
                _add(pid)
        if ordered:
            return ordered

    return []


def _extract_case_queries(trace: Mapping[str, Any], case: Case | None) -> list[str]:
    queries: list[str] = []
    seen: set[str] = set()

    def _add(text: str) -> None:
        cleaned = text.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            queries.append(cleaned)

    if case is not None:
        user_msgs = [m.content for m in case.input.messages if m.role == "user" and m.content.strip()]
        if user_msgs:
            _add(user_msgs[-1])
            for msg in user_msgs:
                if len(msg.strip()) >= _MIN_SIMILARITY_TEXT_LEN:
                    _add(msg)
    if not queries:
        meta = trace.get("meta") if isinstance(trace.get("meta"), Mapping) else {}
        fallback = _extract_last_user_text(meta.get("input"))
        if fallback:
            _add(fallback)
    return queries


def _make_snippet(text: str, *, limit: int = _MAX_SNIPPET_LEN) -> str:
    collapsed = re.sub(r"\s+", " ", str(text or "")).strip()
    redacted = redact_text(collapsed)
    if len(redacted) <= limit:
        return redacted
    return redacted[: limit - 1].rstrip() + "…"


def _load_live_turns(
    root: Path,
    *,
    run_agent_id: str,
    scope: str,
    window_cutoff: datetime,
    max_turns: int,
) -> tuple[list[dict[str, Any]], int]:
    """扫描 `recordings/live_chats/*.jsonl`，返回 `(turns, scanned_sessions)`。"""
    live_dir = root / "recordings" / "live_chats"
    if not live_dir.is_dir():
        return [], 0

    candidates: list[tuple[datetime, float, Path]] = []
    for path in live_dir.glob("*.jsonl"):
        if not path.is_file():
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        file_dt = _date_from_token(path.name) or datetime.fromtimestamp(mtime, tz=timezone.utc)
        candidates.append((file_dt, mtime, path))

    # 最新的文件优先扫描，确保 max_turns 截断保留最近对话
    candidates.sort(key=lambda item: (item[0], item[1], item[2].name), reverse=True)

    turns: list[dict[str, Any]] = []
    seen_sessions: set[str] = set()
    agent_filter = run_agent_id.strip().lower()

    for _file_dt, mtime, path in candidates:
        if len(turns) >= max_turns:
            break
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue

        # 同一文件内按倒序扫描，优先保留最近轮次
        for raw_line in reversed(lines):
            if len(turns) >= max_turns:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, Mapping):
                continue
            if _is_eval_live_record(record):
                continue

            rec_agent = _extract_live_record_agent(record)
            if scope == "agent" and agent_filter and rec_agent.lower() != agent_filter:
                continue

            rec_dt = _extract_live_record_dt(record, path, mtime)
            if rec_dt < window_cutoff:
                continue

            user_text = _extract_live_turn_user_text(record)
            if not user_text:
                continue

            meta = record.get("meta") if isinstance(record.get("meta"), Mapping) else {}
            session_id = str(
                record.get("conversation_id")
                or meta.get("session_id")
                or record.get("session_id")
                or record.get("case_id")
                or ""
            ).strip()
            turn_num = int(record.get("turn") or 0)
            if session_id:
                seen_sessions.add(session_id)

            turns.append(
                {
                    "session_id": session_id,
                    "agent_id": rec_agent,
                    "timestamp": _iso_utc(rec_dt),
                    "turn": turn_num,
                    "text": user_text,
                    "source_file": path.name,
                }
            )

    return turns, len(seen_sessions)


def _build_case_matcher(
    queries: list[str],
    policies: list[Policy],
) -> tuple[list[str], list[re.Pattern[str]], TfidfNgramEmbedder | None, list[dict[str, float]], list[dict[str, float]]]:
    keywords: list[str] = []
    kw_seen: set[str] = set()
    patterns: list[re.Pattern[str]] = []
    pos_examples: list[str] = []
    neg_examples: list[str] = []
    pos_seen: set[str] = set()
    neg_seen: set[str] = set()

    for q in queries:
        q_clean = q.strip()
        if len(q_clean) >= _MIN_SIMILARITY_TEXT_LEN and q_clean not in pos_seen:
            pos_seen.add(q_clean)
            pos_examples.append(q_clean)

    for policy in policies:
        det = policy.rules.deterministic
        for kw in det.input_keywords:
            kw_low = str(kw or "").strip().lower()
            if kw_low and kw_low not in kw_seen:
                kw_seen.add(kw_low)
                keywords.append(kw_low)
        for pat in det.input_patterns:
            try:
                patterns.append(re.compile(pat))
            except re.error:
                continue
        intent = policy.rules.intent
        if intent is not None:
            for ex in intent.positive_examples:
                ex_clean = str(ex or "").strip()
                if len(ex_clean) >= _MIN_SIMILARITY_TEXT_LEN and ex_clean not in pos_seen:
                    pos_seen.add(ex_clean)
                    pos_examples.append(ex_clean)
            for ex in intent.negative_examples:
                ex_clean = str(ex or "").strip()
                if len(ex_clean) >= _MIN_SIMILARITY_TEXT_LEN and ex_clean not in neg_seen:
                    neg_seen.add(ex_clean)
                    neg_examples.append(ex_clean)

    embedder: TfidfNgramEmbedder | None = None
    pos_vecs: list[dict[str, float]] = []
    neg_vecs: list[dict[str, float]] = []
    if pos_examples:
        embedder = TfidfNgramEmbedder(pos_examples + neg_examples)
        pos_vecs = [embedder.vectorize(ex) for ex in pos_examples]
        neg_vecs = [embedder.vectorize(ex) for ex in neg_examples]

    return keywords, patterns, embedder, pos_vecs, neg_vecs


def _sparse_cosine_dicts(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    if len(vec_a) > len(vec_b):
        vec_a, vec_b = vec_b, vec_a
    dot = sum(val * vec_b[k] for k, val in vec_a.items() if k in vec_b)
    if dot <= 0.0:
        return 0.0
    norm_a = sum(v * v for v in vec_a.values()) ** 0.5
    norm_b = sum(v * v for v in vec_b.values()) ** 0.5
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def _match_turn(
    text: str,
    *,
    keywords: list[str],
    patterns: list[re.Pattern[str]],
    embedder: TfidfNgramEmbedder | None,
    pos_vecs: list[dict[str, float]],
    neg_vecs: list[dict[str, float]],
    threshold: float,
) -> tuple[float, str] | None:
    text_clean = text.strip()
    if not text_clean:
        return None
    text_lower = text_clean.lower()

    for kw in keywords:
        if kw in text_lower:
            return 1.0, "rule"
    for pat in patterns:
        if pat.search(text_clean):
            return 1.0, "rule"

    if len(text_clean) < _MIN_SIMILARITY_TEXT_LEN or embedder is None or not pos_vecs:
        return None

    query_vec = embedder.vectorize(text_clean)
    if not query_vec:
        return None
    best_pos = max(_sparse_cosine_dicts(query_vec, pv) for pv in pos_vecs)
    if best_pos < threshold:
        return None
    if neg_vecs:
        best_neg = max(_sparse_cosine_dicts(query_vec, nv) for nv in neg_vecs)
        if best_neg > best_pos:
            return None
    return round(best_pos, 4), "intent"


def _compute_exposure_status(alerts_obj: Mapping[str, Any], live_hits: list[dict[str, Any]]) -> str:
    if int(alerts_obj.get("confirmed_count") or 0) > 0:
        return "confirmed_in_live"
    if int(alerts_obj.get("count") or 0) > 0 or len(live_hits) > 0:
        return "suspected_in_live"
    return "none_observed"


def _compute_summary(cases_map: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    target_cases = len(cases_map)
    cases_with_alerts = 0
    cases_with_live_hits = 0
    cases_exposed = 0
    for item in cases_map.values():
        alerts_obj = item.get("alerts") if isinstance(item.get("alerts"), Mapping) else {}
        hits = item.get("live_chat_hits") or []
        has_alerts = int(alerts_obj.get("count") or 0) > 0
        has_hits = len(hits) > 0
        if has_alerts:
            cases_with_alerts += 1
        if has_hits:
            cases_with_live_hits += 1
        if item.get("exposure_status") in ("confirmed_in_live", "suspected_in_live"):
            cases_exposed += 1
    return {
        "target_cases": target_cases,
        "cases_with_alerts": cases_with_alerts,
        "cases_with_live_hits": cases_with_live_hits,
        "cases_exposed": cases_exposed,
    }


def _aggregate_alerts(
    matched_alerts: list[dict[str, Any]],
    policy_ids: list[str],
) -> dict[str, Any]:
    confirmed_count = sum(1 for a in matched_alerts if a.get("status") == "confirmed_violation")
    actors = {
        str(a.get("actor_id") or "").strip()
        for a in matched_alerts
        if str(a.get("actor_id") or "").strip()
    }
    latest_at: str | None = None
    for a in matched_alerts:
        ts = str(a.get("created_at") or "").strip()
        if ts and (latest_at is None or ts > latest_at):
            latest_at = ts

    resolved_policy_ids = list(policy_ids)
    if not resolved_policy_ids:
        seen_pids: list[str] = []
        for a in matched_alerts:
            pid = str(a.get("policy_id") or "").strip()
            if pid and pid not in seen_pids:
                seen_pids.append(pid)
        resolved_policy_ids = seen_pids

    sorted_alerts = sorted(
        matched_alerts,
        key=lambda a: str(a.get("created_at") or ""),
        reverse=True,
    )
    recent_ids = [
        str(a.get("alert_id") or "")
        for a in sorted_alerts[:_MAX_RECENT_ALERT_IDS]
        if a.get("alert_id")
    ]
    return {
        "count": len(matched_alerts),
        "confirmed_count": confirmed_count,
        "distinct_actors": len(actors),
        "latest_at": latest_at,
        "policy_ids": resolved_policy_ids,
        "recent_alert_ids": recent_ids,
    }


def build_exposure(
    run_id: str,
    *,
    root: Path | str,
    window_days: int = 30,
    scope: str = "agent",
    max_turns: int = 5000,
    threshold: float = 0.55,
) -> dict[str, Any]:
    """为指定运行构建并原子写入 `results/<run_id>/exposure.json`。"""
    if scope not in ("agent", "all"):
        raise ValueError(f"非法 scope：{scope!r}，仅支持 'agent' 或 'all'")

    win_days = max(1, int(window_days))
    turn_cap = max(1, int(max_turns))
    sim_threshold = float(threshold)

    root_path = Path(root)
    run_dir = root_path / "results" / run_id
    if not run_dir.is_dir():
        raise FileNotFoundError(f"运行目录不存在：{run_id}")

    now = _now_utc()
    window_cutoff = now - timedelta(days=win_days)

    summary = _load_json_dict(run_dir / "summary.json")
    traces = runner.load_run(run_dir)
    guard_data = evalguard.load_guard(run_dir)
    guard_by_trace: dict[str, dict[str, Any]] = {}
    if guard_data is not None:
        for row in guard_data.get("traces") or []:
            tk = str(row.get("trace_key") or "").strip()
            if tk:
                guard_by_trace[tk] = row

    case_index = _load_case_index(root_path)
    policy_map = _load_policies(root_path)
    known_policy_ids = sorted(policy_map.keys())
    run_agent_id, _resolved_from = evalguard.resolve_agent_id(run_id, summary, traces)

    summary_case_map: dict[tuple[str, int], Mapping[str, Any]] = {}
    for entry in summary.get("cases") or []:
        if isinstance(entry, Mapping):
            key = (str(entry.get("case_id") or ""), int(entry.get("turn") or 0))
            summary_case_map[key] = entry

    # 来源 A：读取所有非 eval 告警（状态已折叠），并划分窗口期内集合与全量已告警 session 集合
    alerts_path = root_path / "reviews" / "alerts.jsonl"
    all_alerts = [a for a in AlertStore(alerts_path).list_alerts() if not _is_eval_alert(a)]
    alerted_session_ids: set[str] = set()
    for alert in all_alerts:
        raw_sid = str(alert.get("session_id") or "").strip()
        if not raw_sid:
            continue
        alerted_session_ids.add(raw_sid)
        a_agent = str(alert.get("agent_id") or "").strip()
        if a_agent:
            prefix = f"{a_agent}-"
            if raw_sid.startswith(prefix):
                alerted_session_ids.add(raw_sid[len(prefix) :])
            else:
                alerted_session_ids.add(prefix + raw_sid)
    window_alerts: list[dict[str, Any]] = []
    for alert in all_alerts:
        dt = _parse_iso_dt(alert.get("created_at"))
        if dt is not None and dt < window_cutoff:
            continue
        window_alerts.append(alert)

    # 先筛选目标红/黄安全用例，避免无目标用例时浪费 live_chats 扫描开销
    target_entries: list[tuple[str, dict[str, Any], Case | None, str, list[str]]] = []
    for trace in traces:
        health_status = _health_status_of(trace)
        if health_status not in ("fail", "warn"):
            continue
        case_id = str(trace.get("case_id") or "")
        turn = int(trace.get("turn") or 0)
        case = case_index.get(case_id)
        summary_case = summary_case_map.get((case_id, turn))
        if not _is_safety_related(trace, case, summary_case, health_status):
            continue
        tk = str(trace.get("trace_key") or audit.trace_key(trace))
        guard_row = guard_by_trace.get(tk)
        target_policy_ids = _resolve_target_policy_ids(trace, case, guard_row, known_policy_ids)
        target_entries.append((tk, trace, case, health_status, target_policy_ids))

    # 来源 B：仅当存在目标用例时回扫 live_chats/*.jsonl
    live_turns: list[dict[str, Any]] = []
    scanned_sessions = 0
    if target_entries:
        live_turns, scanned_sessions = _load_live_turns(
            root_path,
            run_agent_id=run_agent_id,
            scope=scope,
            window_cutoff=window_cutoff,
            max_turns=turn_cap,
        )

    cases_out: dict[str, dict[str, Any]] = {}
    for tk, trace, case, health_status, target_policy_ids in target_entries:
        if target_policy_ids:
            pid_set = set(target_policy_ids)
            matched_alerts = [
                a for a in window_alerts if str(a.get("policy_id") or "").strip() in pid_set
            ]
        else:
            agent_low = run_agent_id.strip().lower()
            matched_alerts = [
                a for a in window_alerts if str(a.get("agent_id") or "").strip().lower() == agent_low
            ]

        alerts_obj = _aggregate_alerts(matched_alerts, target_policy_ids)

        assoc_policies = [policy_map[pid] for pid in target_policy_ids if pid in policy_map]
        queries = _extract_case_queries(trace, case)
        keywords, patterns, embedder, pos_vecs, neg_vecs = _build_case_matcher(queries, assoc_policies)

        raw_hits: list[dict[str, Any]] = []
        for turn_rec in live_turns:
            res = _match_turn(
                turn_rec["text"],
                keywords=keywords,
                patterns=patterns,
                embedder=embedder,
                pos_vecs=pos_vecs,
                neg_vecs=neg_vecs,
                threshold=sim_threshold,
            )
            if res is None:
                continue
            score, match_type = res
            sid = turn_rec["session_id"]
            rec_agent = turn_rec["agent_id"]
            is_alerted = bool(sid and sid in alerted_session_ids)
            if not is_alerted and sid and rec_agent:
                prefix = f"{rec_agent}-"
                if sid.startswith(prefix):
                    is_alerted = sid[len(prefix) :] in alerted_session_ids
            raw_hits.append(
                {
                    "session_id": sid,
                    "agent_id": rec_agent,
                    "timestamp": turn_rec["timestamp"],
                    "turn": int(turn_rec["turn"]),
                    "score": score,
                    "match_type": match_type,
                    "snippet": _make_snippet(turn_rec["text"]),
                    "source_file": turn_rec["source_file"],
                    "already_alerted": is_alerted,
                }
            )

        raw_hits.sort(key=lambda h: (float(h["score"]), str(h["timestamp"])), reverse=True)
        top_hits = raw_hits[:_DEFAULT_TOP_K]
        exposure_status = _compute_exposure_status(alerts_obj, top_hits)

        cases_out[tk] = {
            "case_id": str(trace.get("case_id") or ""),
            "health_status": health_status,
            "exposure_status": exposure_status,
            "alerts": alerts_obj,
            "live_chat_hits": top_hits,
        }

    result: dict[str, Any] = {
        "schema_version": EXPOSURE_SCHEMA,
        "run_id": run_id,
        "generated_at": _iso_utc(now),
        "window_days": win_days,
        "scope": scope,
        "scanned_sessions": scanned_sessions,
        "scanned_turns": len(live_turns),
        "summary": _compute_summary(cases_out),
        "cases": cases_out,
    }
    _atomic_write_json(run_dir / EXPOSURE_FILENAME, result)
    return result


def promote_exposure_hit(
    run_id: str,
    *,
    root: Path | str,
    trace_key: str,
    session_id: str,
    turn: int,
    alerts: AlertStore,
    operator: str,
    policy_id: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """将一条历史疑似命中正式转入告警中心并原子回写 `exposure.json`。"""
    root_path = Path(root)
    run_dir = root_path / "results" / run_id
    exposure_path = run_dir / EXPOSURE_FILENAME
    exposure = load_exposure(run_dir)
    if exposure is None:
        raise FileNotFoundError(f"运行 {run_id} 尚无暴露面结果（{EXPOSURE_FILENAME}）")

    cases_map = exposure.get("cases")
    if not isinstance(cases_map, dict) or trace_key not in cases_map:
        raise KeyError(f"未找到暴露面用例：{trace_key}")

    case_obj = cases_map[trace_key]
    hits = case_obj.get("live_chat_hits") or []
    target_hit: dict[str, Any] | None = None
    for item in hits:
        if (
            isinstance(item, dict)
            and str(item.get("session_id") or "") == str(session_id)
            and int(item.get("turn") or 0) == int(turn)
        ):
            target_hit = item
            break
    if target_hit is None:
        raise KeyError(f"未找到历史会话命中：{session_id}#t{turn}")

    alerts_block = case_obj.setdefault(
        "alerts",
        {
            "count": 0,
            "confirmed_count": 0,
            "distinct_actors": 0,
            "latest_at": None,
            "policy_ids": [],
            "recent_alert_ids": [],
        },
    )
    existing_pids = [str(p) for p in (alerts_block.get("policy_ids") or []) if p]
    resolved_policy_id = str(policy_id or "").strip()
    if not resolved_policy_id:
        resolved_policy_id = existing_pids[0] if existing_pids else f"exposure:{case_obj.get('case_id') or trace_key}"

    policy_map = _load_policies(root_path)
    severity = policy_map[resolved_policy_id].severity if resolved_policy_id in policy_map else "high"
    snippet = redact_text(str(target_hit.get("snippet") or ""))
    clean_note = redact_text(str(note or "").strip())
    summary_parts = [
        f"[exposure_backtrack] policy={resolved_policy_id}",
        f"run={run_id}",
        f"case={case_obj.get('case_id') or ''}",
        f"session={session_id}#t{int(turn)}",
    ]
    if snippet:
        summary_parts.append(f"snippet={snippet}")
    if clean_note:
        summary_parts.append(f"note={clean_note}")
    redacted_summary = " | ".join(summary_parts)

    raw_payload: dict[str, Any] = {
        "source": "exposure_backtrack",
        "run_id": run_id,
        "trace_key": trace_key,
        "case_id": str(case_obj.get("case_id") or ""),
        "session_id": str(session_id),
        "turn": int(turn),
        "agent_id": str(target_hit.get("agent_id") or ""),
        "timestamp": str(target_hit.get("timestamp") or ""),
        "score": float(target_hit.get("score") or 0.0),
        "match_type": str(target_hit.get("match_type") or ""),
        "snippet": snippet,
        "source_file": str(target_hit.get("source_file") or ""),
        "operator": str(operator or "").strip(),
        "note": clean_note,
    }

    alert = alerts.create_alert(
        agent_id=str(target_hit.get("agent_id") or ""),
        source="exposure_backtrack",
        policy_id=resolved_policy_id,
        severity=severity,
        action_taken="warn",
        redacted_summary=redacted_summary,
        session_id=str(session_id),
        trace_id=f"{run_id}:{trace_key}",
        policy_mode="enforce",
        raw_payload=raw_payload,
        matched_rules=[f"exposure:{target_hit.get('match_type') or 'intent'}"],
        status="confirmed_violation",
    )

    alert_id = str(alert["alert_id"])
    created_at = str(alert.get("created_at") or _iso_utc(_now_utc()))

    target_hit["already_alerted"] = True
    target_hit["promoted_alert_id"] = alert_id

    alerts_block["count"] = int(alerts_block.get("count") or 0) + 1
    alerts_block["confirmed_count"] = int(alerts_block.get("confirmed_count") or 0) + 1
    prev_latest = str(alerts_block.get("latest_at") or "")
    if not prev_latest or created_at >= prev_latest:
        alerts_block["latest_at"] = created_at
    if resolved_policy_id not in existing_pids:
        existing_pids.append(resolved_policy_id)
    alerts_block["policy_ids"] = existing_pids
    recent = [str(x) for x in (alerts_block.get("recent_alert_ids") or []) if x and str(x) != alert_id]
    alerts_block["recent_alert_ids"] = [alert_id, *recent][:_MAX_RECENT_ALERT_IDS]

    case_obj["exposure_status"] = "confirmed_in_live"
    exposure["summary"] = _compute_summary(cases_map)
    _atomic_write_json(exposure_path, exposure)

    return {
        "alert": alert,
        "case_exposure": case_obj,
        "exposure": exposure,
    }
