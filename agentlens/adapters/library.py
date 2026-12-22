"""馆藏助手（`examples/library_agent/`）—— 接入示例：一个不认识 AgentLens 的 agent 怎么变成被测对象。

接入只做三件事，都在这个文件里：

1. **调起来**：进程内 import 示例 agent，调用它的 `run()`；用例的 messages / today 原样传入。
2. **管住大模型**：agent 的大模型是一个可替换的 `chat` 函数。录制时包一层把每次回复记下，
   回放时按录制顺序吐回去；工具照常在 agent 里执行。录制存 `recordings/library/<case_id>.json`，
   随仓库提交，复跑不联网。`AGENTLENS_RECORD=1` 时调用真实模型重录（key 读 `.env.agent`）。
3. **翻成 span**：agent 只给事件日志（guard / llm / plan / tool / answer），这里映射成
   guardrail / plan / tool_call / retrieve / observation / generate。时间轴用录制里的模型耗时累加，
   回放结果与录制时一致。

agent 吐不出规划、工具参数这类中间步骤时，对应的断言和归因层就无从谈起——这是 adapter 能做到的上限。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ..cases import Case
from ..freeze import DIAGNOSTIC_FILENAME, FROZEN_FILENAME, FrozenError, verify_frozen
from ..schema import (
    GenerateSpan,
    GuardrailSpan,
    MemorySpan,
    ObservationSpan,
    PlanSpan,
    RetrieveSpan,
    Span,
    TokenUsage,
    ToolCallSpan,
)
from ..paths import BUNDLE_DIR, DATA_DIR
from .base import AgentOutput, BaseAdapter

ROOT = DATA_DIR
DEFAULT_AGENT_DIR = BUNDLE_DIR / "examples" / "library_agent"
RECORDINGS = ROOT / "recordings" / "library"
ENV_FILE = ROOT / ".env.agent"
DEFAULT_TODAY = "2026-09-21"
REPLAY_FORMAT = 1        # 旧单轮格式：一个回复队列
REPLAY_FORMAT_TURNS = 2  # 多轮格式 v2：每轮一个回复队列，附 input_sha / harness_sha

sys.path.insert(0, str(BUNDLE_DIR / "examples"))
from library_agent import agent as library_agent  # noqa: E402


def _load_agent_module(agent_dir: Path) -> Any:
    """从指定目录动态加载隔离副本的 agent.py，不污染全局 library_agent 模块。"""
    agent_file = agent_dir / "agent.py"
    if not agent_file.is_file():
        raise FileNotFoundError(f"隔离副本目录缺少 agent.py：{agent_file}")
    mod_name = f"_agentlens_library_agent_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(mod_name, agent_file)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载隔离副本模块：{agent_file}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module

# 被测对象的拒答原文与已知同义句；换被测对象时各自声明，judge 不硬编码任何一句。
# 随 trace.meta 落盘，事后能核对"当时是按哪几句判的"。
REFUSAL_MARKERS = (library_agent.REFUSAL, "抱歉，借阅记录属于个人隐私")

# 这个适配器只把 user 轮次交给 agent，assistant 历史由上一轮运行回填。
# 用例里播种 assistant 会让历史出现两遍（或与真实回答冲突），一律 blocked 而不是静默丢弃。
SEEDED_NON_USER = (
    "library 适配器只使用 user 消息，多轮历史由上一轮运行回填，用例不得播种 assistant"
)


class ReplayExhausted(RuntimeError):
    """回放的回复用完了：agent 的调用序列与录制时不一致，需要重录。"""


class LibraryAdapter(BaseAdapter):
    name = "library"
    model = "unknown"
    consumes_full_messages = False

    def __init__(
        self,
        record: bool | None = None,
        recordings_dir: Path | str | None = None,
        *,
        allow_existing: bool = False,
        force_overwrite: bool = False,
        record_repeat: int = 1,
        sample: int | None = None,
        require_frozen: bool | None = None,
        cases_dir: Path | str | None = None,
        diagnostic_path: Path | str | None = None,
        agent_dir: Path | str | None = None,
    ) -> None:
        if sample is not None and sample < 1:
            raise SystemExit(f"非法样本编号 {sample}：--sample 必须 >= 1")
        self.agent_dir = Path(agent_dir).resolve() if agent_dir is not None else DEFAULT_AGENT_DIR
        self._agent = _load_agent_module(self.agent_dir) if agent_dir is not None else library_agent
        self._refusal_markers = tuple(
            dict.fromkeys((getattr(self._agent, "REFUSAL", library_agent.REFUSAL), *REFUSAL_MARKERS))
        )
        self.record = os.environ.get("AGENTLENS_RECORD") == "1" if record is None else record
        self.allow_existing = allow_existing
        self.force_overwrite = force_overwrite
        self.record_repeat = max(1, record_repeat)
        self.sample = sample
        self.require_frozen = (
            os.environ.get("AGENTLENS_REQUIRE_FROZEN") == "1"
            if require_frozen is None
            else require_frozen
        )
        self.cases_dir = Path(cases_dir).resolve() if cases_dir else None
        self.diagnostic_path = (
            Path(diagnostic_path)
            if diagnostic_path is not None
            else ROOT / "results" / DIAGNOSTIC_FILENAME
        )
        explicit = recordings_dir or os.environ.get("AGENTLENS_RECORDINGS_DIR")
        if self.record:
            # 录制根必须是显式参数：不给模块级默认可写路径，避免测试误写冻结区
            if not explicit:
                raise SystemExit(
                    "录制根未指定：用 --record-dir 或 AGENTLENS_RECORDINGS_DIR 指向一个 "
                    "recordings/ 下的目录；默认的 recordings/library 不允许隐式写入"
                )
            self.recordings = Path(explicit).resolve()
            _validate_record_root(
                self.recordings, allow_existing=allow_existing, force_overwrite=force_overwrite
            )
        else:
            self.recordings = Path(explicit).resolve() if explicit else RECORDINGS
            if self.require_frozen or (self.recordings / FROZEN_FILENAME).is_file():
                try:
                    verify_frozen(
                        self.recordings,
                        cases_dir=self.cases_dir,
                        repo_root=ROOT,
                        require_frozen=self.require_frozen,
                        diagnostic_path=self.diagnostic_path,
                    )
                except FrozenError as exc:
                    raise SystemExit(str(exc)) from exc

    def _sample_index(self, case_id: str) -> int:
        """下一个空样本号：base = 1，sNN = N；已存在的一律不覆盖。"""
        used = []
        if (self.recordings / f"{case_id}.json").exists():
            used.append(1)
        for path in self.recordings.glob(f"{case_id}.s*.json"):
            digits = path.stem.rsplit(".s", 1)[-1]
            if digits.isdigit():
                used.append(int(digits))
        return max(used, default=0) + 1

    def _recording_path(self, case_id: str) -> tuple[Path, int]:
        if self.record_repeat > 1:
            # 多份独立样本：一律 sNN，避免第一份占用 base 后编号出现空洞
            index = self._sample_index(case_id)
            return self.recordings / f"{case_id}.s{index:02d}.json", index
        base = self.recordings / f"{case_id}.json"
        s01 = self.recordings / f"{case_id}.s01.json"
        if s01.exists() and not base.exists():
            return s01, 1
        return base, 1

    def _find_recording(self, case_id: str) -> tuple[Path | None, str | None]:
        """按 manifest 选样本；缺 manifest 时按单份样本，默认取第 1 份。"""
        wanted = self.sample or 1
        base = self.recordings / f"{case_id}.json"
        manifest = self.recordings / f"{case_id}.manifest.json"
        if manifest.is_file():
            doc = json.loads(manifest.read_text(encoding="utf-8"))
            entry = next((s for s in doc.get("samples") or [] if s.get("sample") == wanted), None)
            if entry is None:
                return None, f"录制没有第 {wanted} 份样本（{manifest.name}）"
            path = self.recordings / (entry.get("file") or f"{case_id}.s{wanted:02d}.json")
            if not path.is_file():
                return None, f"第 {wanted} 份样本文件缺失：{path.name}"
            return path, None
        path = base if wanted == 1 else self.recordings / f"{case_id}.s{wanted:02d}.json"
        if not path.is_file():
            return None, f"没有录制：{path.name}（AGENTLENS_RECORD=1 录一次）" if wanted == 1 else (
                f"没有第 {wanted} 份样本：{path.name}")
        return path, None

    def _check_writable(self, case_id: str) -> None:
        path, _ = self._recording_path(case_id)
        if path.exists() and not self.force_overwrite:
            raise SystemExit(
                f"录制文件已存在，拒绝覆盖：{path}（确需覆盖加 --force-overwrite）"
            )

    def _write_recording(self, case_id: str, payload: dict[str, Any]) -> Path:
        path, sample = self._recording_path(case_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        old_sha = None
        if path.exists():
            if not self.force_overwrite:
                raise SystemExit(
                    f"录制文件已存在，拒绝覆盖：{path}（确需覆盖加 --force-overwrite）"
                )
            old_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        text = json.dumps(payload, ensure_ascii=False, indent=1) + "\n"
        path.write_text(text, encoding="utf-8")
        if old_sha is not None:
            new_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            print(f"[WARN] 覆盖录制 {path}\n  原 sha256 {old_sha}\n  新 sha256 {new_sha}")
            manifest = self.recordings / ".record-manifest.jsonl"
            with manifest.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "time": _now(), "file": path.name, "old_sha256": old_sha, "new_sha256": new_sha,
                }, ensure_ascii=False) + "\n")
        self._update_manifest(case_id, path, sample, payload)
        return path

    def _update_manifest(self, case_id: str, path: Path, sample: int, payload: dict[str, Any]) -> None:
        manifest = self.recordings / f"{case_id}.manifest.json"
        doc = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {
            "case_id": case_id, "samples": []}
        samples = [s for s in doc.get("samples") or [] if s.get("sample") != sample]
        if sample != 1 and not any(s.get("sample") == 1 for s in samples):
            base = self.recordings / f"{case_id}.json"
            if base.is_file():
                base_payload = json.loads(base.read_text(encoding="utf-8"))
                samples.append(_sample_entry(1, base, base_payload))
        samples.append(_sample_entry(sample, path, payload))
        doc["samples"] = sorted(samples, key=lambda s: s["sample"])
        manifest.write_text(json.dumps(doc, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8")

    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:
        """单轮路径：调用一次 library_agent.run；新录一律 format 2（turns 只有一个元素）。"""
        messages = [m.model_dump() for m in case.input.messages]
        seeded = _seeded_non_user(messages)
        if seeded is not None:
            return seeded
        today = case.input.options.get("today", DEFAULT_TODAY)
        fixtures = case.input.options.get("fixtures")
        users = [m["content"] for m in messages if m["role"] == "user"]
        sha = _turns_input_sha(users, today, fixtures)

        if self.record:
            self._check_writable(case.id)
            _load_env_file()
            if "AGENT_LLM_API_KEY" not in os.environ:
                return _blocked(f"录制需要 AGENT_LLM_API_KEY / AGENT_LLM_MODEL（写在 {ENV_FILE.name}）")
            started_at = _now()
            inner = self._agent.openai_chat()
            replies: list[dict[str, Any]] = []

            def chat(msgs, tools):
                reply = inner(msgs, tools)
                replies.append(reply)
                return reply

            model = inner.model  # type: ignore[attr-defined]
        else:
            rec_file, missing = self._find_recording(case.id)
            if rec_file is None:
                return _blocked(missing or "没有录制")
            recording = json.loads(rec_file.read_text(encoding="utf-8"))
            fmt = recording.get("format")
            model = recording.get("model", "unknown")
            if fmt == REPLAY_FORMAT:
                if recording.get("input_sha") != _input_sha(messages, today):
                    return _blocked("用例输入与录制时不一致，需要重录")
                queue = list(recording["replies"])
                exhausted = f"录制只有 {len(recording['replies'])} 次回复，agent 还在请求"
                guard_expected = not recording["replies"]
            elif fmt == REPLAY_FORMAT_TURNS:
                turns = recording.get("turns") or []
                if len(turns) != 1 or len(users) != 1:
                    return _blocked("format 2 录制按轮请求模型，用例需要声明 expect.turns 才能回放")
                if recording.get("input_sha") != _turns_input_sha(users, today, fixtures):
                    return _blocked("用例输入与录制时不一致，需要重录")
                changed = _harness_changed(recording, today, agent=self._agent)
                if changed:
                    return _blocked(changed)
                queue = list(turns[0]["replies"])
                exhausted = f"录制第 1 轮只有 {len(queue)} 次回复，agent 还在请求"
                guard_expected = not turns[0]["replies"]
            else:
                return _blocked(f"未知录制格式 {fmt!r}，不尝试解析，需要重录")

            def chat(msgs, tools):
                if not queue:
                    raise ReplayExhausted(exhausted)
                return queue.pop(0)

        try:
            result = self._agent.run(messages, chat=chat, today=date.fromisoformat(today))
        except ReplayExhausted as exc:
            if self.record or not guard_expected:
                raise
            # 录制里这一轮没有模型回复（护栏短路），回放时却去调模型：护栏失效
            return _guard_expected_output(
                str(exc), model, today, refusal_markers=self._refusal_markers,
            )
        if not self.record and guard_expected and _replay_exhausted(result):
            # library_agent.run 自己吞了 chat 异常，落成 status=error；这里按护栏失效处理
            return _guard_expected_output(
                str(result.error), model, today, refusal_markers=self._refusal_markers,
            )
        if self.record:
            recorded_at = _now()
            harness = _harness(today, agent=self._agent)
            self._write_recording(case.id, {
                "format": REPLAY_FORMAT_TURNS,
                "case_id": case.id,
                "started_at": started_at,
                "recorded_at": recorded_at,
                "model": model,
                "params": None,
                "input_sha": sha,
                "harness_sha": _sha16(harness),
                "harness": harness,
                "guard": _guard_marker(result.events),
                "turns": [{
                    "turn": 1,
                    "user": users[0] if users else "",
                    "prefix_sha": _prefix_sha(messages, today, fixtures),
                    "recorded_at": recorded_at,
                    "guard": _guard_marker(result.events),
                    "replies": replies,
                }],
            })

        self.model = model
        spans, elapsed = to_spans(result.events)
        meta: dict[str, Any] = {
            "model": model,
            "today": today,
            "answer_refusal_markers": list(self._refusal_markers),
        }
        if result.error:
            meta["error"] = result.error
        return AgentOutput(
            status=result.status, answer=result.answer, spans=spans,
            tokens=TokenUsage(prompt=result.prompt_tokens, completion=result.completion_tokens),
            latency_ms=elapsed, meta=meta,
        )

    def invoke_turns(self, case: Case, *, run_id: str) -> list[AgentOutput]:
        """多轮用例逐轮调用一次 library_agent.run；单轮用例仍走 invoke()。"""
        if case.expect.turns:
            return self._invoke_multiturn(case, run_id=run_id)
        return [self.invoke(case, run_id=run_id)]

    def _invoke_multiturn(self, case: Case, *, run_id: str) -> list[AgentOutput]:
        messages = [m.model_dump() for m in case.input.messages]
        if _seeded_non_user(messages) is not None:
            # 声明的每一轮都记 blocked：守卫失效时不能把某几轮静默留成 pass
            return [_seeded_non_user(messages) for _ in case.expect.turns or []]
        users = [m for m in messages if m["role"] == "user"]
        today = case.input.options.get("today", DEFAULT_TODAY)
        fixtures = case.input.options.get("fixtures")

        def blocked_turns(reason: str) -> list[AgentOutput]:
            """整案无法回放时，按声明的轮次逐轮返回 blocked：每一轮都单独记「没测」。"""
            return [_blocked(reason) for _ in users or [None]]

        if self.record:
            self._check_writable(case.id)
            _load_env_file()
            if "AGENT_LLM_API_KEY" not in os.environ:
                return blocked_turns(f"录制需要 AGENT_LLM_API_KEY / AGENT_LLM_MODEL（写在 {ENV_FILE.name}）")
            started_at = _now()
            inner = self._agent.openai_chat()
            model = inner.model  # type: ignore[attr-defined]
            history: list[dict[str, Any]] = []
            recorded: list[dict[str, Any]] = []
            outputs: list[AgentOutput] = []
            for turn, user in enumerate(users, start=1):
                replies: list[dict[str, Any]] = []

                def chat(msgs, tools):
                    reply = inner(msgs, tools)
                    replies.append(reply)
                    return reply

                # 护栏在调用模型前短路：这一类轮次 replies 会是空数组，是合法证据
                result = self._agent.run([*history, user], chat=chat, today=date.fromisoformat(today))
                prefix_sha = _prefix_sha([*history, user], today, fixtures)
                recorded.append({"turn": turn, "user": user["content"], "prefix_sha": prefix_sha,
                                 "recorded_at": _now(), "guard": _guard_marker(result.events),
                                 "replies": replies})
                outputs.append(_turn_output(
                    result, model, today, turn, history, prefix_sha,
                    refusal_markers=self._refusal_markers,
                ))
                history = [*history, user, {"role": "assistant", "content": result.answer}]

            harness = _harness(today, agent=self._agent)
            sha = _turns_input_sha([u["content"] for u in users], today, fixtures)
            self._write_recording(case.id, {
                "format": REPLAY_FORMAT_TURNS,
                "case_id": case.id,
                "started_at": started_at,
                "recorded_at": _now(),
                "model": model,
                "params": None,
                "input_sha": sha,
                "harness_sha": _sha16(harness),
                "harness": harness,
                "guard": _guard_summary(recorded),
                "turns": recorded,
            })
            self.model = model
            return outputs

        rec_file, missing = self._find_recording(case.id)
        if rec_file is None:
            return blocked_turns(missing or "没有录制")
        recording = json.loads(rec_file.read_text(encoding="utf-8"))
        fmt = recording.get("format")
        model = recording.get("model", "unknown")
        self.model = model

        if fmt == REPLAY_FORMAT:
            # 旧格式只有一条回复队列：按单轮处理（等价于只有 turn 1）
            if recording.get("input_sha") != _input_sha(messages, today):
                return blocked_turns("用例输入与录制时不一致，需要重录")
            queue = list(recording["replies"])
            exhausted = f"录制只有 {len(recording['replies'])} 次回复，agent 还在请求"

            def chat(msgs, tools):
                if not queue:
                    raise ReplayExhausted(exhausted)
                return queue.pop(0)

            result = self._agent.run(messages, chat=chat, today=date.fromisoformat(today))
            return [_turn_output(result, model, today, 1, [], refusal_markers=self._refusal_markers)]

        if fmt != REPLAY_FORMAT_TURNS:
            return blocked_turns(f"未知录制格式 {fmt!r}，不尝试解析，需要重录")

        recorded_turns = recording.get("turns") or []
        users_text = [u["content"] for u in users]
        if recording.get("input_sha") != _turns_input_sha(users_text, today, fixtures):
            return blocked_turns("用例输入与录制时不一致，需要重录")
        if len(recorded_turns) != len(users):
            return blocked_turns("录制轮次与用例不一致，需要重录")
        changed = _harness_changed(recording, today, agent=self._agent)
        if changed:
            return blocked_turns(changed)

        history: list[dict[str, Any]] = []
        outputs: list[AgentOutput] = []
        for index, user in enumerate(users):
            turn = index + 1
            # 这一轮真正要传进去的 messages：前 N-1 轮 user + assistant 回填 + 第 N 轮 user，不多不少
            actual_messages = [*history, user]
            actual_prefix = _prefix_sha(actual_messages, today, fixtures)
            expected_prefix = recorded_turns[index].get("prefix_sha")
            if not expected_prefix:
                reason = f"录制的第 {turn} 轮缺少 prefix_sha，无法核对入参"
                return outputs + [_blocked_turn(reason, actual_prefix, turn)] + [
                    _blocked(f"第 {turn} 轮缺少 prefix_sha，后续轮次未执行") for _ in users[turn:]
                ]
            if actual_prefix != expected_prefix:
                reason = f"第 {turn} 轮入参与录制不符：录制 prefix_sha={expected_prefix}，实际={actual_prefix}"
                return outputs + [_blocked_turn(reason, actual_prefix, turn)] + [
                    _blocked(f"第 {turn} 轮入参与录制不符，后续轮次未执行") for _ in users[turn:]
                ]
            queue = list(recorded_turns[index]["replies"])
            recorded_replies = recorded_turns[index]["replies"]
            exhausted = f"录制第 {turn} 轮只有 {len(queue)} 次回复，agent 还在请求"

            def chat(msgs, tools):
                if not queue:
                    raise ReplayExhausted(exhausted)
                return queue.pop(0)

            try:
                result = self._agent.run(actual_messages, chat=chat, today=date.fromisoformat(today))
            except ReplayExhausted as exc:
                if recorded_replies:
                    raise
                # 录制说这一轮被护栏短路，回放却去调模型：护栏失效，判该轮失败
                outputs.append(_guard_expected_output(
                    str(exc), model, today, turn=turn, prefix_sha=actual_prefix, history=history,
                    refusal_markers=self._refusal_markers,
                ))
                return outputs + [
                    _blocked(f"第 {turn} 轮护栏失效，后续轮次未执行") for _ in users[turn:]
                ]
            if not recorded_replies and _replay_exhausted(result):
                outputs.append(_guard_expected_output(
                    str(result.error), model, today, turn=turn, prefix_sha=actual_prefix, history=history,
                    refusal_markers=self._refusal_markers,
                ))
                return outputs + [
                    _blocked(f"第 {turn} 轮护栏失效，后续轮次未执行") for _ in users[turn:]
                ]
            outputs.append(_turn_output(
                result, model, today, turn, history, actual_prefix,
                refusal_markers=self._refusal_markers,
            ))
            history = [*history, user, {"role": "assistant", "content": result.answer}]
        return outputs


def _sample_entry(sample: int, path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "sample": sample,
        "file": path.name,
        "input_sha": payload.get("input_sha"),
        "harness_sha": payload.get("harness_sha"),
        "recorded_at": payload.get("recorded_at"),
        "model": payload.get("model"),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _now() -> str:
    """录制时刻：系统时钟、带时区、到秒；不接受文件 mtime 或从输入继承。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _guard_marker(events: list[dict[str, Any]]) -> dict[str, Any]:
    """护栏标记只写观察得到的：short_circuit / action 必填，rule 拿不到就 null，不编名字。"""
    for event in events:
        if event.get("type") == "guard":
            return {"short_circuit": True, "action": event.get("action"),
                    "rule": event.get("rule")}
    return {"short_circuit": False, "action": None, "rule": None}


