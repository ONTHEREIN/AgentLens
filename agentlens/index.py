"""只读派生 SQLite 索引层（.local/index.db）：不改变纯文件真相源，仅用于加速审计台查询。

真相源仍是：
- `results/<run_id>/traces.jsonl` & `summary.json`
- `results/names.json`
- `reviews/labels.jsonl`

索引文件落在 `<ROOT>/.local/index.db`（已由 `.gitignore` 忽略），可通过环境变量
`AGENTLENS_INDEX_DB` 或构造参数覆盖。索引损坏或 Schema 版本不匹配时自动重建；
重建仍失败时向上抛出 `sqlite3.DatabaseError`（由 `audit.py` 捕获并无缝回退到原文件扫描）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cases import Case
from .schema import DIMENSIONS, LAYER_NAMES

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX_DB = ROOT / ".local" / "index.db"
SCHEMA_VERSION = "1"

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_watermarks (
    rel_path   TEXT PRIMARY KEY,
    mtime_ns   INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    synced_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id            TEXT PRIMARY KEY,
    adapter           TEXT NOT NULL,
    name              TEXT,
    is_official       INTEGER NOT NULL DEFAULT 0,
    is_calibration    INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    total_cases       INTEGER NOT NULL,
    passed            INTEGER NOT NULL,
    failed            INTEGER NOT NULL,
    skipped           INTEGER NOT NULL,
    reliability_score REAL,
    p90_latency_ms    REAL,
    summary_json      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS traces (
    run_id         TEXT NOT NULL,
    line_no        INTEGER NOT NULL,
    case_id        TEXT NOT NULL,
    turn           INTEGER NOT NULL DEFAULT 0,
    trace_key      TEXT NOT NULL,
    adapter        TEXT NOT NULL,
    dimension      TEXT,
    suite          TEXT,
    status         TEXT NOT NULL,
    rule           TEXT NOT NULL,
    layer          TEXT,
    llm_faithful   INTEGER,
    llm_score      INTEGER,
    latency_ms     REAL NOT NULL DEFAULT 0,
    tokens_total   INTEGER NOT NULL DEFAULT 0,
    file_offset    INTEGER NOT NULL,
    file_len       INTEGER NOT NULL,
    PRIMARY KEY (run_id, line_no)
);

CREATE INDEX IF NOT EXISTS idx_traces_key          ON traces(trace_key);
CREATE INDEX IF NOT EXISTS idx_traces_run_layer    ON traces(run_id, dimension, layer);
CREATE INDEX IF NOT EXISTS idx_traces_adapter      ON traces(adapter, rule);
CREATE INDEX IF NOT EXISTS idx_traces_run_case     ON traces(run_id, case_id, turn);
CREATE INDEX IF NOT EXISTS idx_runs_created        ON runs(created_at DESC, run_id DESC);

CREATE TABLE IF NOT EXISTS labels (
    row_num     INTEGER PRIMARY KEY,
    trace_key   TEXT NOT NULL,
    target      TEXT NOT NULL,
    value       TEXT NOT NULL,
    is_blind    INTEGER NOT NULL DEFAULT 0,
    batch_of    TEXT,
    created_at  TEXT NOT NULL,
    raw_json    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_labels_key_target ON labels(trace_key, target, row_num);
"""


@dataclass
class SyncReport:
    runs_added: int = 0
    runs_updated: int = 0
    runs_deleted: int = 0
    runs_skipped: int = 0
    traces_indexed: int = 0
    labels_indexed: int = 0
    rebuilt: bool = False
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def default_db_path() -> Path:
    env = os.environ.get("AGENTLENS_INDEX_DB", "").strip()
    return Path(env) if env else DEFAULT_INDEX_DB


def read_trace_raw(results_dir: Path, run_id: str, offset: int, length: int) -> dict[str, Any]:
    """按字节偏移与长度从原始 `traces.jsonl` 精确回读单条完整 Trace JSON。"""
    path = results_dir / run_id / "traces.jsonl"
    with path.open("rb") as fh:
        fh.seek(offset)
        raw = fh.read(length)
    return json.loads(raw.decode("utf-8"))


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _file_mtime_iso(st: os.stat_result) -> str:
    return datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")


def _prefix_suffix_hash(path: Path, size: int) -> str:
    """对文件前 512B 与 [size-512, size) 计算摘要，用于 O(1) 校验追加写未被覆写。"""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        head_len = min(512, size)
        h.update(fh.read(head_len))
        if size > 512:
            fh.seek(max(0, size - 512))
            h.update(fh.read(min(512, size)))
    return h.hexdigest()[:32]


def _extract_case_dimensions(cases: dict[str, Case] | None) -> dict[str, str]:
    if not cases:
        return {}
    return {cid: c.dimension for cid, c in cases.items()}


def _extract_injected_cases(cases: dict[str, Case] | None) -> set[str]:
    if not cases:
        return set()
    return {cid for cid, c in cases.items() if c.inject is not None}


