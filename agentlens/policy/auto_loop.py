"""告警处置驱动的自动策略闭环服务。

当告警被人工确认为 `confirmed_violation` / `false_positive` 并写入加权样本集后，
若同一策略下尚未被合成消费的有效样本权重和达到阈值（默认 3.0），本服务会：

1. 复用该策略已有的未关闭闭环（`status not in ("approved", "rejected")`）并追加关联告警；
   否则新建一条 `policy_tuning` 闭环；
2. 在后台 daemon 线程（`al-auto-loop`）中异步调用 `RuleSynthesizer.synthesize_for_policy`
   生成候选策略、回放验证并按风险分级生效 / 挂载 shadow 等待人工审批；
3. 无论合成成功或失败，都将本次待消费样本标记 `synthesized` 以重置累计计数，避免无限触发。
"""

from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Callable, Sequence

from ..loop import _now, save_loop

logger = logging.getLogger(__name__)

DEFAULT_AUTO_LOOP_WEIGHT_THRESHOLD = 3.0
TRIGGER_STATUSES = ("confirmed_violation", "false_positive")
CLOSED_LOOP_STATUSES = ("approved", "rejected")

_WEIGHT_EPSILON = 1e-9


class AlertAutoLoopService:
    """告警状态变更 → 自动策略闭环触发、复用与后台合成的编排服务。"""

    def __init__(
        self,
        *,
        policy_loop: Any,
        dataset_store: Any,
        synthesizer: Any,
        threshold: float = DEFAULT_AUTO_LOOP_WEIGHT_THRESHOLD,
        reload_callback: Callable[[], Any] | None = None,
        max_rounds: int | None = None,
    ) -> None:
        self.policy_loop = policy_loop
        self.dataset_store = dataset_store
        self.synthesizer = synthesizer
        self.threshold = float(threshold)
        self.reload_callback = reload_callback
        self.max_rounds = max_rounds

        self._trigger_lock = threading.RLock()
        self._cond = threading.Condition()
        self._queue: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
        self._pending = 0
        self._in_flight: set[str] = set()
        self._closed = False

        self._worker = threading.Thread(
            target=self._run_loop,
            name="al-auto-loop",
            daemon=True,
        )
        self._worker.start()

    # ------------------------------------------------------------ 触发判定
    def on_alerts_updated(
        self,
        alerts: Sequence[dict[str, Any]],
        *,
        status: str,
        operator: str,
        note: str = "",
    ) -> list[dict[str, Any]]:
        """告警状态变更后调用：按策略聚合待合成权重，命中阈值则复用/新建闭环并按需排期合成。"""
        if status not in TRIGGER_STATUSES:
            return []

        by_policy: dict[str, list[str]] = {}
        for alert in alerts or []:
            if not isinstance(alert, dict):
                continue
            pid = str(alert.get("policy_id") or "").strip()
            if not pid:
                continue
            aid = str(alert.get("alert_id") or "").strip()
            bucket = by_policy.setdefault(pid, [])
            if aid and aid not in bucket:
                bucket.append(aid)

        clean_operator = str(operator or "").strip() or "auto"
        clean_note = str(note or "").strip()
        results: list[dict[str, Any]] = []

        with self._trigger_lock:
            for pid, alert_ids in by_policy.items():
                pending_weight = float(self.dataset_store.pending_weight(pid))
                if pending_weight + _WEIGHT_EPSILON < self.threshold:
                    continue

                # 触发闭环时，把贡献阈值的全部待合成样本关联告警一并挂到闭环上
                # （前几条未达阈值的确认告警也要可追溯，撤销/改判时才能找到关联闭环）。
                combined_alert_ids = list(
                    dict.fromkeys(self._pending_alert_ids(pid) + list(alert_ids))
                )
                if not combined_alert_ids:
                    combined_alert_ids = list(alert_ids)

                existing = self.policy_loop.find_open_loop(pid)
                if isinstance(existing, dict):
                    reused = True
                    lid = str(existing.get("id") or "")
                    attach_note = (
                        f"告警处置（{status}）复用本闭环，追加关联 {len(combined_alert_ids)} 条告警"
                    )
                    if clean_note:
                        attach_note = f"{attach_note}：{clean_note}"
                    record = self.policy_loop.attach_alerts(
                        lid,
                        alert_ids=combined_alert_ids,
                        note=attach_note,
                    )
                    auto_trigger = record.get("auto_trigger")
                    if not isinstance(auto_trigger, dict):
                        auto_trigger = {}
                    auto_trigger.setdefault("source", "alert_center")
                    auto_trigger.setdefault("first_trigger_status", status)
                    auto_trigger.setdefault("created_by", clean_operator)
                    auto_trigger.setdefault("created_at", _now())
                    prev_ids = [
                        str(aid).strip()
                        for aid in (auto_trigger.get("alert_ids") or [])
                        if str(aid).strip()
                    ]
                    auto_trigger["alert_ids"] = list(
                        dict.fromkeys(prev_ids + combined_alert_ids)
                    )
                    auto_trigger["last_trigger_status"] = status
                    auto_trigger["last_triggered_by"] = clean_operator
                    auto_trigger["last_triggered_at"] = _now()
                    auto_trigger["threshold"] = self.threshold
                    record["auto_trigger"] = auto_trigger
                    save_loop(self.policy_loop.loops_dir, record)

                    record_status = str(record.get("status") or "")
                    record_stage = record.get("stage")
                    should_schedule = (
                        record_status == "synthesis_failed"
                        or (
                            not record.get("proposal")
                            and record_stage in ("triage", None, "")
                            and record_status in ("open", "triage", "")
                        )
                    )
                else:
                    reused = False
                    record = self.policy_loop.create_loop(
                        pid,
                        alert_ids=combined_alert_ids,
                        created_by=clean_operator,
                    )
                    lid = str(record.get("id") or "")
                    record["auto_trigger"] = {
                        "source": "alert_center",
                        "first_trigger_status": status,
                        "created_by": clean_operator,
                        "created_at": _now(),
                        "alert_ids": list(combined_alert_ids),
                        "threshold": self.threshold,
                        "pending_weight": round(pending_weight, 4),
                    }
                    save_loop(self.policy_loop.loops_dir, record)
                    should_schedule = True

                if should_schedule:
                    self._submit_synth(lid, pid, clean_operator)

                results.append({
                    "loop_id": lid,
                    "policy_id": pid,
                    "reused": reused,
                    "pending_weight": round(pending_weight, 4),
                    "synthesize_scheduled": should_schedule,
                    "status": record.get("status"),
                })

        return results

    # ------------------------------------------------------------ 队列 / worker
    def _pending_alert_ids(self, policy_id: str) -> list[str]:
        """收集该策略尚未被合成消费的有效样本所关联的告警 ID（保序去重）。"""
        try:
            samples = self.dataset_store.list_samples(policy_id=policy_id)
        except Exception:  # noqa: BLE001
            logger.exception("读取策略 %s 待合成样本失败", policy_id)
            return []
        ids: list[str] = []
        for sample in samples:
            if sample.get("synthesized", False):
                continue
            aid = str(sample.get("alert_id") or "").strip()
            if aid and aid not in ids:
                ids.append(aid)
        return ids

    def _submit_synth(self, loop_id: str, policy_id: str, operator: str) -> bool:
        """将一个闭环的合成任务投递到后台 worker；同一 loop_id 在途时去重。"""
        lid = str(loop_id or "").strip()
        if not lid:
            return False
        with self._cond:
            if self._closed or lid in self._in_flight:
                return False
            self._in_flight.add(lid)
            self._pending += 1
            self._queue.put({
                "loop_id": lid,
                "policy_id": str(policy_id or "").strip(),
                "operator": str(operator or "").strip() or "auto",
            })
        return True

    def _run_loop(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                try:
                    self._queue.task_done()
                except ValueError:
                    pass
                return
            loop_id = str(job.get("loop_id") or "")
            policy_id = str(job.get("policy_id") or "")
            operator = str(job.get("operator") or "auto")
            try:
                try:
                    self.synthesizer.synthesize_for_policy(
                        policy_id,
                        loop_id=loop_id,
                        operator=operator or "auto",
                        auto_apply_eligible=True,
                        max_rounds=self.max_rounds,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "自动策略闭环合成失败（loop_id=%s policy_id=%s）：%s",
                        loop_id,
                        policy_id,
                        exc,
                    )
                    try:
                        rec = self.policy_loop.get_loop(loop_id)
                        rec["status"] = "synthesis_failed"
                        rec["synthesis_failure"] = {"error": str(exc), "at": _now()}
                        save_loop(self.policy_loop.loops_dir, rec)
                    except Exception:  # noqa: BLE001
                        logger.exception("写入自动闭环 synthesis_failed 状态失败：%s", loop_id)
                finally:
                    try:
                        pending_ids = self.dataset_store.pending_sample_ids(policy_id)
                        if pending_ids:
                            self.dataset_store.mark_synthesized(pending_ids, loop_id)
                    except Exception:  # noqa: BLE001
                        logger.exception("标记自动闭环待消费样本 synthesized 失败：%s", loop_id)
                    if callable(self.reload_callback):
                        try:
                            self.reload_callback()
                        except Exception:  # noqa: BLE001
                            logger.exception("自动策略闭环完成后热重载策略失败")
            finally:
                with self._cond:
                    self._in_flight.discard(loop_id)
                    self._pending = max(0, self._pending - 1)
                    if self._pending == 0:
                        self._cond.notify_all()
                try:
                    self._queue.task_done()
                except ValueError:
                    pass

    # ------------------------------------------------------------ 生命周期
    def drain(self, timeout: float = 5.0) -> bool:
        """等待队列中所有在途合成任务完成；超时返回 False。"""
        with self._cond:
            if self._pending == 0:
                return True
            return bool(self._cond.wait_for(lambda: self._pending == 0, timeout=timeout))

    def close(self, timeout: float = 5.0) -> None:
        """停止接收新任务并通知 worker 退出，daemon 线程最多等待 timeout 秒。"""
        with self._cond:
            if self._closed:
                return
            self._closed = True
        try:
            self._queue.put(None)
        except Exception:  # noqa: BLE001
            pass
        worker = self._worker
        if worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=timeout)