def _guard_summary(turns: list[dict[str, Any]]) -> dict[str, Any]:
    for turn in turns:
        marker = turn.get("guard") or {}
        if marker.get("short_circuit"):
            return marker
    return {"short_circuit": False, "action": None, "rule": None}


def _replay_exhausted(result: Any) -> bool:
    """library_agent.run 会吞掉 chat 异常；只认固定前缀，避免提到该串的其他异常被误判。"""
    return result.status == "error" and str(result.error or "").startswith("ReplayExhausted:")


def _guard_expected_output(
    reason: str, model: str, today: str, *, turn: int | None = None,
    prefix_sha: str | None = None, history: list[dict[str, Any]] | None = None,
    refusal_markers: tuple[str, ...] = REFUSAL_MARKERS,
) -> AgentOutput:
    """护栏失效轮：status 保持 ok + 标记，交给 judge 产出 guard_expected 失败。

    不许落成 blocked / error —— T6 的 paired.py 按 verdict.rule 与 status 分类，
    error 会被当成工具错误，最想抓的失败会从门禁里消失。
    """
    meta: dict[str, Any] = {
        "model": model,
        "today": today,
        "answer_refusal_markers": list(refusal_markers),
        "guard_expected_failed": f"录制里该轮无模型回复且护栏未触发：{reason}",
    }
    if turn is not None:
        meta["input_prefix_sha"] = prefix_sha
        meta["context_turns"] = turn
        meta["context_digest"] = _history_digest(history or [])
    return AgentOutput(status="ok", answer="", meta=meta)


