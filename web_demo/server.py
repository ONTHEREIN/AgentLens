"""AgentLens 审计台：记录并可视化智能体的思考—行动链路，辅助缺陷定位与人工复核。

只做一层薄 HTTP 封装：执行/判定/归因复用 agentlens 管线，数据统计在 agentlens.audit，
页面上的数字全部从 results/ 与 reviews/ 现算。

    .venv/bin/python web_demo/server.py
    → http://127.0.0.1:8765

绑本机回环地址。页面发起的运行一律走回放（不调用被测模型）；LLM 裁判优先命中
judgements/ 缓存，未命中且配置了 .env.judge 时才联网。线上对话日志位置见 ONEGZUS_TRACE_DIR。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens import audit  # noqa: E402
from agentlens.adapters.base import BaseAdapter  # noqa: E402
from agentlens.adapters.campus_copilot import CampusCopilotAdapter  # noqa: E402
from agentlens.adapters.dsh import DshAdapter  # noqa: E402
from agentlens.adapters.library import LibraryAdapter  # noqa: E402
from agentlens.adapters.onegzus import OneGzusAdapter  # noqa: E402
from agentlens.cases import Case, CaseError, load_cases  # noqa: E402
from agentlens.judge.llm import JudgeConfig  # noqa: E402
from agentlens.runner import run  # noqa: E402
from agentlens.schema import LAYER_NAMES, SPAN_KINDS  # noqa: E402

WEB_DIR = Path(__file__).resolve().parent / "static"
RESULTS_DIR = ROOT / "results"
LABELS_FILE = ROOT / "reviews" / "labels.jsonl"
QUEUES_FILE = ROOT / "reviews" / "queues.json"
LOOPS_DIR = ROOT / "reviews" / "loops"
DEFECTS_FILE = ROOT / "docs" / "缺陷清单.md"
# 软帮手线上对话日志（聊天页每轮一行），审计台按天读成 chat-<日期> 运行
CHAT_DIR = Path(os.environ.get(
    "ONEGZUS_TRACE_DIR", ROOT.parent / "GZUS-PRO-agent" / "services" / "api" / "data" / "traces",
))
RUN_ID = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
DEFECT_ID = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{0,63}$")
VERDICT_ALIASES = {
    "fixed": "fixed",
    "fluctuation": "fluctuation",
    "fluctuated": "fluctuation",
    "regression": "regression",
    "regressed": "regression",
    "inconclusive": "inconclusive",
    "insufficient": "inconclusive",
}

# 用例集：目录 + 被测对象。onegzus 在页面上只回放，绝不重新录制（录制会调用真实模型）
SUITES: dict[str, dict] = {
    "onegzus": {
        "short": "软帮手 · 真实录制",
        "target": "onegzus",
        "label": "软帮手智能体（真实录制）",
        "dir": ROOT / "cases" / "onegzus",
        "adapter": lambda: OneGzusAdapter(record=False),
    },
    "generated": {
        "short": "软帮手 · LLM 改写",
        "target": "onegzus",
        "label": "软帮手 · LLM 保义改写（只回放）",
        "dir": ROOT / "cases" / "generated",
        "adapter": lambda: OneGzusAdapter(record=False),
    },
    # 注入集：失败是造出来的，页面上看检出率而不是可靠性分
    "faults": {
        "short": "软帮手 · 故障注入",
        "target": "onegzus",
        "label": "软帮手 · 数据面故障注入",
        "dir": ROOT / "cases" / "faults",
        "adapter": lambda: OneGzusAdapter(record=False),
        "injected": True,
    },
    "calibration": {
        "short": "归因校准集",
        "target": "onegzus",
        "label": "归因校准 · 录制变异（只回放）",
        "dir": ROOT / "cases" / "calibration",
        "adapter": lambda: OneGzusAdapter(record=False),
        "injected": True,
    },
    "library": {
        "short": "馆藏助手",
        "target": "library",
        "label": "馆藏助手 · 接入示例（只回放）",
        "dir": ROOT / "cases" / "library",
        "adapter": lambda: LibraryAdapter(record=False),
    },
    "multiturn": {
        "short": "馆藏 · 多轮与记忆",
        "target": "library",
        "label": "馆藏助手 · 多轮与记忆套件（只回放）",
        "dir": ROOT / "cases" / "multiturn",
        "adapter": lambda: LibraryAdapter(record=False),
    },
    "dsh": {
        "short": "DeepSeek Harness",
        "target": "dsh",
        "label": "DeepSeek Harness · 会话日志接入（只回放）",
        "dir": ROOT / "cases" / "dsh",
        "adapter": lambda: DshAdapter(record=False),
    },
    "seed": {
        "short": "CampusCopilot 种子",
        "target": "campus_copilot",
        "label": "CampusCopilot 桩对象（种子用例）",
        "dir": ROOT / "cases",
        "adapter": CampusCopilotAdapter,
    },
}

# 被测对象：概览按它分组，一个被测对象下可以有多个用例集
TARGETS = {
    "onegzus": "软帮手",
    "library": "馆藏助手",
    "dsh": "DeepSeek Harness",
    "campus_copilot": "CampusCopilot",
}

SYSTEM_QUEUE_NAMES = {
    "conflict": "规则与 LLM 不一致",
    "llm_only": "只有 LLM 判出问题",
    "uncertain": "归因器定不了层",
    "failure": "失败样本复查",
    "unjudged": "LLM 裁判未判定",
}

RUN_LOCK = threading.Lock()
LOOPS_LOCK = threading.Lock()


def defect_catalog() -> list[dict]:
    """缺陷清单总表（docs/缺陷清单.md）里的编号与一句话，复核时关联缺陷用；清单是唯一来源。"""
    if not DEFECTS_FILE.is_file():
        return []
    rows = re.findall(r"^\| (D-\d{3}) \| (L\d) \| (\S+) \| ([^|]+?) \|", DEFECTS_FILE.read_text(encoding="utf-8"), re.M)
    return [{"id": d, "layer": layer, "severity": sev, "title": title} for d, layer, sev, title in rows]


def _normalize_verdict(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    if not key:
        return None
    return VERDICT_ALIASES.get(key, value.strip())


def _normalize_defect(raw: dict, fallback_id: str, catalog_entry: dict | None = None) -> dict:
    """将单条闭环记录与 catalog 元信息合并，并归一化裁决枚举；未发生的阶段保持缺席/None。"""
    rec = dict(raw)
    defect_id = str(raw.get("id") or fallback_id)
    cat = catalog_entry or {}

    attribution = rec.get("attribution") if isinstance(rec.get("attribution"), dict) else None
    verification = dict(rec["verification"]) if isinstance(rec.get("verification"), dict) else None

    if verification is not None and "verdict" in verification:
        verification["verdict"] = _normalize_verdict(verification.get("verdict"))
        rec["verification"] = verification

    verdict = _normalize_verdict(raw.get("verdict"))
    if verdict is None and verification is not None:
        verdict = _normalize_verdict(verification.get("verdict"))
    if verification is not None and verification.get("verdict") is None and verdict is not None:
        verification["verdict"] = verdict
        rec["verification"] = verification

    rec["id"] = defect_id
    rec["title"] = raw.get("title") or cat.get("title")
    rec["object"] = raw.get("object") or ("软帮手" if cat else None)
    rec["layer"] = raw.get("layer") or (attribution.get("layer") if attribution else None) or cat.get("layer")
    rec["severity"] = raw.get("severity") or cat.get("severity")
    rec["round"] = raw.get("round")
    rec["verdict"] = verdict
    rec["discovered_at"] = raw.get("discovered_at")
    rec["updated_at"] = raw.get("updated_at")
    return rec


def list_defects(loops_dir: Path | None = None) -> list[dict]:
    """合并 reviews/loops/*.json 与 defect_catalog()，返回前端 /api/defects 所需列表。"""
    base_dir = LOOPS_DIR if loops_dir is None else loops_dir
    catalog_list = defect_catalog()
    catalog_map = {d["id"]: d for d in catalog_list}

    loop_records: dict[str, dict] = {}
    if base_dir.is_dir():
        for path in sorted(base_dir.glob("*.json")):
            if not path.is_file():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            defect_id = str(raw.get("id") or path.stem)
            loop_records[defect_id] = _normalize_defect(raw, defect_id, catalog_map.get(defect_id))

    result: list[dict] = []
    seen: set[str] = set()
    for d in catalog_list:
        did = d["id"]
        seen.add(did)
        if did in loop_records:
            result.append(loop_records[did])
        else:
            result.append({
                "id": did,
                "title": d["title"],
                "object": "软帮手",
                "layer": d["layer"],
                "severity": d["severity"],
                "round": None,
                "verdict": None,
                "discovered_at": None,
                "updated_at": None,
            })

    for did in sorted(k for k in loop_records if k not in seen):
        result.append(loop_records[did])
    return result


def approve_defect(defect_id: str, payload: dict, loops_dir: Path | None = None) -> dict:
    """校验并落盘缺陷审批记录，返回更新后的归一化缺陷对象。"""
    if not DEFECT_ID.fullmatch(defect_id):
        raise ValueError("缺陷 ID 非法")
    by = str(payload.get("by") or "").strip()
    decision = str(payload.get("decision") or "").strip()
    note = str(payload.get("note") or "").strip()
    if not by or not decision:
        raise ValueError("审批人（by）与结论（decision）不能为空")

    base_dir = (LOOPS_DIR if loops_dir is None else loops_dir).resolve()
    target = (base_dir / f"{defect_id}.json").resolve()
    if target.parent != base_dir:
        raise ValueError("缺陷 ID 非法")

    catalog_map = {d["id"]: d for d in defect_catalog()}
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    with LOOPS_LOCK:
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"闭环文件损坏：{exc}") from exc
            if not isinstance(raw, dict):
                raise ValueError("闭环文件格式必须是 JSON 对象")
        elif defect_id in catalog_map:
            cat = catalog_map[defect_id]
            raw = {
                "id": defect_id,
                "title": cat["title"],
                "object": "软帮手",
                "layer": cat["layer"],
                "severity": cat["severity"],
            }
        else:
            raise FileNotFoundError(f"缺陷不存在：{defect_id}")

        raw["id"] = defect_id
        raw["approval"] = {
            "by": by,
            "at": now_iso,
            "decision": decision,
            "note": note,
        }
        raw["updated_at"] = now_iso

        base_dir.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)

    return _normalize_defect(raw, defect_id, catalog_map.get(defect_id))


def catalog_payload(suites: dict[str, list[Case]]) -> dict:
    return {
        "app": "AgentLens 审计台",
        "dimensions": [{"id": key, "label": label} for key, label in audit.DIMENSION_LABELS.items()],
        "layers": LAYER_NAMES,
        "span_kinds": list(SPAN_KINDS),
        "span_labels": audit.SPAN_LABELS,
        "review_targets": audit.LABEL_TARGETS,
        "dispositions": audit.DISPOSITIONS,
        "defects": defect_catalog(),
        "judge_configured": JudgeConfig.load() is not None,
        "targets": TARGETS,
        "queue_reasons": audit.QUEUE_REASONS,
        "suites": [
            {"id": sid, "label": SUITES[sid]["label"], "short": SUITES[sid]["short"],
             "target": SUITES[sid]["target"], "cases": len(cases), "injected": SUITES[sid].get("injected", False)}
            for sid, cases in suites.items()
        ],
    }


def execute_run(
    suite_cases: list[Case], adapter: BaseAdapter, selected: list[str], llm_judge: bool, name: str | None = None,
) -> dict:
    chosen = suite_cases
    if selected:
        wanted = set(selected)
        unknown = wanted - {c.id for c in suite_cases}
        if unknown:
            raise ValueError(f"未知用例：{', '.join(sorted(unknown))}")
        chosen = [c for c in suite_cases if c.id in wanted]
    if not chosen:
        raise ValueError("筛完没有用例：拒绝生成 100% 通过的假报告")
    with RUN_LOCK:
        result = run(chosen, adapter, out_dir=RESULTS_DIR, seed=42, llm_judge=llm_judge, name=name)
    return {"run_id": result.run_id}


class AgentLensHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], suites: dict[str, list[Case]], loops_dir: Path | None = None) -> None:
        super().__init__(address, AgentLensHandler)
        self.suites = suites
        self.loops_dir = loops_dir
        self.case_index = {c.id: c for cases in suites.values() for c in cases}
        self.suite_of = {c.id: sid for sid, cases in suites.items() for c in cases}


class AgentLensHandler(BaseHTTPRequestHandler):
    server: AgentLensHTTPServer

    def log_message(self, fmt: str, *args) -> None:  # 保持终端干净
        return

    # -- helpers -----------------------------------------------------
    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _send_error_json(self, message: str, status: int = 400) -> None:
        self._send_json({"error": message}, status=status)

    def _serve_static(self, path: str) -> None:
        rel = path.lstrip("/") or "index.html"
        target = (WEB_DIR / rel).resolve()
        if WEB_DIR.resolve() not in target.parents and target != WEB_DIR.resolve():
            self._send_error_json("非法路径", 403)
            return
        if not target.is_file():
            self._send_error_json("文件不存在", 404)
            return

        body = target.read_bytes()
        mime, _ = mimetypes.guess_type(target.name)
        self.send_response(200)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _run_dir(self, run_id: str) -> Path | None:
        if not RUN_ID.match(run_id):
            return None
        target = RESULTS_DIR / run_id
        return target if (target / "traces.jsonl").is_file() else None

    def _detail(self, run_id: str) -> dict | None:
        """用例运行读 results/；chat-<日期> 读线上对话日志并即时判定（裁判命中缓存则不联网）。"""
        if not RUN_ID.match(run_id):
            return None
        chat = audit.chat_file(CHAT_DIR, run_id)
        if chat is not None:
            return audit.chat_detail(chat, JudgeConfig.load())
        run_dir = self._run_dir(run_id)
        return None if run_dir is None else audit.run_detail(run_dir, self.server.case_index, self.server.suite_of)

    def _labels(self) -> dict[str, dict]:
        return {
            f"{key}|{target}": label
            for (key, target), label in audit.latest_labels(audit.load_labels(LABELS_FILE)).items()
        }

    def _queue(self) -> dict:
        return audit.review_queue(
            RESULTS_DIR, CHAT_DIR, self.server.case_index, audit.load_labels(LABELS_FILE), self.server.suite_of,
        )

    def _system_queues(self) -> list[dict]:
        """系统建议的队列：按入队原因各成一队，现算不落盘（每条用例只看最近一次运行）。"""
        items = self._queue()["items"]
        out = []
        for reason, desc in audit.QUEUE_REASONS.items():
            mine = [i for i in items if reason in i["reasons"]]
            if not mine:
                continue
            out.append({
                "id": f"sys-{reason}", "name": SYSTEM_QUEUE_NAMES.get(reason, desc), "rule": desc, "blind": False,
                "system": True, "total": len(mine), "done": sum(1 for i in mine if i["reviewed"]),
                "items": [{"run_id": i["run_id"], "case_id": i["case_id"], "trace_key": i["trace_key"],
                           "done": i["reviewed"], "family": i["family"]} for i in mine],
            })
        return out

    def _queues(self) -> list[dict]:
        labels = audit.load_labels(LABELS_FILE)
        custom = [audit.queue_view(q, labels) for q in audit.load_queues(QUEUES_FILE)]
        for q in custom:
            q["system"] = False
            for item in q["items"]:
                item["family"] = audit.family_of(item["case_id"])
        return sorted(custom, key=lambda q: q["created_at"], reverse=True) + self._system_queues()

    def _post_queues(self, path: str, payload: dict) -> None:
        if path.endswith("/items"):
            qid = path.removeprefix("/api/queues/").removesuffix("/items")
            queue = audit.add_to_queue(QUEUES_FILE, qid, payload.get("items") or [])
            self._send_json(audit.queue_view(queue, audit.load_labels(LABELS_FILE)))
            return
        items, rule = payload.get("items") or [], None
        sample = payload.get("sample")
        if isinstance(sample, dict):
            run_ids = sample.get("run_ids") or []
            dirs = [self._run_dir(r) for r in run_ids]
            if not run_ids or None in dirs:
                raise ValueError("抽样要指定存在的运行")
            items, rule = audit.sample_items(
                dirs, self.server.case_index, int(sample.get("n", 40)), int(sample.get("seed", 20261115)),
            )
        if not items:
            raise ValueError("队列里至少要有一条")
        queue = audit.create_queue(QUEUES_FILE, payload.get("name", ""), items, blind=bool(payload.get("blind")), rule=rule)
        self._send_json(audit.queue_view(queue, audit.load_labels(LABELS_FILE)))

    def _read_json_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_error_json("Content-Length 非法")
            return None
        if length > 1_000_000:
            self._send_error_json("请求体过大", 413)
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json("请求体必须是合法 JSON")
            return None
        if not isinstance(payload, dict):
            self._send_error_json("请求体必须是 JSON 对象")
            return None
        return payload

    # -- routes ------------------------------------------------------
    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = url.path
        if path == "/api/health":
            self._send_json({"ok": True})
        elif path == "/api/catalog":
            self._send_json(catalog_payload(self.server.suites))
        elif path == "/api/runs":
            self._send_json({"runs": audit.list_runs(RESULTS_DIR, CHAT_DIR, self.server.suite_of)})
        elif path.startswith("/api/runs/"):
            detail = self._detail(path.removeprefix("/api/runs/"))
            if detail is None:
                self._send_error_json("运行不存在", 404)
                return
            detail["labels"] = self._labels()
            self._send_json(detail)
        elif path == "/api/overview":
            queue = self._queue()
            self._send_json(audit.overview(
                audit.list_runs(RESULTS_DIR, CHAT_DIR, self.server.suite_of), [*SUITES, "chat"], queue,
                audit.agreement(audit.load_labels(LABELS_FILE)), len(audit.conversations(CHAT_DIR)),
            ))
        elif path == "/api/chats":
            self._send_json({"conversations": audit.conversations(CHAT_DIR)})
        elif path.startswith("/api/chats/"):
            cid = path.removeprefix("/api/chats/")
            detail = audit.conversation_detail(CHAT_DIR, cid, JudgeConfig.load()) if RUN_ID.match(cid) else None
            if detail is None:
                self._send_error_json("会话不存在", 404)
                return
            detail["labels"] = self._labels()
            self._send_json(detail)
        elif path == "/api/queue":
            self._send_json(self._queue())
        elif path == "/api/queues":
            self._send_json({"queues": self._queues()})
        elif path == "/api/trace":
            query = parse_qs(url.query)
            run_id, case_id = ((query.get(k) or [""])[0] for k in ("run", "case"))
            row = audit.trace_row(
                RESULTS_DIR, CHAT_DIR, run_id, case_id, self.server.case_index, JudgeConfig.load(),
            ) if RUN_ID.match(run_id) and case_id else None
            if row is None:
                self._send_error_json("trace 不存在：?run=<run_id>&case=<case_id>", 404)
                return
            row["labels"] = self._labels()
            self._send_json(row)
        elif path == "/api/compare":
            query = parse_qs(url.query)
            details = [self._detail((query.get(k) or [""])[0]) for k in ("a", "b")]
            if None in details:
                self._send_error_json("对比需要两个存在的运行：?a=<run_id>&b=<run_id>", 404)
                return
            self._send_json(audit.compare_runs(*details))
        elif path == "/api/reviews":
            self._send_json(audit.agreement(audit.load_labels(LABELS_FILE)))
        elif path == "/api/defects":
            self._send_json({"defects": list_defects(self.server.loops_dir)})
        else:
            self._serve_static(path)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        name_route = re.fullmatch(r"/api/runs/([0-9A-Za-z_-]{1,64})/name", path)
        queue_route = path == "/api/queues" or re.fullmatch(r"/api/queues/[0-9A-Za-z_-]{1,64}/items", path)
        approve_route = path.startswith("/api/defects/") and path.endswith("/approve")
        if path not in ("/api/run", "/api/reviews") and not name_route and not queue_route and not approve_route:
            self._send_error_json("接口不存在", 404)
            return
        payload = self._read_json_body()
        if payload is None:
            return

        if approve_route:
            raw_id = unquote(path.removeprefix("/api/defects/").removesuffix("/approve"))
            try:
                defect = approve_defect(raw_id, payload, self.server.loops_dir)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
                return
            except FileNotFoundError as exc:
                self._send_error_json(str(exc), 404)
                return
            self._send_json(defect)
            return

        if name_route:
            run_id = name_route.group(1)
            if self._run_dir(run_id) is None:
                self._send_error_json("运行不存在", 404)
                return
            try:
                name = audit.set_run_name(RESULTS_DIR, run_id, payload.get("name"))
            except ValueError as exc:
                self._send_error_json(str(exc))
                return
            self._send_json({"run_id": run_id, "name": name})
            return

        if queue_route:
            try:
                self._post_queues(path, payload)
            except (ValueError, TypeError) as exc:
                self._send_error_json(str(exc))
            return

        if path == "/api/reviews":
            # 单条 {target, ...} 或批量 {"labels": [...]}；批量要么全写要么全不写
            batch = payload.get("labels") if isinstance(payload.get("labels"), list) else [payload]
            try:
                records = audit.add_labels(LABELS_FILE, batch)
            except (ValueError, TypeError, AttributeError) as exc:
                self._send_error_json(str(exc))
                return
            self._send_json({"label": records[0], "labels": records})
            return

        name = str(payload.get("name") or "").strip() or None
        if name is not None and not audit._NAME.match(name):
            self._send_error_json("名字只能用字母、数字和 . _ -，最长 32 位")
            return
        suite = payload.get("suite", "onegzus")
        if suite not in self.server.suites:
            self._send_error_json(f"未知用例集：{suite}")
            return
        selected = payload.get("case_ids") or []
        if not isinstance(selected, list) or not all(isinstance(x, str) for x in selected):
            self._send_error_json("case_ids 必须是字符串数组")
            return
        try:
            result = execute_run(
                self.server.suites[suite], SUITES[suite]["adapter"](), selected,
                llm_judge=bool(payload.get("llm_judge", True)), name=name,
            )
        except ValueError as exc:
            self._send_error_json(str(exc))
            return
        except Exception as exc:  # 本地工具：把真实错误露出来，便于排障
            self._send_error_json(f"执行失败：{exc}", 500)
            return
        self._send_json(result)


def main() -> int:
    global LABELS_FILE, QUEUES_FILE, LOOPS_DIR
    parser = argparse.ArgumentParser(description="AgentLens 审计台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--labels", type=Path, default=LABELS_FILE, help="人工标注文件（试用复核流程时可指向临时文件）")
    parser.add_argument("--queues", type=Path, default=QUEUES_FILE, help="标注队列文件（试用时可指向临时文件）")
    parser.add_argument("--loops", type=Path, default=LOOPS_DIR, help="缺陷闭环目录（试用/测试时可指向临时目录）")
    args = parser.parse_args()
    LABELS_FILE, QUEUES_FILE, LOOPS_DIR = args.labels, args.queues, args.loops

    try:
        suites = {sid: load_cases(spec["dir"]) for sid, spec in SUITES.items()}
    except CaseError as exc:
        print(f"用例校验失败：{exc}", file=sys.stderr)
        return 2

    try:
        server = AgentLensHTTPServer((args.host, args.port), suites)
    except OSError as exc:
        print(f"端口 {args.port} 启动失败：{exc}", file=sys.stderr)
        return 2

    url = f"http://{args.host}:{args.port}"
    print(f"AgentLens 审计台 → {url}")
    print("已载入用例：" + "，".join(f"{sid} {len(c)} 条" for sid, c in suites.items()) + "；Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
