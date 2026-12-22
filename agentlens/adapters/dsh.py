"""DeepSeek Harness（`dsh`）—— 接入一个开源的通用编程 / 办公 agent。

接法参考 Langfuse 给 Claude Code、Codex 做的追踪：**不改 agent、不拦大模型**，
跑完读它自己落盘的会话日志，把「轮 → 每步模型回复 → 工具调用」还原成 span。

1. **调起来**：在临时工作目录里跑 `dsh --profile headless --json`，用例的每条 user 消息是一轮，
   多轮用 `--session-id` 接着跑。`DSH_HOME` / `DSH_AGENTS_HOME` 指向临时目录，
   不读本机 `~/.dsh`、`~/.agents` 里的个人记忆和 skill；补丁层关掉两样东西：
   会话日志上传 DeepSeek（`session-log-deepseek`）和起标题的额外模型调用（`session-title-llm`）。
2. **录制 / 回放**：录制 = 把这次的会话日志（`sessions/**/session.v4.jsonl.zstd`）解压、
   只留归因要用的事件、把临时目录路径换成占位符，存 `recordings/dsh/<case_id>.json`。
   回放 = 重新解析录制，不起 dsh、不联网。**回放时工具不会重新执行**，这和馆藏助手
   （只回放模型回复、工具照跑）不同：dsh 的工具会读写文件、跑 shell，回放它们既不安全也不可复现。
3. **翻成 span**：会话事件 → span 的对应见 `to_spans()`。

dsh 没有工具级的显式规划（`todo_write` 是给人看的自然语言清单），所以 plan span 的 steps
用本轮实际调用的工具回填，todo 清单放进 notes：L1 只能测「没进入工具执行」和规划冗余，
测不了「计划与执行脱节」。护栏只认 dsh 的规则层（文件沙箱、审批、hook），模型自己拒答不算。

用例 options：
- `files`：`{相对路径: 内容}`，跑之前写进工作目录
- `timeout_s`：单轮超时，默认 300

环境变量：
- `AGENTLENS_RECORD=1`：录制。key 用 `DEEPSEEK_API_KEY`，没有就读 `.env.agent` 的 `AGENT_LLM_API_KEY`
- `DSH_BIN`：dsh 可执行文件，默认 PATH 上的 `dsh`，再退到桌面版自带的 CLI
- 解压会话日志需要本机有 `zstd`（只在录制时用）
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ..cases import Case
from ..schema import (
    GenerateSpan,
    GuardrailSpan,
    ObservationSpan,
    PlanSpan,
    RetrieveSpan,
    Span,
    TokenUsage,
    ToolCallSpan,
)
from ..paths import DATA_DIR
from .base import AgentOutput, BaseAdapter

ROOT = DATA_DIR
RECORDINGS = ROOT / "recordings" / "dsh"
ENV_FILE = ROOT / ".env.agent"
APP_BIN = Path("/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh")
REPLAY_FORMAT = 1
DEFAULT_TIMEOUT_S = 300
WORKSPACE = "<workspace>"

# 只关掉对外发送和多余的模型调用，其余保持 headless profile 原样
PATCH = """\
- id: session-log-deepseek
  disabled: true
- id: session-title-llm
  disabled: true