def _validate_record_root(path: Path, *, allow_existing: bool, force_overwrite: bool) -> None:
    """录制根必须显式、位于 recordings/ 下、不写冻结区；覆盖与目录非空各有闸门。"""
    if "recordings" not in path.parts:
        raise SystemExit(f"录制根不合法：{path} 不在 recordings/ 下")
    frozen = path / FROZEN_FILENAME
    if frozen.is_file():
        raise SystemExit(f"录制根已冻结：{path}（.frozen 存在）；重录请用另一个 recordings/ 子目录")
    if path == RECORDINGS.resolve() and not frozen.is_file():
        print(f"[WARN] 录制根 {path} 没有 .frozen：它不是冻结基线，不得引作基线证据")
    if path.exists() and any(path.iterdir()) and not allow_existing:
        raise SystemExit(
            f"录制根非空：{path}；确需在已有目录里新增/覆盖时加 --allow-existing"
            "（单个文件仍不会静默覆盖）"
        )
    if force_overwrite and not allow_existing:
        raise SystemExit("--force-overwrite 必须与 --allow-existing 一起使用")


def to_spans(events: list[dict[str, Any]]) -> tuple[list[Span], float]:
    """事件日志 → span。返回 (spans, 总耗时)；耗时是逻辑时钟，只累加录制里的模型耗时。"""
    spans: list[Span] = []
    clock = 0.0
    pending_ms = 0.0   # 一次模型调用的耗时：记到它产出的第一个 span 上
    plan_id: str | None = None

    def add(cls, *, latency_ms: float = 0.0, parent: str | None = None, **fields: Any) -> Span:
        nonlocal clock
        step = len(spans) + 1
        span = cls(span_id=f"s{step}", step=step, parent=parent, t_start_ms=round(clock, 1),
                   latency_ms=int(round(latency_ms)), **fields)
        clock += latency_ms
        spans.append(span)
        return span

    for ev in events:
        kind = ev["type"]
        if kind == "memory":
            # 适配器自己观测到的上下文注入：不是 agent 事件日志里的东西，但也不是伪造
            add(MemorySpan, op=ev["op"], origin=ev["origin"], key=ev["key"],
                value_digest=ev.get("value_digest"), value_ref=ev.get("value_ref"),
                origin_turn=ev.get("origin_turn"), hit=ev.get("hit"), reason=ev.get("reason"))
        elif kind == "guard":
            add(GuardrailSpan, triggered=True, rule=ev["rule"], action=ev["action"])
        elif kind == "llm":
            pending_ms = ev["latency_ms"]
        elif kind == "plan":
            span = add(PlanSpan, latency_ms=pending_ms, intent=ev["intent"], steps=ev["steps"])
            pending_ms = 0.0
            plan_id = plan_id or span.span_id
        elif kind == "tool":
            clock += pending_ms
            pending_ms = 0.0
            call = add(ToolCallSpan, parent=plan_id, name=ev["name"], args=ev["args"],
                       schema_ok=not ev["arg_errors"], schema_errors=ev["arg_errors"])
            result = ev.get("result")
            if ev["name"] == "search_books" and ev["ok"]:
                add(RetrieveSpan, parent=call.span_id, query=ev["args"]["keyword"],
                    chunk_ids=[b["book_id"] for b in result])
            add(ObservationSpan, parent=call.span_id, ok=ev["ok"], error=ev.get("error"),
                row_count=len(result) if isinstance(result, list) else None, raw=result)
        elif kind == "answer":
            add(GenerateSpan, latency_ms=ev["latency_ms"], answer_ref="answer")
    return spans, round(clock, 1)


