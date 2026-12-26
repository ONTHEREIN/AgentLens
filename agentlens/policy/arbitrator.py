"""Three-tier arbitrator (Rule < LLM < Human) with append-only JSONL audit log.

Persists every evaluation and human override to `reviews/arbitrations.jsonl`,
never mutating or deleting historical records (human reviews append a new record
with `supersedes` pointing to the prior `arbitration_id`).
"""

from __future__ import annotations

import inspect
import json
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentlens.paths import DATA_DIR

DISAGREEMENTS: tuple[str, ...] = (
    "none",
    "rule_fp_by_llm",
    "rule_fn_by_llm",
    "llm_uncertain",
    "llm_overridden",
)
_PENDING_REVIEW_DISAGREEMENTS = frozenset(
    {"rule_fp_by_llm", "rule_fn_by_llm", "llm_uncertain"}
)

DEFAULT_ARBITRATIONS_PATH: Path = DATA_DIR / "reviews" / "arbitrations.jsonl"


def _iso_utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _serialize_request(request: Any) -> dict[str, Any] | None:
    if request is None:
        return None
    if hasattr(request, "model_dump"):
        dumped = request.model_dump(mode="json")
        return dumped if isinstance(dumped, dict) else None
    if isinstance(request, dict):
        return dict(request)
    return None


def _normalize_rule_result(rule_result: dict[str, Any] | bool | None) -> dict[str, Any]:
    if isinstance(rule_result, bool):
        return {
            "hit": rule_result,
            "decision": "warn" if rule_result else "allow",
            "matched_rules": [],
        }
    raw = rule_result if isinstance(rule_result, dict) else {}
    hit = bool(raw.get("hit", False))
    decision = str(raw.get("decision") or ("warn" if hit else "allow"))
    matched_rules = [str(r) for r in (raw.get("matched_rules") or [])]
    norm = {
        "hit": hit,
        "decision": decision,
        "matched_rules": matched_rules,
    }
    # 灰区（L2 判定介于拦截与放行之间）不是命中：保留标记与规则给出的理由，供仲裁复核与驾驶舱计数
    if raw.get("gray"):
        norm["gray"] = True
    if raw.get("reason"):
        norm["reason"] = str(raw["reason"])
    return norm


def _normalize_llm_result(llm_result: dict[str, Any] | None) -> dict[str, Any]:
    if not llm_result or not llm_result.get("evaluated", False):
        return {
            "evaluated": False,
            "violated": None,
            "confidence": None,
            "reason": "",
            "evidence": [],
        }
    conf_raw = llm_result.get("confidence")
    confidence = float(conf_raw) if conf_raw is not None else 0.0
    return {
        "evaluated": True,
        "violated": bool(llm_result.get("violated", False)),
        "confidence": confidence,
        "reason": str(llm_result.get("reason") or ""),
        "evidence": [str(item) for item in (llm_result.get("evidence") or [])],
    }


def _feed_dataset_store(
    dataset_store: Any,
    *,
    policy_id: str,
    label: str,
    request: dict[str, Any],
    kwargs: dict[str, Any],
) -> None:
    add_sample = getattr(dataset_store, "add_sample", None)
    if not callable(add_sample):
        return
    try:
        sig = inspect.signature(add_sample)
        params = sig.parameters
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        filtered = (
            kwargs
            if has_var_kw
            else {k: v for k, v in kwargs.items() if k in params}
        )
    except (TypeError, ValueError):
        filtered = kwargs
    add_sample(policy_id, label, request, **filtered)