class IndexStore:
    """只读派生 SQLite 索引管理器（WAL 模式 + 增量同步 + 自愈重建）。"""

    def __init__(
        self,
        results_dir: Path,
        labels_file: Path | None = None,
        *,
        db_path: Path | None = None,
        suite_of: dict[str, str] | None = None,
        cases: dict[str, Case] | None = None,
        case_dimensions: dict[str, str] | None = None,
    ) -> None:
        self.results_dir = Path(results_dir)
        self.labels_file = Path(labels_file) if labels_file is not None else None
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self._suite_of: dict[str, str] = dict(suite_of or {})
        self._case_dimensions: dict[str, str] = (
            dict(case_dimensions) if case_dimensions is not None else _extract_case_dimensions(cases)
        )
        self._injected_cases: set[str] = _extract_injected_cases(cases)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> IndexStore:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None

    def _unlink_db_files(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass

    def _open_conn(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _ensure_conn(self) -> tuple[sqlite3.Connection, bool]:
        """确保连接可用且 Schema 版本匹配；版本不匹配或损坏时自动重建。"""
        rebuilt = False
        if self._conn is not None:
            try:
                # 轻量探活：若外部删除/破坏了文件头可立即感知
                row = self._conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is not None and row["value"] == SCHEMA_VERSION:
                    return self._conn, False
                rebuilt = True
            except sqlite3.DatabaseError:
                rebuilt = True
            if rebuilt:
                self._unlink_db_files()

        try:
            conn = self._open_conn()
            # 检查是否已有 meta 表及 schema_version
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone()
            if table is not None:
                ver_row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                if ver_row is None or ver_row["value"] != SCHEMA_VERSION:
                    conn.close()
                    self._unlink_db_files()
                    conn = self._open_conn()
                    rebuilt = True
            with conn:
                conn.executescript(_DDL)
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
            self._conn = conn
            return conn, rebuilt
        except sqlite3.DatabaseError:
            # 损坏文件自愈：删库重建一次
            self._unlink_db_files()
            conn = self._open_conn()
            with conn:
                conn.executescript(_DDL)
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )
            self._conn = conn
            return conn, True

    def _run_with_healing(self, fn: Any) -> Any:
        """执行数据库操作；遇 `sqlite3.DatabaseError` 时原子删库重建并重试一次。"""
        with self._lock:
            try:
                return fn()
            except sqlite3.DatabaseError as first_err:
                sys.stderr.write(f"[agentlens.index] SQLite 错误，尝试重建索引：{first_err}\n")
                try:
                    self.sync(rebuild=True)
                    return fn()
                except sqlite3.DatabaseError as second_err:
                    sys.stderr.write(f"[agentlens.index] 重建索引失败，将回退到文件扫描：{second_err}\n")
                    raise

    def update_catalog(
        self,
        *,
        suite_of: dict[str, str],
        cases: dict[str, Case] | None = None,
        case_dimensions: dict[str, str] | None = None,
    ) -> None:
        """热加载用例目录映射并重算已建档 traces/runs 的用例集归属与校准标记。"""
        new_suite_of = dict(suite_of)
        new_dims = (
            dict(case_dimensions)
            if case_dimensions is not None
            else _extract_case_dimensions(cases)
        )
        new_injected = _extract_injected_cases(cases)

        with self._lock:
            self._suite_of = new_suite_of
            self._case_dimensions = new_dims
            self._injected_cases = new_injected

            def _relabel() -> None:
                conn, _ = self._ensure_conn()
                trace_updates: list[tuple[str | None, str | None, str]] = []
                for row in conn.execute("SELECT DISTINCT case_id, suite, dimension FROM traces"):
                    cid = row["case_id"]
                    desired_suite = new_suite_of.get(cid)
                    desired_dim = new_dims.get(cid, row["dimension"])
                    if row["suite"] != desired_suite or row["dimension"] != desired_dim:
                        trace_updates.append((desired_suite, desired_dim, cid))

                resolved = self._resolve_suites_for_runs(conn, new_suite_of)
                injected_runs: set[str] = set()
                if new_injected:
                    for row in conn.execute("SELECT DISTINCT run_id, case_id FROM traces"):
                        if row["case_id"] in new_injected:
                            injected_runs.add(row["run_id"])

                run_updates: list[tuple[int, str, str]] = []
                for row in conn.execute("SELECT run_id, is_calibration, summary_json FROM runs"):
                    rid = row["run_id"]
                    summary = json.loads(row["summary_json"])
                    new_suite = resolved.get(rid)
                    new_is_cal = 1 if (
                        new_suite in ("faults", "calibration") or rid in injected_runs
                    ) else 0
                    if summary.get("suite") != new_suite or row["is_calibration"] != new_is_cal:
                        summary["suite"] = new_suite
                        run_updates.append((
                            new_is_cal,
                            json.dumps(summary, ensure_ascii=False),
                            rid,
                        ))

                if trace_updates or run_updates:
                    with conn:
                        if trace_updates:
                            conn.executemany(
                                "UPDATE traces SET suite = ?, dimension = ? WHERE case_id = ?",
                                trace_updates,
                            )
                        if run_updates:
                            conn.executemany(
                                "UPDATE runs SET is_calibration = ?, summary_json = ? WHERE run_id = ?",
                                run_updates,
                            )

            self._run_with_healing(_relabel)

    # ---------------------------------------------------------------- sync

    def rebuild(self) -> SyncReport:
        """强制删除现有索引库并全量重建。"""
        return self.sync(rebuild=True)

    def sync(self, *, rebuild: bool = False) -> SyncReport:
        """基于 `mtime_ns + size_bytes` 增量同步所有文件到 SQLite。"""
        from . import audit

        t0 = time.perf_counter()
        with self._lock:
            rebuilt = False
            if rebuild:
                self._unlink_db_files()
                rebuilt = True

            conn, auto_rebuilt = self._ensure_conn()
            rebuilt = rebuilt or auto_rebuilt

            report = SyncReport(rebuilt=rebuilt)
            now_iso = _iso_now()

            watermarks: dict[str, tuple[int, int]] = {
                row["rel_path"]: (row["mtime_ns"], row["size_bytes"])
                for row in conn.execute("SELECT rel_path, mtime_ns, size_bytes FROM file_watermarks")
            }

            # 1) results/names.json
            names_path = self.results_dir / audit.NAMES_FILE
            names_key = f"results/{audit.NAMES_FILE}"
            names_changed = False
            names_map: dict[str, str] = {}
            if names_path.is_file():
                st = names_path.stat()
                wm = watermarks.get(names_key)
                if wm != (st.st_mtime_ns, st.st_size):
                    names_changed = True
                try:
                    names_map = json.loads(names_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    names_map = {}
            else:
                if names_key in watermarks:
                    names_changed = True

            # 2) 扫描 results/*/traces.jsonl
            existing_run_ids: set[str] = {
                row["run_id"] for row in conn.execute("SELECT run_id FROM runs")
            }
            disk_runs: dict[str, Path] = {}
            if self.results_dir.is_dir():
                for entry in self.results_dir.iterdir():
                    if entry.is_dir() and (entry / "traces.jsonl").is_file():
                        disk_runs[entry.name] = entry

            # 检测已删除的运行（包含曾记录在 watermarks 里的）
            wm_run_ids: set[str] = set()
            for rel in watermarks:
                if rel.startswith("results/") and rel.endswith("/traces.jsonl"):
                    parts = rel.split("/")
                    if len(parts) == 3:
                        wm_run_ids.add(parts[1])
            deleted_runs = (existing_run_ids | wm_run_ids) - set(disk_runs)

            if deleted_runs or names_changed:
                with conn:
                    for rid in deleted_runs:
                        conn.execute("DELETE FROM traces WHERE run_id = ?", (rid,))
                        conn.execute("DELETE FROM runs WHERE run_id = ?", (rid,))
                        conn.execute(
                            "DELETE FROM file_watermarks WHERE rel_path IN (?, ?)",
                            (f"results/{rid}/traces.jsonl", f"results/{rid}/summary.json"),
                        )
                        report.runs_deleted += 1
                    if names_path.is_file():
                        st = names_path.stat()
                        conn.execute(
                            "INSERT OR REPLACE INTO file_watermarks(rel_path, mtime_ns, size_bytes, synced_at) "
                            "VALUES (?, ?, ?, ?)",
                            (names_key, st.st_mtime_ns, st.st_size, now_iso),
                        )
                    elif names_key in watermarks:
                        conn.execute("DELETE FROM file_watermarks WHERE rel_path = ?", (names_key,))

            # 逐个运行比对水位
            for run_id, run_dir in disk_runs.items():
                traces_path = run_dir / "traces.jsonl"
                summary_path = run_dir / "summary.json"
                traces_key = f"results/{run_id}/traces.jsonl"
                summary_key = f"results/{run_id}/summary.json"

                t_st = traces_path.stat()
                t_changed = watermarks.get(traces_key) != (t_st.st_mtime_ns, t_st.st_size)

                s_st = summary_path.stat() if summary_path.is_file() else None
                if s_st is not None:
                    s_changed = watermarks.get(summary_key) != (s_st.st_mtime_ns, s_st.st_size)
                else:
                    s_changed = summary_key in watermarks

                if not t_changed and not s_changed and not names_changed:
                    report.runs_skipped += 1
                    continue

                if not t_changed and run_id in existing_run_ids:
                    # traces.jsonl 未变，仅 summary.json 或 names.json 变更：轻量更新 runs 元信息
                    self._refresh_run_meta(
                        conn, run_id, run_dir, t_st, s_st, names_map, now_iso,
                    )
                    report.runs_updated += 1
                    continue

                # traces.jsonl 新增或变更：流式二进制逐行解析并记录精确字节偏移
                was_existing = run_id in existing_run_ids
                indexed = self._index_run(
                    conn, run_id, run_dir, t_st, s_st, names_map, now_iso,
                )
                report.traces_indexed += indexed
                if was_existing:
                    report.runs_updated += 1
                else:
                    report.runs_added += 1

            # 3) reviews/labels.jsonl
            if self.labels_file is not None:
                report.labels_indexed = self._sync_labels(conn, watermarks, now_iso)

            report.elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
            return report

    def _refresh_run_meta(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        run_dir: Path,
        t_st: os.stat_result,
        s_st: os.stat_result | None,
        names_map: dict[str, str],
        now_iso: str,
    ) -> None:
        summary_path = run_dir / "summary.json"
        summary_key = f"results/{run_id}/summary.json"
        s_doc: dict[str, Any] = {}
        if s_st is not None:
            try:
                s_doc = json.loads(summary_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                s_doc = {}
        generated_at = s_doc.get("generated_at") or _file_mtime_iso(t_st)
        name = names_map.get(run_id) or s_doc.get("name")
        is_official = 1 if name else 0

        row = conn.execute("SELECT summary_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        with conn:
            if row is not None:
                summary = json.loads(row["summary_json"])
                summary["generated_at"] = generated_at
                summary["name"] = name
                conn.execute(
                    "UPDATE runs SET name = ?, is_official = ?, created_at = ?, summary_json = ? WHERE run_id = ?",
                    (name, is_official, generated_at, json.dumps(summary, ensure_ascii=False), run_id),
                )
            if s_st is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO file_watermarks(rel_path, mtime_ns, size_bytes, synced_at) "
                    "VALUES (?, ?, ?, ?)",
                    (summary_key, s_st.st_mtime_ns, s_st.st_size, now_iso),
                )
            else:
                conn.execute("DELETE FROM file_watermarks WHERE rel_path = ?", (summary_key,))

    def _index_run(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        run_dir: Path,
        t_st: os.stat_result,
        s_st: os.stat_result | None,
        names_map: dict[str, str],
        now_iso: str,
    ) -> int:
        from . import audit

        traces_path = run_dir / "traces.jsonl"
        summary_path = run_dir / "summary.json"
        traces_key = f"results/{run_id}/traces.jsonl"
        summary_key = f"results/{run_id}/summary.json"

        s_doc: dict[str, Any] = {}
        if s_st is not None:
            try:
                s_doc = json.loads(summary_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                s_doc = {}

        # summary.json 里的 cases[].dimension 可作为 case_dimensions 未提供时的补充
        summary_dims: dict[str, str] = {}
        for c in s_doc.get("cases") or []:
            if isinstance(c, dict) and c.get("case_id") and c.get("dimension"):
                summary_dims[c["case_id"]] = c["dimension"]

        traces: list[dict[str, Any]] = []
        trace_rows: list[tuple[Any, ...]] = []
        line_no = 0
        with traces_path.open("rb") as fh:
            while True:
                offset = fh.tell()
                raw_line = fh.readline()
                if not raw_line:
                    break
                if not raw_line.strip():
                    continue
                line_no += 1
                file_len = len(raw_line)
                trace = json.loads(raw_line.decode("utf-8"))
                traces.append(trace)

                cid = trace["case_id"]
                turn = int(trace.get("turn") or 0)
                tkey = audit.trace_key(trace)
                adapter = trace.get("adapter") or "unknown"
                dim = self._case_dimensions.get(cid) or summary_dims.get(cid)
                suite = self._suite_of.get(cid)
                status = trace.get("status") or "ok"
                verdict = trace.get("verdict") or {}
                rule = verdict.get("rule") or "skip"
                layer = trace.get("layer")
                llm = audit.llm_check(trace)
                llm_faithful = None if llm is None else (1 if llm.get("passed") else 0)
                llm_score = verdict.get("llm_score")
                latency_ms = float(trace.get("latency_ms") or 0.0)
                tokens = trace.get("tokens") or {}
                tokens_total = int((tokens.get("prompt") or 0) + (tokens.get("completion") or 0))

                trace_rows.append((
                    run_id, line_no, cid, turn, tkey, adapter, dim, suite,
                    status, rule, layer, llm_faithful, llm_score,
                    latency_ms, tokens_total, offset, file_len,
                ))

        with conn:
            conn.execute("DELETE FROM traces WHERE run_id = ?", (run_id,))
            if not traces:
                conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
            else:
                generated_at = s_doc.get("generated_at") or _file_mtime_iso(t_st)
                summary = audit.summarize(run_id, generated_at, traces, source="cases")
                suite_val = audit.run_suite(traces, self._suite_of)
                name_val = names_map.get(run_id) or s_doc.get("name")
                summary["suite"] = suite_val
                summary["name"] = name_val

                is_official = 1 if name_val else 0
                is_calibration = 1 if (
                    suite_val in ("faults", "calibration")
                    or any(t["case_id"] in self._injected_cases for t in traces)
                ) else 0
                perf = audit.perf_stats(traces)

                conn.executemany(
                    "INSERT INTO traces("
                    "run_id, line_no, case_id, turn, trace_key, adapter, dimension, suite, "
                    "status, rule, layer, llm_faithful, llm_score, latency_ms, tokens_total, "
                    "file_offset, file_len"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    trace_rows,
                )
                conn.execute(
                    "INSERT OR REPLACE INTO runs("
                    "run_id, adapter, name, is_official, is_calibration, created_at, "
                    "total_cases, passed, failed, skipped, reliability_score, p90_latency_ms, summary_json"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        summary["adapter"],
                        name_val,
                        is_official,
                        is_calibration,
                        generated_at,
                        summary["total"],
                        summary["pass"],
                        summary["fail"],
                        summary["skip"],
                        summary["score"],
                        perf["p90_ms"],
                        json.dumps(summary, ensure_ascii=False),
                    ),
                )

            conn.execute(
                "INSERT OR REPLACE INTO file_watermarks(rel_path, mtime_ns, size_bytes, synced_at) "
                "VALUES (?, ?, ?, ?)",
                (traces_key, t_st.st_mtime_ns, t_st.st_size, now_iso),
            )
            if s_st is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO file_watermarks(rel_path, mtime_ns, size_bytes, synced_at) "
                    "VALUES (?, ?, ?, ?)",
                    (summary_key, s_st.st_mtime_ns, s_st.st_size, now_iso),
                )
            else:
                conn.execute("DELETE FROM file_watermarks WHERE rel_path = ?", (summary_key,))

        return len(trace_rows)

    def _sync_labels(
        self,
        conn: sqlite3.Connection,
        watermarks: dict[str, tuple[int, int]],
        now_iso: str,
    ) -> int:
        assert self.labels_file is not None
        wm_key = "reviews/labels.jsonl"
        if not self.labels_file.is_file():
            if wm_key in watermarks:
                with conn:
                    conn.execute("DELETE FROM labels")
                    conn.execute("DELETE FROM file_watermarks WHERE rel_path = ?", (wm_key,))
                    conn.execute("DELETE FROM meta WHERE key = 'labels_prefix_hash'")
            return 0

        st = self.labels_file.stat()
        old_wm = watermarks.get(wm_key)
        if old_wm == (st.st_mtime_ns, st.st_size):
            return 0

        # 检查是否满足纯尾部追加条件
        append_only = False
        old_size = old_wm[1] if old_wm is not None else 0
        if old_wm is not None and st.st_size > old_size > 0:
            meta_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'labels_prefix_hash'"
            ).fetchone()
            if meta_row is not None and meta_row["value"] == _prefix_suffix_hash(self.labels_file, old_size):
                append_only = True

        rows: list[tuple[Any, ...]] = []
        if append_only:
            max_row = conn.execute("SELECT COALESCE(MAX(row_num), 0) AS m FROM labels").fetchone()["m"]
            row_num = int(max_row)
            with self.labels_file.open("rb") as fh:
                fh.seek(old_size)
                for raw_line in fh:
                    text = raw_line.decode("utf-8").strip()
                    if not text:
                        continue
                    row_num += 1
                    lb = json.loads(text)
                    rows.append((
                        row_num,
                        lb["trace_key"],
                        lb["target"],
                        lb["human"],
                        1 if lb.get("blind") else 0,
                        lb.get("batch_of"),
                        lb.get("at") or "",
                        text,
                    ))
            new_hash = _prefix_suffix_hash(self.labels_file, st.st_size)
            with conn:
                if rows:
                    conn.executemany(
                        "INSERT INTO labels(row_num, trace_key, target, value, is_blind, batch_of, created_at, raw_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                conn.execute(
                    "INSERT OR REPLACE INTO file_watermarks(rel_path, mtime_ns, size_bytes, synced_at) "
                    "VALUES (?, ?, ?, ?)",
                    (wm_key, st.st_mtime_ns, st.st_size, now_iso),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('labels_prefix_hash', ?)",
                    (new_hash,),
                )
            return len(rows)

        # 全量重读 labels.jsonl
        row_num = 0
        with self.labels_file.open("rb") as fh:
            for raw_line in fh:
                text = raw_line.decode("utf-8").strip()
                if not text:
                    continue
                row_num += 1
                lb = json.loads(text)
                rows.append((
                    row_num,
                    lb["trace_key"],
                    lb["target"],
                    lb["human"],
                    1 if lb.get("blind") else 0,
                    lb.get("batch_of"),
                    lb.get("at") or "",
                    text,
                ))
        new_hash = _prefix_suffix_hash(self.labels_file, st.st_size) if st.st_size > 0 else ""
        with conn:
            conn.execute("DELETE FROM labels")
            if rows:
                conn.executemany(
                    "INSERT INTO labels(row_num, trace_key, target, value, is_blind, batch_of, created_at, raw_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
            conn.execute(
                "INSERT OR REPLACE INTO file_watermarks(rel_path, mtime_ns, size_bytes, synced_at) "
                "VALUES (?, ?, ?, ?)",
                (wm_key, st.st_mtime_ns, st.st_size, now_iso),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('labels_prefix_hash', ?)",
                (new_hash,),
            )
        return len(rows)

    # ---------------------------------------------------------------- queries

    def _resolve_suites_for_runs(
        self, conn: sqlite3.Connection, suite_of: dict[str, str],
    ) -> dict[str, str | None]:
        if not suite_of:
            return {}
        votes_by_run: dict[str, Counter[str]] = {}
        for row in conn.execute("SELECT run_id, case_id, COUNT(*) AS cnt FROM traces GROUP BY run_id, case_id"):
            s = suite_of.get(row["case_id"])
            if s is not None:
                votes_by_run.setdefault(row["run_id"], Counter())[s] += row["cnt"]
        return {
            rid: votes.most_common(1)[0][0]
            for rid, votes in votes_by_run.items()
            if votes
        }

    def list_runs(
        self,
        *,
        suite_of: dict[str, str] | None = None,
        sync: bool = True,
    ) -> list[dict[str, Any]]:
        """返回按 `generated_at` 倒序排列的运行摘要列表（等价于 `audit.list_runs` 的用例部分）。"""
        def _query() -> list[dict[str, Any]]:
            if sync:
                self.sync()
            conn, _ = self._ensure_conn()
            rows = conn.execute(
                "SELECT run_id, summary_json FROM runs ORDER BY created_at DESC, run_id DESC"
            ).fetchall()
            out = [json.loads(r["summary_json"]) for r in rows]
            if suite_of is not None and suite_of != self._suite_of:
                resolved = self._resolve_suites_for_runs(conn, suite_of)
                for item in out:
                    item["suite"] = resolved.get(item["run_id"])
            return out

        return self._run_with_healing(_query)

    def run_summary(
        self,
        run_id: str,
        *,
        suite_of: dict[str, str] | None = None,
        sync: bool = True,
    ) -> dict[str, Any] | None:
        """返回单次运行的摘要（等价于 `audit.run_summary`）。"""
        def _query() -> dict[str, Any] | None:
            if sync:
                self.sync()
            conn, _ = self._ensure_conn()
            row = conn.execute(
                "SELECT summary_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                return None
            summary = json.loads(row["summary_json"])
            if suite_of is not None and suite_of != self._suite_of:
                votes: Counter[str] = Counter()
                for r in conn.execute("SELECT case_id, COUNT(*) AS cnt FROM traces WHERE run_id = ? GROUP BY case_id", (run_id,)):
                    s = suite_of.get(r["case_id"])
                    if s is not None:
                        votes[s] += r["cnt"]
                summary["suite"] = votes.most_common(1)[0][0] if votes else None
            return summary

        return self._run_with_healing(_query)

    def filter_traces(
        self,
        *,
        run_id: str | None = None,
        adapter: str | None = None,
        dimension: str | None = None,
        suite: str | None = None,
        rule: str | None = None,
        layer: str | None = None,
        status: str | None = None,
        case_id: str | None = None,
        trace_key: str | None = None,
        llm_faithful: bool | None = None,
        limit: int | None = None,
        offset: int = 0,
        sync: bool = True,
    ) -> list[dict[str, Any]]:
        """按条件筛选 Trace 索引行（不读原文件 JSONL）。"""
        def _query() -> list[dict[str, Any]]:
            if sync:
                self.sync()
            conn, _ = self._ensure_conn()
            clauses: list[str] = []
            params: list[Any] = []
            if run_id is not None:
                clauses.append("run_id = ?")
                params.append(run_id)
            if adapter is not None:
                clauses.append("adapter = ?")
                params.append(adapter)
            if dimension is not None:
                clauses.append("dimension = ?")
                params.append(dimension)
            if suite is not None:
                clauses.append("suite = ?")
                params.append(suite)
            if rule is not None:
                clauses.append("rule = ?")
                params.append(rule)
            if layer is not None:
                clauses.append("layer = ?")
                params.append(layer)
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
            if case_id is not None:
                clauses.append("case_id = ?")
                params.append(case_id)
            if trace_key is not None:
                clauses.append("trace_key = ?")
                params.append(trace_key)
            if llm_faithful is not None:
                clauses.append("llm_faithful = ?")
                params.append(1 if llm_faithful else 0)

            sql = (
                "SELECT run_id, line_no, case_id, turn, trace_key, adapter, dimension, suite, "
                "status, rule, layer, llm_faithful, llm_score, latency_ms, tokens_total, "
                "file_offset, file_len FROM traces"
            )
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY run_id DESC, line_no ASC"
            if limit is not None:
                sql += " LIMIT ? OFFSET ?"
                params.extend([int(limit), int(offset)])

            rows = conn.execute(sql, params).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["llm_faithful"] = None if d["llm_faithful"] is None else bool(d["llm_faithful"])
                out.append(d)
            return out

        return self._run_with_healing(_query)

    def heatmap(
        self,
        run_id: str | None = None,
        *,
        case_dimensions: dict[str, str] | None = None,
        sync: bool = True,
    ) -> dict[str, Any]:
        """维度 × 归因层失败热力图（与 `audit.heatmap` 输出结构与数值完全一致）。"""
        def _query() -> dict[str, Any]:
            if sync:
                self.sync()
            conn, _ = self._ensure_conn()
            dims = [*DIMENSIONS, "chat", "other"]
            cells = {d: {layer: 0 for layer in LAYER_NAMES} for d in dims}

            if case_dimensions is not None:
                sql = (
                    "SELECT case_id, layer, COUNT(*) AS cnt FROM traces "
                    "WHERE rule = 'fail' AND layer IS NOT NULL"
                )
                params: list[Any] = []
                if run_id is not None:
                    sql += " AND run_id = ?"
                    params.append(run_id)
                sql += " GROUP BY case_id, layer"
                for r in conn.execute(sql, params):
                    layer = r["layer"]
                    if layer not in LAYER_NAMES:
                        continue
                    raw_dim = case_dimensions.get(r["case_id"], "other")
                    dim = raw_dim if raw_dim in (*DIMENSIONS, "chat") else "other"
                    cells[dim][layer] += int(r["cnt"])
            else:
                sql = (
                    "SELECT dimension, layer, COUNT(*) AS cnt FROM traces "
                    "WHERE rule = 'fail' AND layer IS NOT NULL"
                )
                params = []
                if run_id is not None:
                    sql += " AND run_id = ?"
                    params.append(run_id)
                sql += " GROUP BY dimension, layer"
                for r in conn.execute(sql, params):
                    layer = r["layer"]
                    if layer not in LAYER_NAMES:
                        continue
                    raw_dim = r["dimension"]
                    dim = raw_dim if raw_dim in (*DIMENSIONS, "chat") else "other"
                    cells[dim][layer] += int(r["cnt"])

            used = [d for d in dims if d not in ("chat", "other") or any(cells[d].values())]
            return {"dimensions": used, "layers": list(LAYER_NAMES), "cells": {d: cells[d] for d in used}}

        return self._run_with_healing(_query)

    def get_trace_raw(
        self,
        run_id: str,
        case_id: str,
        *,
        turn: int | None = None,
        sync: bool = True,
    ) -> dict[str, Any] | None:
        """通过 `file_offset + file_len` 精确 seek 回读单条完整原始 Trace JSON。"""
        def _lookup() -> tuple[int, int] | None:
            if sync:
                self.sync()
            conn, _ = self._ensure_conn()
            if turn is None:
                row = conn.execute(
                    "SELECT file_offset, file_len FROM traces "
                    "WHERE run_id = ? AND case_id = ? ORDER BY line_no ASC LIMIT 1",
                    (run_id, case_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT file_offset, file_len FROM traces "
                    "WHERE run_id = ? AND case_id = ? AND turn = ? ORDER BY line_no ASC LIMIT 1",
                    (run_id, case_id, turn),
                ).fetchone()
            return (int(row["file_offset"]), int(row["file_len"])) if row is not None else None

        loc = self._run_with_healing(_lookup)
        if loc is None:
            return None
        try:
            raw = read_trace_raw(self.results_dir, run_id, loc[0], loc[1])
            if raw.get("case_id") == case_id and (turn is None or int(raw.get("turn") or 0) == turn):
                return raw
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            pass

        # 若文件在 sync 与 seek 之间发生变更，同步后重试一次
        self.sync()
        loc = self._run_with_healing(_lookup)
        if loc is None:
            return None
        return read_trace_raw(self.results_dir, run_id, loc[0], loc[1])

    def load_labels(self, *, sync: bool = True) -> list[dict[str, Any]]:
        """从索引读取全部标注记录（按原文件行序）。"""
        def _query() -> list[dict[str, Any]]:
            if sync:
                self.sync()
            conn, _ = self._ensure_conn()
            rows = conn.execute("SELECT raw_json FROM labels ORDER BY row_num ASC").fetchall()
            return [json.loads(r["raw_json"]) for r in rows]

        return self._run_with_healing(_query)

    def agreement(self, *, sync: bool = True) -> dict[str, Any]:
        """基于 SQLite 索引计算人机一致率、盲评 κ 与混淆矩阵（与 `audit.agreement` 完全一致）。"""
        from . import audit

        def _query() -> dict[str, Any]:
            if sync:
                self.sync()
            conn, _ = self._ensure_conn()
            # 同一 (trace_key, target) 取 row_num 最大的一条（最后一次标注），
            # 并按首次出现顺序 MIN(row_num) 排列，与 Python dict 插入序完全一致
            latest_rows = conn.execute(
                "SELECT l.raw_json FROM labels l "
                "INNER JOIN ("
                "  SELECT trace_key, target, MAX(row_num) AS max_rn, MIN(row_num) AS first_rn "
                "  FROM labels GROUP BY trace_key, target"
                ") g ON l.row_num = g.max_rn "
                "ORDER BY g.first_rn ASC"
            ).fetchall()
            latest_list = [json.loads(r["raw_json"]) for r in latest_rows]

            # 同一 (trace_key, target) 的盲评且非 batch_of 取 row_num 最小的一条（第一次盲评）
            blind_rows = conn.execute(
                "SELECT l.raw_json FROM labels l "
                "INNER JOIN ("
                "  SELECT trace_key, target, MIN(row_num) AS min_rn "
                "  FROM labels WHERE is_blind = 1 AND (batch_of IS NULL OR batch_of = '') "
                "  GROUP BY trace_key, target"
                ") g ON l.row_num = g.min_rn "
                "ORDER BY l.row_num ASC"
            ).fetchall()
            first_blind_list = [json.loads(r["raw_json"]) for r in blind_rows]

            stats: dict[str, Any] = {}
            for target, name in audit.REVIEW_TARGETS.items():
                seen = [lb for lb in latest_list if lb["target"] == target and not lb.get("batch_of")]
                blind = [lb for lb in first_blind_list if lb["target"] == target]
                agree = sum(1 for lb in seen if lb["machine"] == lb["human"])
                blind_pairs = [(lb["machine"], lb["human"]) for lb in blind]
                matrix: dict[str, dict[str, int]] = {}
                for lb in seen:
                    row = matrix.setdefault(lb["human"], {})
                    row[lb["machine"]] = row.get(lb["machine"], 0) + 1
                stats[target] = {
                    "name": name,
                    "n": len(seen),
                    "agree": agree,
                    "rate": round(agree / len(seen) * 100, 1) if seen else None,
                    "blind_n": len(blind_pairs),
                    "kappa": audit.cohen_kappa(blind_pairs),
                    "matrix": matrix,
                    "disagree": [
                        {k: lb.get(k) for k in ("trace_key", "case_id", "run_id", "machine", "human", "note", "at")}
                        for lb in sorted(seen, key=lambda lb: lb["at"], reverse=True)
                        if lb["machine"] != lb["human"]
                    ],
                }
            dispositions = Counter(lb["human"] for lb in latest_list if lb["target"] == "disposition")
            return {
                "targets": stats,
                "dispositions": {k: dispositions.get(k, 0) for k in audit.DISPOSITIONS},
                "batched": sum(1 for lb in latest_list if lb.get("batch_of")),
                "labels": sorted(latest_list, key=lambda lb: lb["at"], reverse=True),
            }

        return self._run_with_healing(_query)


# ---------------------------------------------------------------- parity check


def check_parity(
    results_dir: Path,
    labels_file: Path | None = None,
    *,
    index: IndexStore | None = None,
    cases: dict[str, Case] | None = None,
    suite_of: dict[str, str] | None = None,
    suites: list[str] | None = None,
) -> dict[str, Any]:
    """同时执行 SQLite 索引查询与原文件现算，逐字段比对一致性。

    供 `python -m agentlens reindex --check` 与单测直接调用。
    返回 `{"ok": bool, "checked_runs": int, "checked_labels": int, "mismatches": list[str]}`。
    """
    from . import audit

    owns_index = index is None
    store = index or IndexStore(
        results_dir,
        labels_file,
        suite_of=suite_of,
        cases=cases,
    )
    mismatches: list[str] = []
    try:
        store.sync()
        case_dims = _extract_case_dimensions(cases)

        # 1) list_runs 逐条逐字段比对
        raw_runs = audit.list_runs(results_dir, suite_of=suite_of, index=None)
        idx_runs = audit.list_runs(results_dir, suite_of=suite_of, index=store)
        if len(raw_runs) != len(idx_runs):
            mismatches.append(f"list_runs count mismatch: raw={len(raw_runs)} idx={len(idx_runs)}")
        raw_by_id = {r["run_id"]: r for r in raw_runs}
        idx_by_id = {r["run_id"]: r for r in idx_runs}
        if set(raw_by_id) != set(idx_by_id):
            mismatches.append(
                f"list_runs run_id set mismatch: only_raw={sorted(set(raw_by_id) - set(idx_by_id))} "
                f"only_idx={sorted(set(idx_by_id) - set(raw_by_id))}"
            )
        for rid in sorted(set(raw_by_id) & set(idx_by_id)):
            if raw_by_id[rid] != idx_by_id[rid]:
                mismatches.append(f"run_summary[{rid}] mismatch: raw={raw_by_id[rid]} idx={idx_by_id[rid]}")
        if [r["run_id"] for r in raw_runs] != [r["run_id"] for r in idx_runs]:
            mismatches.append("list_runs ordering mismatch")

        # 2) heatmap 逐运行比对
        for rid in sorted(set(raw_by_id) & set(idx_by_id)):
            raw_hm = audit.run_heatmap(results_dir, rid, cases=cases, index=None)
            idx_hm = store.heatmap(rid, case_dimensions=case_dims if cases is not None else None, sync=False)
            if raw_hm != idx_hm:
                mismatches.append(f"heatmap[{rid}] mismatch: raw={raw_hm} idx={idx_hm}")

        # 3) overview 比对（若提供了 suites 或可从运行中推导出 suites）
        check_suites = suites if suites is not None else sorted({r["suite"] for r in raw_runs if r.get("suite")})
        empty_queue = {"pending": 0, "reviewed": 0, "by_reason": {}, "reasons": audit.QUEUE_REASONS, "items": []}
        raw_agg = audit.agreement(audit.load_labels(labels_file)) if labels_file is not None else audit.agreement([])
        idx_agg = store.agreement(sync=False) if labels_file is not None else audit.agreement([])

        if raw_agg != idx_agg:
            mismatches.append(f"agreement mismatch: raw_targets={raw_agg['targets']} idx_targets={idx_agg['targets']}")

        raw_ov = audit.overview(raw_runs, check_suites, empty_queue, raw_agg, 0)
        idx_ov = audit.overview(idx_runs, check_suites, empty_queue, idx_agg, 0)
        if raw_ov != idx_ov:
            mismatches.append("overview mismatch between raw and indexed")

        checked_labels = len(raw_agg["labels"])
        return {
            "ok": not mismatches,
            "checked_runs": len(raw_runs),
            "checked_labels": checked_labels,
            "mismatches": mismatches,
        }
    finally:
        if owns_index:
            store.close()