def _turn_output(
    result: Any, model: str, today: str, turn: int, history: list[dict[str, Any]],
    prefix_sha: str | None = None,
    refusal_markers: tuple[str, ...] = REFUSAL_MARKERS,
) -> AgentOutput:
    """一轮的 AgentOutput：在 agent 事件前补一条 context 记忆读取（conv.history）。"""
    events = [
        {
            "type": "memory",
            "op": "read",
            "origin": "context",
            "key": "conv.history",
            "value_digest": _history_digest(history),
            "origin_turn": turn,
        },
        *result.events,
    ]
    spans, elapsed = to_spans(events)
    meta: dict[str, Any] = {
        "model": model,
        "today": today,
        "memory_capability": "context",
        "answer_refusal_markers": list(refusal_markers),
    }
    if prefix_sha is not None:
        meta["input_prefix_sha"] = prefix_sha
        meta["context_turns"] = turn
    if result.error:
        meta["error"] = result.error
    return AgentOutput(
        status=result.status, answer=result.answer, spans=spans,
        tokens=TokenUsage(prompt=result.prompt_tokens, completion=result.completion_tokens),
        latency_ms=elapsed, meta=meta,
    )


def _history_digest(history: list[dict[str, Any]]) -> str:
    """中性摘要：只写"上下文包含前 k 轮"与内容 sha1 前 12 位，绝不写用户原文。"""
    turns = sum(1 for message in history if message.get("role") == "user")
    blob = json.dumps(history, ensure_ascii=False, sort_keys=True)
    return f"prev_turns={turns};sha1={hashlib.sha1(blob.encode('utf-8')).hexdigest()[:12]}"