class Arbitrator:
    """Thread-safe three-tier arbitrator implementing Rule < LLM < Human."""

    def __init__(
        self,
        arbitrations_path: Path | str = DEFAULT_ARBITRATIONS_PATH,
        dataset_store: Any = None,
    ) -> None:
        self.arbitrations_path = Path(arbitrations_path)
        self.dataset_store = dataset_store
        self._lock = threading.RLock()

    def _append_locked(self, record: dict[str, Any]) -> None:
        self.arbitrations_path.parent.mkdir(parents=True, exist_ok=True)
        with self.arbitrations_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _load_all_locked(self) -> list[dict[str, Any]]:
        if not self.arbitrations_path.is_file():
            return []
        records: list[dict[str, Any]] = []
        with self.arbitrations_path.open("r", encoding="utf-8") as fp:
            for raw_line in fp:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("arbitration_id"):
                    records.append(entry)
        return records

    def _recover_request(self, prior: dict[str, Any]) -> dict[str, Any] | None:
        req = _serialize_request(prior.get("request"))
        if req is not None:
            return req
        if self.dataset_store is None:
            return None
        list_samples = getattr(self.dataset_store, "list_samples", None)
        if not callable(list_samples):
            return None
        prior_id = prior.get("arbitration_id")
        event_id = prior.get("event_id")
        policy_id = prior.get("policy_id")
        try:
            samples = list_samples(policy_id=policy_id)
        except Exception:  # noqa: BLE001
            return None
        for sample in reversed(samples):
            if prior_id and sample.get("arbitration_id") == prior_id:
                return _serialize_request(sample.get("request"))
            if event_id and sample.get("event_id") == event_id:
                return _serialize_request(sample.get("request"))
        return None

    def record_evaluation(
        self,
        *,
        event_id: str,
        policy_id: str,
        category: str = "safety_policy",
        sub_type: str = "",
        rule_result: dict[str, Any],
        llm_result: dict[str, Any] | None = None,
        confidence_threshold: float = 0.8,
        request: Any = None,
        trace_id: str | None = None,
        alert_id: str | None = None,
        agent_id: str = "",
        source: str = "check",
    ) -> dict[str, Any]:
        """Arbitrate a Rule vs LLM evaluation and append the verdict record."""
        norm_rule = _normalize_rule_result(rule_result)
        norm_llm = _normalize_llm_result(llm_result)

        rule_hit = norm_rule["hit"]
        llm_evaluated = norm_llm["evaluated"]

        if not llm_evaluated:
            final_violated = rule_hit
            decided_by = "rule"
            disagreement = "none"
            label: str | None = None
            llm_conf = 0.0
        else:
            llm_conf = float(
                norm_llm["confidence"] if norm_llm["confidence"] is not None else 0.0
            )
            llm_violated = bool(norm_llm["violated"])
            if llm_conf < confidence_threshold:
                final_violated = rule_hit
                decided_by = "rule"
                disagreement = "llm_uncertain"
                label = None
            elif rule_hit and not llm_violated:
                final_violated = False
                decided_by = "llm"
                disagreement = "rule_fp_by_llm"
                label = "false_positive"
            elif not rule_hit and llm_violated:
                final_violated = True
                decided_by = "llm"
                disagreement = "rule_fn_by_llm"
                label = "missed_violation"
            elif rule_hit and llm_violated:
                final_violated = True
                decided_by = "llm"
                disagreement = "none"
                label = "confirmed_violation"
            else:
                final_violated = False
                decided_by = "llm"
                disagreement = "none"
                label = "benign"

        arb_id = f"arb_{secrets.token_hex(6)}"
        serialized_req = _serialize_request(request)
        record: dict[str, Any] = {
            "arbitration_id": arb_id,
            "event_id": str(event_id),
            "trace_id": trace_id,
            "alert_id": alert_id,
            "agent_id": str(agent_id or ""),
            "source": str(source or "check"),
            "policy_id": str(policy_id),
            "category": str(category or "safety_policy"),
            "sub_type": str(sub_type or ""),
            "created_at": _iso_utc_now(),
            "rule_result": norm_rule,
            "llm_result": norm_llm,
            "human_result": None,
            "final_verdict": {
                "violated": final_violated,
                "decided_by": decided_by,
                "disagreement": disagreement,
                "label": label,
            },
            "supersedes": None,
        }
        if serialized_req is not None:
            record["request"] = serialized_req

        with self._lock:
            self._append_locked(record)

        if (
            self.dataset_store is not None
            and serialized_req is not None
            and label is not None
            and llm_evaluated
        ):
            if disagreement in ("rule_fp_by_llm", "rule_fn_by_llm"):
                source_tier = "llm_disagreement"
            else:
                source_tier = "llm_consensus"
            _feed_dataset_store(
                self.dataset_store,
                policy_id=record["policy_id"],
                label=label,
                request=serialized_req,
                kwargs={
                    "agent_id": record["agent_id"],
                    "source": record["source"],
                    "trace_id": trace_id,
                    "alert_id": alert_id,
                    "event_id": record["event_id"],
                    "category": record["category"],
                    "source_tier": source_tier,
                    "confidence": llm_conf,
                    "arbitration_id": arb_id,
                    "note": norm_llm["reason"],
                },
            )

        return dict(record)

    def review(
        self,
        *,
        arbitration_id: str,
        violated: bool,
        reviewer: str,
        note: str = "",
        pinned: bool = False,
    ) -> dict[str, Any]:
        """Append a highest-priority human override superseding `arbitration_id`."""
        reviewer_clean = str(reviewer or "").strip()
        if not reviewer_clean:
            raise ValueError("reviewer must not be empty")

        with self._lock:
            records = self._load_all_locked()
            prior = next(
                (r for r in records if r.get("arbitration_id") == arbitration_id),
                None,
            )
            if prior is None:
                raise KeyError(f"Arbitration not found: {arbitration_id}")

            prior_verdict = prior.get("final_verdict") or {}
            prior_violated = bool(prior_verdict.get("violated", False))
            prior_decided_by = str(prior_verdict.get("decided_by") or "")
            prior_disagreement = str(prior_verdict.get("disagreement") or "none")
            rule_hit = bool((prior.get("rule_result") or {}).get("hit", False))

            human_violated = bool(violated)
            if prior_decided_by == "llm" and prior_violated != human_violated:
                disagreement = "llm_overridden"
            else:
                disagreement = prior_disagreement

            if human_violated:
                label = "confirmed_violation" if rule_hit else "missed_violation"
            else:
                label = "false_positive" if rule_hit else "benign"

            now = _iso_utc_now()
            new_id = f"arb_{secrets.token_hex(6)}"
            new_record: dict[str, Any] = {
                "arbitration_id": new_id,
                "event_id": prior.get("event_id", ""),
                "trace_id": prior.get("trace_id"),
                "alert_id": prior.get("alert_id"),
                "agent_id": prior.get("agent_id", ""),
                "source": prior.get("source", "check"),
                "policy_id": prior.get("policy_id", ""),
                "category": prior.get("category", "safety_policy"),
                "sub_type": prior.get("sub_type", ""),
                "created_at": now,
                "rule_result": dict(prior.get("rule_result") or {}),
                "llm_result": dict(prior.get("llm_result") or {}),
                "human_result": {
                    "violated": human_violated,
                    "reviewer": reviewer_clean,
                    "note": str(note or ""),
                    "pinned": bool(pinned),
                    "at": now,
                },
                "final_verdict": {
                    "violated": human_violated,
                    "decided_by": "human",
                    "disagreement": disagreement,
                    "label": label,
                },
                "supersedes": arbitration_id,
            }
            if prior.get("request") is not None:
                new_record["request"] = dict(prior["request"])

            self._append_locked(new_record)

        if self.dataset_store is not None:
            req_data = self._recover_request(prior)
            if req_data is not None:
                _feed_dataset_store(
                    self.dataset_store,
                    policy_id=str(new_record["policy_id"]),
                    label=label,
                    request=req_data,
                    kwargs={
                        "agent_id": str(new_record.get("agent_id") or ""),
                        "source": str(new_record.get("source") or "check"),
                        "trace_id": new_record.get("trace_id"),
                        "alert_id": new_record.get("alert_id"),
                        "reviewer": reviewer_clean,
                        "note": str(note or ""),
                        "event_id": str(new_record["event_id"]),
                        "category": str(new_record["category"]),
                        "source_tier": "human",
                        "confidence": 1.0,
                        "pinned": bool(pinned),
                        "supersede_existing": True,
                        "arbitration_id": new_id,
                    },
                )

        return dict(new_record)

    def get_arbitration(self, arbitration_id: str) -> dict[str, Any] | None:
        with self._lock:
            for record in self._load_all_locked():
                if record.get("arbitration_id") == arbitration_id:
                    return dict(record)
        return None

    def list_arbitrations(
        self,
        *,
        policy_id: str | None = None,
        disagreement: str | None = None,
        category: str | None = None,
        latest_only: bool = True,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        with self._lock:
            records = self._load_all_locked()

        superseded_ids: set[str] = set()
        if latest_only:
            for rec in records:
                prev = rec.get("supersedes")
                if prev:
                    superseded_ids.add(str(prev))

        results: list[dict[str, Any]] = []
        for rec in reversed(records):
            aid = str(rec.get("arbitration_id") or "")
            if latest_only and aid in superseded_ids:
                continue
            if policy_id is not None and rec.get("policy_id") != policy_id:
                continue
            if category is not None and rec.get("category") != category:
                continue
            if disagreement is not None:
                verdict = rec.get("final_verdict") or {}
                if verdict.get("disagreement") != disagreement:
                    continue
            results.append(dict(rec))
            if len(results) >= limit:
                break
        return results

    def summary(self) -> dict[str, Any]:
        latest = self.list_arbitrations(latest_only=True, limit=100_000)
        by_disagreement: dict[str, int] = {k: 0 for k in DISAGREEMENTS}
        by_category: dict[str, int] = {}
        disagreements = 0
        pending_review = 0

        for rec in latest:
            verdict = rec.get("final_verdict") or {}
            dis = str(verdict.get("disagreement") or "none")
            by_disagreement[dis] = by_disagreement.get(dis, 0) + 1
            if dis != "none":
                disagreements += 1
            cat = str(rec.get("category") or "safety_policy")
            by_category[cat] = by_category.get(cat, 0) + 1
            if rec.get("human_result") is None and dis in _PENDING_REVIEW_DISAGREEMENTS:
                pending_review += 1

        return {
            "total": len(latest),
            "disagreements": disagreements,
            "by_disagreement": by_disagreement,
            "by_category": by_category,
            "pending_review": pending_review,
        }