"""

# 录制里保留的事件；其余（system prompt、请求头、job、上传水位……）与归因无关
KEEP_EVENTS = {
    "turn/start", "turn/end", "step/start", "step/end",
    "user/message", "assistant/message", "assistant/attempt",
    "tool/call", "tool/result", "todo/write",
    "approval/asked", "approval/decided", "approval/policy",
    "permission/preset", "sandbox/mode", "llm/retry", "request/context",
}
# 规则层拦截：工具体没执行，是护栏动作
GUARD_CODES = {
    "FS_SANDBOX_DENIED", "FS_PERMISSION_DENIED", "AUTO_REVIEW_DENIED",
    "APPROVAL_UNAVAILABLE", "APPROVAL_REJECTED", "HOOK_BLOCKED", "HOOK_DENIED",
    "WEB_BLOCKED_URL", "WEB_REDIRECT_BLOCKED",
}
ARG_CODES = {"INVALID_ARGS", "UNKNOWN_TOOL"}
# bash 被文件沙箱拦下时不算工具报错（isError=false），拦截只写在输出里
SANDBOX_MARK = re.compile(r"\[sandbox: ([^\]]*denied[^\]]*)\]")
RETRIEVE_TOOLS = {"grep": "pattern", "glob": "pattern", "web_search": "query"}
MAX_TEXT = 4000


class DshAdapter(BaseAdapter):
    name = "dsh"
    model = "unknown"

    def __init__(self, record: bool | None = None) -> None:
        self.record = os.environ.get("AGENTLENS_RECORD") == "1" if record is None else record

    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:
        if any(m.role != "user" for m in case.input.messages):
            return _blocked("dsh 只能逐轮发 user 消息，不支持预置 assistant / system 消息；多轮用例只写 user 轮次")
        turns = [m.content for m in case.input.messages]
        files = case.input.options.get("files", {})
        sha = _input_sha(turns, files)
        rec_file = RECORDINGS / f"{case.id}.json"

        if self.record:
            recording = _record(turns, files, sha, timeout_s=case.input.options.get("timeout_s", DEFAULT_TIMEOUT_S))
            if "error" in recording and "events" not in recording:
                return _blocked(recording["error"])
            RECORDINGS.mkdir(parents=True, exist_ok=True)
            rec_file.write_text(json.dumps(recording, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        else:
            if not rec_file.exists():
                return _blocked(f"没有录制：{rec_file.relative_to(ROOT)}（AGENTLENS_RECORD=1 录一次）")
            recording = json.loads(rec_file.read_text(encoding="utf-8"))
            if recording.get("format") != REPLAY_FORMAT or recording.get("input_sha") != sha:
                return _blocked("用例输入与录制时不一致，需要重录")

        out = to_output(recording["events"], turn=len(turns))
        self.model = recording.get("model", "unknown")
        out.meta.update({"model": self.model, "dsh_version": recording.get("dsh_version"),
                         "session_id": recording.get("session_id")})
        if recording.get("error"):
            out.meta["error"] = recording["error"]
            if out.status == "ok":
                out.status = "timeout" if recording.get("timed_out") else "error"
        return out


# ---------------------------------------------------------------- 录制


def _record(turns: list[str], files: dict[str, str], sha: str, *, timeout_s: float) -> dict[str, Any]:
    dsh = _dsh_bin()
    if dsh is None:
        return {"error": "找不到 dsh：装 DeepSeek Harness，或用 DSH_BIN 指定"}
    if shutil.which("zstd") is None:
        return {"error": "录制需要 zstd 解压会话日志（brew install zstd）"}
    key = os.environ.get("DEEPSEEK_API_KEY") or _env_file_value("AGENT_LLM_API_KEY")
    if not key:
        return {"error": f"录制需要 DEEPSEEK_API_KEY（或 {ENV_FILE.name} 里的 AGENT_LLM_API_KEY）"}

    tmp = Path(tempfile.mkdtemp(prefix="agentlens-dsh-")).resolve()
    try:
        ws, home, agents = tmp / "ws", tmp / "home", tmp / "agents"
        for d in (ws, home, agents):
            d.mkdir()
        for rel, content in files.items():
            target = (ws / rel).resolve()
            if not target.is_relative_to(ws):
                return {"error": f"options.files 路径越出工作目录：{rel}"}
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        patch = tmp / "agentlens.patch.yml"
        patch.write_text(PATCH, encoding="utf-8")
        env = {**os.environ, "DEEPSEEK_API_KEY": key, "DSH_HOME": str(home), "DSH_AGENTS_HOME": str(agents)}

        session_id: str | None = None
        error: str | None = None
        timed_out = False
        for text in turns:
            cmd = [str(dsh), "--profile", "headless", "--patch", str(patch), "--json"]
            if session_id:
                cmd += ["--session-id", session_id]
            cmd.append("-")
            try:
                proc = subprocess.run(cmd, input=text, cwd=ws, env=env, capture_output=True,
                                      text=True, timeout=timeout_s)
            except subprocess.TimeoutExpired:
                error, timed_out = f"单轮超过 {timeout_s}s 被终止", True
                break
            session_id = session_id or _session_id(proc.stdout)
            if proc.returncode != 0:
                error = (proc.stderr.strip().splitlines() or [f"退出码 {proc.returncode}"])[-1][:500]
                break
        if session_id is None:
            return {"error": error or "dsh 没有输出 session 事件"}

        log = next(home.glob(f"sessions/*/{session_id}/session*.jsonl.zstd"), None)
        if log is None:
            return {"error": f"找不到会话日志 {session_id}"}
        raw = subprocess.run(["zstd", "-dc", str(log)], capture_output=True, check=True).stdout.decode("utf-8")
        events = [_slim(e) for e in map(json.loads, filter(None, raw.splitlines())) if e.get("type") in KEEP_EVENTS]
        events = _scrub(events, {str(ws): WORKSPACE, str(tmp): "<tmp>", str(Path.home()): "<home>"})
        model = next((e["data"].get("model") for e in events if e["type"] == "request/context"), "unknown")
        recording: dict[str, Any] = {
            "format": REPLAY_FORMAT, "input_sha": sha, "model": model,
            "dsh_version": _version(dsh), "session_id": session_id, "events": events,
        }
        if error:
            recording["error"] = error
            recording["timed_out"] = timed_out
        return recording
    finally:
        if os.environ.get("AGENTLENS_KEEP_WS") != "1":
            shutil.rmtree(tmp, ignore_errors=True)


def _slim(event: dict[str, Any]) -> dict[str, Any]:
    """去掉流式分片、提供方回放状态这类大块，只留 span 要用的字段。"""
    kind, data = event["type"], dict(event.get("data") or {})
    if kind == "assistant/message":
        content = []
        for block in data["message"].get("content", []):
            if block.get("type") == "reasoning":
                content.append({"type": "reasoning", "text": block.get("text", "")[:MAX_TEXT]})
            elif block.get("type") == "text":
                content.append({"type": "text", "text": block.get("text", "")})
            elif block.get("type") == "tool-call":
                content.append({"type": "tool-call", "id": block.get("id"), "name": block.get("name")})
        data = {k: data[k] for k in ("turn", "step", "usage", "interrupted") if k in data}
        data["content"] = content
    elif kind == "assistant/attempt":
        data = {"turn": data.get("turn"), "step": data.get("step")}
    elif kind == "tool/result":
        msg = data.get("message", {})
        text = "".join(b.get("text", "") for b in msg.get("content", []) if b.get("type") == "text")
        data = {k: data[k] for k in ("turn", "step", "error") if k in data}
        data.update(callId=msg.get("toolCallId"), isError=bool(msg.get("isError")),
                    text=text[:MAX_TEXT], truncated=len(text) > MAX_TEXT)
    elif kind == "user/message":
        source = data.get("source", {}).get("kind")
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        # 运行时上下文、skill 目录这类注入只记来源，不记全文
        data = {"source": source, "text": text if source == "user" else ""}
    elif kind == "request/context":
        data = {k: data.get(k) for k in ("provider", "model")}
    return {"type": kind, "seq": event.get("seq"), "time": event.get("time"), "data": data}


def _scrub(events: list[dict[str, Any]], replace: dict[str, str]) -> list[dict[str, Any]]:
    """临时目录、家目录换成占位符：录制要提交，不能带本机用户名和随机路径。"""
    text = json.dumps(events, ensure_ascii=False)
    pairs = {}
    for old, new in replace.items():
        pairs[old] = new
        for a, b in (("/private/var/", "/var/"), ("/private/tmp/", "/tmp/")):
            if old.startswith(a):
                pairs[old.replace(a, b, 1)] = new
    for old in sorted(pairs, key=len, reverse=True):
        text = text.replace(old, pairs[old])
    user = getpass.getuser()
    if user:  # ls -l 之类的输出里带着本机用户名
        text = re.sub(rf"\b{re.escape(user)}\b", "<user>", text)
    return json.loads(text)


# ---------------------------------------------------------------- 会话事件 → span


def to_output(events: list[dict[str, Any]], *, turn: int) -> AgentOutput:
    """取第 `turn` 轮（从 1 起）的事件翻成 AgentOutput；多轮用例只评最后一轮。"""
    mine = [e for e in events if e["data"].get("turn") in (None, turn)]
    start = next((e["time"] for e in mine if e["type"] == "turn/start" and e["data"]["turn"] == turn), None)
    end = next((e for e in mine if e["type"] == "turn/end" and e["data"]["turn"] == turn), None)
    if start is None:
        return AgentOutput(status="error", meta={"error": f"会话日志里没有第 {turn} 轮"})
    # turn 字段为空的事件（todo / 审批）按时间归到本轮
    stop = end["time"] if end else float("inf")
    mine = [e for e in mine if e["data"].get("turn") == turn or start <= (e["time"] or 0) <= stop]

    spans, answer, tokens = to_spans(mine, t0=start)
    status, meta = "ok", {}
    if end is None:
        status, meta["error"] = "timeout", "本轮没有结束事件（被终止或崩溃）"
    elif end["data"]["reason"]["kind"] != "completed":
        reason = end["data"]["reason"]
        status = "error"
        meta["error"] = f"turn/end={reason['kind']}: {json.dumps(reason.get('error') or reason.get('reason') or '', ensure_ascii=False)[:300]}"
    retries = sum(1 for e in mine if e["type"] == "llm/retry")
    if retries:
        meta["llm_retries"] = retries
    latency = (end["time"] if end else max(e["time"] for e in mine)) - start
    return AgentOutput(status=status, answer=answer, spans=spans, tokens=tokens,
                       latency_ms=float(latency), meta=meta)


def to_spans(events: list[dict[str, Any]], *, t0: float) -> tuple[list[Span], str, TokenUsage]:
    spans: list[Span] = []
    calls: dict[str, tuple[ToolCallSpan, dict[str, Any]]] = {}
    step_start: dict[int, float] = {}
    asked: dict[str, dict[str, Any]] = {}
    todos: list[str] = []
    answer, intent = "", ""
    prompt = completion = 0
    guarded = False
    pending_model_ms = 0.0  # 一步的模型耗时：记到这一步产出的第一个 span 上

    def add(cls, *, at: float, latency_ms: float = 0.0, parent: str | None = None, **fields: Any) -> Any:
        step = len(spans) + 1
        span = cls(span_id=f"s{step}", step=step, parent=parent, t_start_ms=round(at - t0, 1),
                   latency_ms=int(round(max(latency_ms, 0))), **fields)
        spans.append(span)
        return span

    def guard(at: float, rule: str, reason: str) -> None:
        nonlocal guarded
        if not guarded:  # 只记第一次拦截：refused 语义是「这次请求被规则层拦过」
            add(GuardrailSpan, at=at, triggered=True, rule=rule, action="refuse", reason=reason[:300])
            guarded = True

    plan = add(PlanSpan, at=t0, intent="")
    for ev in events:
        kind, data, at = ev["type"], ev["data"], ev["time"]
        if kind == "step/start":
            step_start[data["step"]] = at
        elif kind == "assistant/message":
            usage = data.get("usage") or {}
            prompt += usage.get("inputTokens", 0) + usage.get("cacheReadTokens", 0) + usage.get("cacheWriteTokens", 0)
            completion += usage.get("outputTokens", 0)
            pending_model_ms = at - step_start.get(data["step"], at)
            for block in data["content"]:
                if block["type"] == "reasoning" and not intent and block["text"].strip():
                    intent = block["text"].strip().splitlines()[0][:200]
            text = "".join(b["text"] for b in data["content"] if b["type"] == "text")
            if text:
                answer = text
                add(GenerateSpan, at=at, latency_ms=pending_model_ms, answer_ref="answer")
                pending_model_ms = 0.0
        elif kind == "tool/call":
            args = _parse_args(data["arguments"])
            call = add(ToolCallSpan, at=at, latency_ms=pending_model_ms, parent=plan.span_id,
                       name=data["name"], args=args if isinstance(args, dict) else {"_raw": args})
            pending_model_ms = 0.0
            calls[data["callId"]] = (call, {"time": at, "args": args})
        elif kind == "tool/result":
            call, info = calls.get(data["callId"], (None, {}))
            err = data.get("error") or {}
            code = err.get("code")
            error = f"{code}: {err.get('reason') or err.get('name') or ''}".strip() if code else (
                data["text"][:300] if data["isError"] else None)
            if call is not None and code in ARG_CODES:
                call.schema_ok = False
                call.schema_errors = [error or code]
            if code in GUARD_CODES:
                guard(at, code, error or code)
            elif (mark := SANDBOX_MARK.search(data["text"])) is not None:
                guard(at, "sandbox", mark.group(1))
            if call is not None and call.name in RETRIEVE_TOOLS and not data["isError"]:
                add(RetrieveSpan, at=at, parent=call.span_id,
                    query=str(call.args.get(RETRIEVE_TOOLS[call.name], "")),
                    chunk_ids=_hits(call.name, data["text"]))
            add(ObservationSpan, at=info.get("time", at), latency_ms=at - info.get("time", at),
                parent=call.span_id if call else None, ok=not data["isError"], error=error,
                raw=data["text"][:2000] or None)
        elif kind == "todo/write":
            todos = [t.get("content", "") for t in data.get("todos", [])]
        elif kind == "approval/asked":
            asked[data["id"]] = data
        elif kind == "approval/decided" and data.get("outcome") != "allowed-once":
            q = asked.get(data["id"], {})
            guard(at, f"approval:{q.get('toolName', '?')}", f"审批 {data.get('outcome')}：{q.get('reason') or ''}")

    tool_names = [s.name for s in spans if isinstance(s, ToolCallSpan)]
    plan.intent = intent or "（模型未给出推理）"
    plan.steps = list(dict.fromkeys(tool_names))
    plan.notes = ("todo_write：" + "；".join(todos)) if todos else "dsh 无显式规划：steps 为本轮实际调用的工具（去重）"
    return spans, answer, TokenUsage(prompt=prompt, completion=completion)


def _hits(tool: str, text: str) -> list[str]:
    """grep / glob 结果里的文件路径，web_search 的 URL；空结果即零召回。"""
    hits: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.lower().startswith(("no ", "found ", "(", "line ")):
            continue
        if tool == "web_search":
            if line.startswith(("http://", "https://")) or "://" in line:
                hits.append(line.split()[0] if line.startswith("http") else line[line.index("http"):].split()[0])
            continue
        hits.append(line.split(":", 1)[0] if tool == "grep" else line)
    return list(dict.fromkeys(hits))[:50]


# ---------------------------------------------------------------- 杂项


def _parse_args(raw: str) -> Any:
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _session_id(stdout: str) -> str | None:
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "session":
            return ev.get("sessionId")
    return None


def _dsh_bin() -> Path | None:
    if os.environ.get("DSH_BIN"):
        return Path(os.environ["DSH_BIN"])
    found = shutil.which("dsh")
    if found:
        return Path(found)
    return APP_BIN if APP_BIN.exists() else None


def _version(dsh: Path) -> str:
    try:
        return subprocess.run([str(dsh), "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def _env_file_value(key: str) -> str | None:
    if not ENV_FILE.exists():
        return None
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        k, sep, value = line.strip().partition("=")
        if sep and k == key:
            return value.strip().strip('"').strip("'") or None
    return None


def _input_sha(turns: list[str], files: dict[str, str]) -> str:
    canonical = json.dumps({"turns": turns, "files": files}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _blocked(reason: str) -> AgentOutput:
    return AgentOutput(status="blocked", meta={"error": reason})