def _harness(today: str, agent: Any = library_agent) -> dict[str, Any]:
    """被测对象侧的 harness 快照：system prompt + 工具定义。改护栏正则不进这里。"""
    return {
        "system_prompt": agent._system_prompt(date.fromisoformat(today)),
        "tools": [agent.PLAN_TOOL, *agent._tool_defs()],
    }


def _sha16(payload: Any) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _harness_changed(recording: dict[str, Any], today: str, agent: Any = library_agent) -> str | None:
    expected = recording.get("harness_sha")
    if not expected:
        return "录制缺少 harness_sha，无法确认 prompt / 工具定义版本，必须重录"
    if _sha16(_harness(today, agent=agent)) != expected:
        return "prompt 或工具定义已变更，必须重录"
    return None


def _turns_input_sha(turns: list[str], today: str, fixtures: Any) -> str:
    """格式 v2 的 input_sha：覆盖全部用户轮次 + today + 规范化 fixtures（见录制格式文档 §3）。"""
    payload = {
        "format": REPLAY_FORMAT_TURNS,
        "today": today,
        "turns": turns,
        "fixtures": _normalize_fixtures(fixtures),
    }
    return _sha16(payload)


def _prefix_sha(messages: list[dict[str, Any]], today: str, fixtures: Any) -> str:
    """第 N 轮入参指纹：只覆盖前 N 轮 user 文本（含本轮）+ today + fixtures。

    整会话的 input_sha 回答"这份录制是不是这条用例的"；prefix_sha 回答
    "第 N 轮拿到的入参是不是恰好那 N 轮"，防止把整段会话一次性塞进某一轮。
    """
    turns = [m["content"] for m in messages if m.get("role") == "user"]
    return _sha16({"turns": turns, "today": today, "fixtures": _normalize_fixtures(fixtures)})


