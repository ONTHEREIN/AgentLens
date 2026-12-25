"""IndexStore 单元测试：WAL/DDL、增量同步、删除感知、精确 seek 回读、损坏自愈与异常回退。"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agentlens import audit
from agentlens.index import IndexStore, SCHEMA_VERSION, read_trace_raw
from web_demo import server as web_server


def _make_trace(
    case_id: str,
    *,
    run_id: str = "run-001",
    turn: int = 0,
    adapter: str = "onegzus",
    rule: str = "pass",
    layer: str | None = None,
    answer: str = "测试回答：数据结构 92 分",
    latency_ms: float = 120.5,
    llm_passed: bool | None = True,
    llm_score: int | None = 5,
) -> dict:
    checks = [{"check": "status", "passed": True, "reason": "ok", "evidence": []}]
    if llm_passed is not None:
        checks.append({
            "check": "llm_faithfulness",
            "passed": llm_passed,
            "reason": "忠实" if llm_passed else "不忠实",
            "evidence": [],
        })
    return {
        "schema_version": "0.3",
        "run_id": run_id,
        "case_id": case_id,
        "adapter": adapter,
        "turn": turn,
        "model": "deepseek-flash",
        "status": "ok" if rule != "skip" else "error",
        "answer": answer,
        "spans": [
            {"span": "tool_call", "span_id": "s1", "name": "get_grades", "args": {"year": "2025"}},
            {"span": "observation", "span_id": "s2", "parent": "s1", "ok": True, "raw": {"score": 92}},
        ],
        "verdict": {
            "rule": rule,
            "checks": checks,
            "llm_score": llm_score,
            "judge_degraded": False,
        },
        "layer": layer,
        "layer_reason": "测试归因" if layer else None,
        "latency_ms": latency_ms,
        "tokens": {"prompt": 100, "completion": 50},
        "meta": {},
    }


def _write_run(
    results_dir: Path,
    run_id: str,
    traces: list[dict],
    *,
    generated_at: str = "2026-12-18T10:00:00",
    name: str | None = None,
) -> Path:
    run_dir = results_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(t, ensure_ascii=False) + "\n" for t in traces]
    (run_dir / "traces.jsonl").write_text("".join(lines), encoding="utf-8")
    summary: dict = {"run_id": run_id, "generated_at": generated_at}
    if name is not None:
        summary["name"] = name
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    return run_dir


class IndexStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.results_dir = self.root / "results"
        self.results_dir.mkdir()
        self.labels_file = self.root / "reviews" / "labels.jsonl"
        self.db_path = self.root / ".local" / "index.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_mode_and_schema_v1(self) -> None:
        _write_run(self.results_dir, "20261218-0001-aaaa", [_make_trace("c1", run_id="20261218-0001-aaaa")])
        with IndexStore(self.results_dir, self.labels_file, db_path=self.db_path) as store:
            rep = store.sync()
            self.assertEqual(rep.runs_added, 1)
            self.assertEqual(rep.traces_indexed, 1)

            conn = sqlite3.connect(str(self.db_path))
            try:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
                tables = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                self.assertTrue({"meta", "file_watermarks", "runs", "traces", "labels"}.issubset(tables))
                ver = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
                self.assertEqual(ver, SCHEMA_VERSION)
            finally:
                conn.close()

    def test_incremental_sync_and_delete_detection(self) -> None:
        r1 = "20261218-0001-aaaa"
        r2 = "20261218-0002-bbbb"
        _write_run(self.results_dir, r1, [_make_trace("c1", run_id=r1)], generated_at="2026-12-18T10:00:00")
        _write_run(self.results_dir, r2, [_make_trace("c2", run_id=r2, rule="fail", layer="L4")], generated_at="2026-12-18T11:00:00")

        with IndexStore(
            self.results_dir,
            self.labels_file,
            db_path=self.db_path,
            case_dimensions={"c1": "functional_accuracy", "c2": "tool_use"},
            suite_of={"c1": "onegzus", "c2": "onegzus"},
        ) as store:
            rep1 = store.sync()
            self.assertEqual(rep1.runs_added, 2)
            self.assertEqual(rep1.runs_skipped, 0)

            # 第二次无变更同步应全部 O(1) 跳过
            rep2 = store.sync()
            self.assertEqual(rep2.runs_added, 0)
            self.assertEqual(rep2.runs_updated, 0)
            self.assertEqual(rep2.runs_deleted, 0)
            self.assertEqual(rep2.runs_skipped, 2)
            self.assertEqual(rep2.traces_indexed, 0)

            # 给运行命名（仅改 names.json）：不重扫 traces.jsonl，仅轻量更新 runs
            audit.set_run_name(self.results_dir, r1, "v1-baseline")
            rep3 = store.sync()
            self.assertEqual(rep3.traces_indexed, 0)
            self.assertEqual(rep3.runs_updated, 2)
            s1 = store.run_summary(r1, sync=False)
            assert s1 is not None
            self.assertEqual(s1["name"], "v1-baseline")

            # 删除 r2 目录：应从 runs/traces/watermarks 移除
            shutil.rmtree(self.results_dir / r2)
            rep4 = store.sync()
            self.assertEqual(rep4.runs_deleted, 1)
            self.assertIsNone(store.run_summary(r2, sync=False))
            self.assertEqual(len(store.filter_traces(run_id=r2, sync=False)), 0)
            self.assertEqual(len(store.list_runs(sync=False)), 1)

    def test_exact_byte_offset_seek_readback_and_repeat_traces(self) -> None:
        run_id = "20261218-0003-cccc"
        t1 = _make_trace("c_cn_1", run_id=run_id, answer="第一条中文回答：成绩 95.5 分 🎉")
        t2 = _make_trace("c_cn_2", run_id=run_id, rule="fail", layer="L3", answer="第二条：参数错误")
        # 模拟 --repeat 2 产生同 (case_id, turn) 的重复行
        t2_rep = _make_trace("c_cn_2", run_id=run_id, rule="pass", answer="第二条重跑：通过")
        _write_run(self.results_dir, run_id, [t1, t2, t2_rep])

        with IndexStore(self.results_dir, self.labels_file, db_path=self.db_path) as store:
            rows = store.filter_traces(run_id=run_id)
            self.assertEqual(len(rows), 3)
            for row, expected in zip(rows, (t1, t2, t2_rep)):
                raw = read_trace_raw(self.results_dir, run_id, row["file_offset"], row["file_len"])
                self.assertEqual(raw, expected)

            # get_trace_raw 与 audit.trace_row(..., index=store) 精确回读
            fetched = store.get_trace_raw(run_id, "c_cn_2")
            self.assertEqual(fetched, t2)
            row_idx = audit.trace_row(self.results_dir, None, run_id, "c_cn_1", {}, None, index=store)
            row_raw = audit.trace_row(self.results_dir, None, run_id, "c_cn_1", {}, None, index=None)
            self.assertEqual(row_idx, row_raw)

    def test_labels_append_and_rewrite_sync(self) -> None:
        self.labels_file.parent.mkdir(parents=True, exist_ok=True)
        lb1 = {
            "trace_key": "aaaa1111bbbb2222",
            "case_id": "c1",
            "run_id": "r1",
            "target": "verdict",
            "machine": "fail",
            "human": "fail",
            "blind": True,
        }
        lb2 = {
            "trace_key": "cccc3333dddd4444",
            "case_id": "c2",
            "run_id": "r1",
            "target": "verdict",
            "machine": "pass",
            "human": "fail",
            "blind": True,
        }
        audit.add_label(self.labels_file, lb1)

        with IndexStore(self.results_dir, self.labels_file, db_path=self.db_path) as store:
            rep1 = store.sync()
            self.assertEqual(rep1.labels_indexed, 1)
            self.assertEqual(store.agreement(sync=False), audit.agreement(audit.load_labels(self.labels_file)))

            # 追加写入第二条：应走尾部增量追加，只解析新增 1 行
            audit.add_label(self.labels_file, lb2)
            rep2 = store.sync()
            self.assertEqual(rep2.labels_indexed, 1)
            self.assertEqual(store.agreement(sync=False), audit.agreement(audit.load_labels(self.labels_file)))

            # 覆写为截断文件：应自动检测并全量重读
            first_line = self.labels_file.read_text(encoding="utf-8").splitlines()[0] + "\n"
            self.labels_file.write_text(first_line, encoding="utf-8")
            # 确保 mtime_ns 变化
            st = self.labels_file.stat()
            os.utime(self.labels_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            rep3 = store.sync()
            self.assertEqual(rep3.labels_indexed, 1)
            self.assertEqual(len(store.load_labels(sync=False)), 1)

    def test_corrupt_db_self_heals_automatically(self) -> None:
        r1 = "20261218-0004-dddd"
        _write_run(self.results_dir, r1, [_make_trace("c1", run_id=r1, rule="fail", layer="L2")])

        # 1) 启动前文件头已被损坏
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path.write_bytes(b"NOT A VALID SQLITE FILE HEADER!!!" * 20)

        with IndexStore(self.results_dir, self.labels_file, db_path=self.db_path) as store:
            runs = audit.list_runs(self.results_dir, index=store)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["run_id"], r1)

        # 2) Schema 版本不匹配时自动重建
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
            conn.commit()
        finally:
            conn.close()

        with IndexStore(self.results_dir, self.labels_file, db_path=self.db_path) as store:
            rep = store.sync()
            self.assertTrue(rep.rebuilt)
            self.assertEqual(len(store.list_runs(sync=False)), 1)

    def test_unrecoverable_db_error_falls_back_to_file_scan(self) -> None:
        r1 = "20261218-0005-eeee"
        _write_run(self.results_dir, r1, [_make_trace("c1", run_id=r1, rule="fail", layer="L4")])
        audit.add_label(self.labels_file, {
            "trace_key": "aaaa1111bbbb2222",
            "case_id": "c1",
            "run_id": r1,
            "target": "verdict",
            "machine": "fail",
            "human": "fail",
            "blind": True,
        })

        with IndexStore(self.results_dir, self.labels_file, db_path=self.db_path) as store:
            err = sqlite3.DatabaseError("simulated disk I/O error")
            with mock.patch.object(store, "list_runs", side_effect=err), \
                 mock.patch.object(store, "run_summary", side_effect=err), \
                 mock.patch.object(store, "filter_traces", side_effect=err), \
                 mock.patch.object(store, "heatmap", side_effect=err), \
                 mock.patch.object(store, "agreement", side_effect=err), \
                 mock.patch.object(store, "get_trace_raw", side_effect=err):
                self.assertEqual(
                    audit.list_runs(self.results_dir, index=store),
                    audit.list_runs(self.results_dir, index=None),
                )
                self.assertEqual(
                    audit.run_summary(self.results_dir / r1, index=store),
                    audit.run_summary(self.results_dir / r1, index=None),
                )
                self.assertEqual(
                    audit.filter_traces(self.results_dir, run_id=r1, index=store),
                    audit.filter_traces(self.results_dir, run_id=r1, index=None),
                )
                self.assertEqual(
                    audit.run_heatmap(self.results_dir, r1, index=store),
                    audit.run_heatmap(self.results_dir, r1, index=None),
                )
                self.assertEqual(
                    audit.review_stats(self.labels_file, index=store),
                    audit.review_stats(self.labels_file, index=None),
                )
                self.assertEqual(
                    audit.trace_row(self.results_dir, None, r1, "c1", {}, None, index=store),
                    audit.trace_row(self.results_dir, None, r1, "c1", {}, None, index=None),
                )


class WebServerIndexIntegrationTest(unittest.TestCase):
    def test_web_api_uses_index_syncs_mutations_and_heals_corruption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results_dir = root / "results"
            results_dir.mkdir()
            labels_file = root / "reviews" / "labels.jsonl"
            labels_file.parent.mkdir(parents=True)
            auth_db = root / "auth.db"
            index_db = root / "index.db"
            chat_dir = root / "no_chat"

            r1 = "20261218-0010-web1"
            t1 = _make_trace("c_web_1", run_id=r1, rule="fail", layer="L4")
            _write_run(results_dir, r1, [t1], generated_at="2026-12-18T12:00:00")

            with mock.patch.object(web_server, "RESULTS_DIR", results_dir), \
                 mock.patch.object(web_server, "LABELS_FILE", labels_file), \
                 mock.patch.object(web_server, "CHAT_DIR", chat_dir):
                srv = web_server.AgentLensHTTPServer(
                    ("127.0.0.1", 0),
                    suites={},
                    auth_db=auth_db,
                    index_db=index_db,
                    # 与其他用例一致：数据根与裁判配置都落在临时目录，不读真实的 recordings/live_chats/
                    registry_root=root,
                    judge_env=root / ".env.judge",
                )
                admin = srv.auth.create_admin("admin", "管理员", "Passw0rd123!")
                token = srv.auth.create_session(admin["id"])
                cookie = f"{web_server.SESSION_COOKIE}={token}"
                port = srv.server_address[1]
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    def req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        headers = {"Cookie": cookie}
                        raw = None
                        if body is not None:
                            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                            headers["Content-Type"] = "application/json"
                        conn.request(method, path, body=raw, headers=headers)
                        resp = conn.getresponse()
                        data = json.loads(resp.read().decode("utf-8"))
                        conn.close()
                        return resp.status, data

                    # 1) 初始查询走索引并返回 200
                    st, runs_data = req("GET", "/api/runs")
                    self.assertEqual(st, 200)
                    self.assertEqual(len(runs_data["runs"]), 1)
                    self.assertIsNone(runs_data["runs"][0]["name"])
                    self.assertTrue(index_db.is_file())

                    st, trace_data = req("GET", f"/api/trace?run={r1}&case=c_web_1")
                    self.assertEqual(st, 200)
                    self.assertEqual(trace_data["trace"]["case_id"], "c_web_1")

                    # 2) 页面命名写盘后，下次查询立即感知无脏缓存
                    st, _ = req("POST", f"/api/runs/{r1}/name", {"name": "v1-web"})
                    self.assertEqual(st, 200)
                    st, runs_data2 = req("GET", "/api/runs")
                    self.assertEqual(st, 200)
                    self.assertEqual(runs_data2["runs"][0]["name"], "v1-web")

                    # 3) 页面提交标注后，/api/reviews 立即增量同步
                    st, _ = req("POST", "/api/reviews", {
                        "trace_key": audit.trace_key(t1),
                        "case_id": "c_web_1",
                        "run_id": r1,
                        "target": "verdict",
                        "machine": "fail",
                        "human": "fail",
                        "blind": True,
                    })
                    self.assertEqual(st, 200)
                    st, rev_data = req("GET", "/api/reviews")
                    self.assertEqual(st, 200)
                    self.assertEqual(rev_data["targets"]["verdict"]["n"], 1)

                    # 4) 损坏 index.db 文件头后，HTTP 接口自动自愈仍返回 200
                    srv.index_store.close()
                    index_db.write_bytes(b"CORRUPT_HEADER_DATA" * 64)
                    st, runs_healed = req("GET", "/api/runs")
                    self.assertEqual(st, 200)
                    self.assertEqual(runs_healed["runs"][0]["name"], "v1-web")
                finally:
                    srv.shutdown()
                    srv.server_close()
                    thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