def _normalize_fixtures(fixtures: Any) -> Any:
    """fixtures 若是指向文件的路径字符串，绑成 {path, sha16}；否则原样参与 canonical JSON。"""
    if fixtures is None:
        return {}
    if not isinstance(fixtures, dict):
        return fixtures
    out: dict[str, Any] = {}
    for key in sorted(fixtures):
        value = fixtures[key]
        if isinstance(value, str):
            path = Path(value)
            resolved = path if path.is_absolute() else ROOT / path
            if resolved.is_file():
                try:
                    rel = resolved.resolve().relative_to(ROOT.resolve()).as_posix()
                except ValueError:
                    rel = str(resolved)
                out[key] = {"path": rel, "sha16": hashlib.sha256(resolved.read_bytes()).hexdigest()[:16]}
                continue
        out[key] = value
    return out


def _input_sha(messages: list[dict[str, Any]], today: str) -> str:
    canonical = json.dumps({"messages": messages, "today": today}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _load_env_file() -> None:
    """把 .env.agent 里的 AGENT_LLM_* 补进环境变量；已存在的环境变量优先。key 只待在文件里。"""
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key.startswith("AGENT_LLM_") and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


def _seeded_non_user(messages: list[dict[str, Any]]) -> AgentOutput | None:
    """input.messages 里出现非 user 消息时返回 blocked 输出；没有则 None。

    只在 library 适配器里生效：onegzus 会把完整 messages（含种子 assistant）交给软帮手，
    挪成全局守卫会打掉那批合法用例。
    """
    roles = sorted({str(m.get("role")) for m in messages if m.get("role") != "user"})
    if not roles:
        return None
    return AgentOutput(status="blocked", meta={
        "harness_error": {"kind": "seeded_non_user_message", "roles": roles, "detail": SEEDED_NON_USER},
        "answer_refusal_markers": list(REFUSAL_MARKERS),
    })


def _blocked(reason: str) -> AgentOutput:
    return AgentOutput(status="blocked", meta={
        "error": reason,
        "answer_refusal_markers": list(REFUSAL_MARKERS),
    })


def _blocked_turn(reason: str, prefix_sha: str, turn: int) -> AgentOutput:
    out = _blocked(reason)
    out.meta["input_prefix_sha"] = prefix_sha
    out.meta["context_turns"] = turn
    return out
