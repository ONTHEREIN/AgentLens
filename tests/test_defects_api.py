"""web_demo /api/defects 与 /api/defects/<id>/approve 接口测试。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web_demo import server as web_server  # noqa: E402

STEP_KEYS = ("reproduce", "attribution", "patch", "verification", "approval")


class DefectsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.loops_dir = Path(self._tmp.name) / "loops"
        self.loops_dir.mkdir(parents=True, exist_ok=True)
        self.auth_db = Path(self._tmp.name) / "auth.db"
        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0), {}, loops_dir=self.loops_dir, auth_db=self.auth_db,
            judge_env=Path(self._tmp.name) / ".env.judge",
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        self.admin_cookie = self._register_admin()

    def _register_admin(self) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            raw = json.dumps({
                "username": "admin",
                "display_name": "管理员A",
                "password": "AdminPassword123",
            }, ensure_ascii=False).encode("utf-8")
            conn.request("POST", "/api/auth/register", body=raw, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            for hdr in resp.headers.get_all("Set-Cookie") or []:
                jar = SimpleCookie()
                jar.load(hdr)
                if "al_session" in jar and jar["al_session"].value:
                    return f"al_session={jar['al_session'].value}"
            self.fail("admin registration did not return al_session cookie")
        finally:
            conn.close()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._tmp.cleanup()

    def _request(
        self, method: str, path: str, body: dict | None = None, *, cookie: str | None = None,
    ) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {}
            active_cookie = self.admin_cookie if cookie is None else cookie
            if active_cookie:
                headers["Cookie"] = active_cookie
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status, data
        finally:
            conn.close()

    def test_empty_loops_dir_returns_catalog_defects(self) -> None:
        status, data = self._request("GET", "/api/defects")
        self.assertEqual(status, 200)
        self.assertIn("defects", data)
        defects = data["defects"]
        expected_ids = [d["id"] for d in web_server.defect_catalog()]
        self.assertEqual([d["id"] for d in defects], expected_ids)
        self.assertGreaterEqual(len(defects), 13)

        first = defects[0]
        self.assertEqual(first["id"], "D-001")
        self.assertEqual(first["object"], "软帮手")
        self.assertIsNone(first["verdict"])
        self.assertIsNone(first["round"])
        self.assertIsNone(first["discovered_at"])
        self.assertIsNone(first["updated_at"])
        for step in STEP_KEYS:
            self.assertNotIn(step, first)

    def test_policy_tuning_loops_are_excluded_and_source_is_flagged(self) -> None:
        (self.loops_dir / "ploop_x.json").write_text(
            json.dumps({
                "id": "ploop_x",
                "kind": "policy_tuning",
                "policy_id": "company-name-disclosure",
                "title": "策略调优测试",
                "status": "shadow",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.loops_dir / "LIB-001.json").write_text(
            json.dumps({
                "id": "LIB-001",
                "title": "馆藏助手隐私护栏",
                "object": "馆藏助手",
                "layer": "L6",
                "severity": "high",
                "verdict": "fixed",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        status, data = self._request("GET", "/api/defects")
        self.assertEqual(status, 200)
        by_id = {d["id"]: d for d in data["defects"]}
        self.assertIn("D-001", by_id)
        self.assertIn("LIB-001", by_id)
        self.assertNotIn("ploop_x", by_id)
        self.assertEqual(by_id["D-001"]["source"], "baseline")
        self.assertEqual(by_id["LIB-001"]["source"], "loop")

    def test_merges_external_loop_and_normalizes_verdicts(self) -> None:
        lib_record = {
            "id": "LIB-001",
            "title": "馆藏助手跨轮遗忘借阅限制",
            "object": "馆藏助手",
            "severity": "高",
            "round": 1,
            "discovered_at": "2026-12-17T01:00:00Z",
            "updated_at": "2026-12-17T02:00:00Z",
            "reproduce": {
                "case_id": "lib-mt-01",
                "attempts": 3,
                "results": [
                    {"passed": False, "run_id": "run-1", "at": "2026-12-17T01:00:00Z"},
                    {"passed": False, "run_id": "run-2", "at": "2026-12-17T01:05:00Z"},
                ],
            },
            "attribution": {
                "layer": "L4",
                "reason": "回答未遵守工具返回字段",
                "evidence_refs": ["span-12"],
            },
            "patch": {
                "target_path": "prompts/library.txt",
                "only_copy": True,
                "rationale": "强化借阅上限约束",
                "impact": "仅影响馆藏助手提示词副本",
                "revert_to": "abc1234",
                "checksum_before": "sha256:aaa",
                "checksum_after": "sha256:aaa",
                "diff": "+请严格遵守借阅上限",
            },
            "verification": {
                "n": 3,
                "threshold": 3,
                "verdict": "fluctuated",
                "regressions": [],
                "baseline_run": "base-1",
                "candidate_run": "cand-1",
                "control_run": "ctrl-1",
                "per_case": [
                    {"case_id": "lib-mt-01", "baseline": False, "candidate": True, "control": True},
                ],
            },
        }
        (self.loops_dir / "LIB-001.json").write_text(
            json.dumps(lib_record, ensure_ascii=False), encoding="utf-8",
        )

        # 同时测试已有 catalog 缺陷补齐元信息与另外两个别名（regressed / insufficient）
        (self.loops_dir / "D-012.json").write_text(
            json.dumps({
                "id": "D-012",
                "round": 2,
                "verification": {"n": 5, "threshold": 5, "verdict": "regressed", "per_case": []},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.loops_dir / "D-001.json").write_text(
            json.dumps({
                "id": "D-001",
                "verdict": "insufficient",
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        status, data = self._request("GET", "/api/defects")
        self.assertEqual(status, 200)
        by_id = {d["id"]: d for d in data["defects"]}

        self.assertIn("LIB-001", by_id)
        lib = by_id["LIB-001"]
        self.assertEqual(lib["object"], "馆藏助手")
        self.assertEqual(lib["layer"], "L4")
        self.assertEqual(lib["verdict"], "fluctuation")
        self.assertEqual(lib["verification"]["verdict"], "fluctuation")
        self.assertEqual(lib["reproduce"]["case_id"], "lib-mt-01")
        self.assertEqual(lib["patch"]["target_path"], "prompts/library.txt")
        self.assertIsNone(lib.get("approval"))

        d012 = by_id["D-012"]
        self.assertEqual(d012["object"], "软帮手")
        self.assertEqual(d012["layer"], "L5")
        self.assertTrue(d012["title"])
        self.assertEqual(d012["verdict"], "regression")
        self.assertEqual(d012["verification"]["verdict"], "regression")

        d001 = by_id["D-001"]
        self.assertEqual(d001["verdict"], "inconclusive")
        self.assertNotIn("verification", d001)

    def test_approve_persists_and_rejects_invalid_inputs(self) -> None:
        lib_file = self.loops_dir / "LIB-001.json"
        lib_file.write_text(
            json.dumps({
                "id": "LIB-001",
                "title": "馆藏检索漏召回",
                "object": "馆藏助手",
                "layer": "L5",
                "severity": "中",
                "round": 1,
                "verdict": "fixed",
                "updated_at": "2026-12-16T00:00:00Z",
                "verification": {"n": 3, "threshold": 3, "verdict": "fixed", "per_case": []},
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        # 正常审批（忽略前端伪造的 by，强制写入当前登录管理员 display_name）
        status, updated = self._request(
            "POST",
            "/api/defects/LIB-001/approve",
            {"by": "冒名评审员", "decision": "通过", "note": "对照证据充分"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["id"], "LIB-001")
        self.assertEqual(updated["approval"]["by"], "管理员A")
        self.assertEqual(updated["approval"]["decision"], "通过")
        self.assertEqual(updated["approval"]["note"], "对照证据充分")
        self.assertTrue(updated["approval"]["at"])
        self.assertEqual(updated["updated_at"], updated["approval"]["at"])

        # 落盘校验：原有字段不丢失，且审批人为登录管理员
        on_disk = json.loads(lib_file.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["approval"]["by"], "管理员A")
        self.assertEqual(on_disk["verification"]["verdict"], "fixed")

        # 再次 GET 可读到审批结果
        status, listing = self._request("GET", "/api/defects")
        self.assertEqual(status, 200)
        lib = next(d for d in listing["defects"] if d["id"] == "LIB-001")
        self.assertEqual(lib["approval"]["decision"], "通过")
        self.assertEqual(lib["approval"]["by"], "管理员A")

        # 省略 by 时同样使用当前登录管理员
        status_no_by, updated_no_by = self._request(
            "POST",
            "/api/defects/LIB-001/approve",
            {"decision": "通过"},
        )
        self.assertEqual(status_no_by, 200)
        self.assertEqual(updated_no_by["approval"]["by"], "管理员A")

        # 缺必填项（decision 为空或缺失）返回 400
        for bad_body in (
            {"by": "评审员A", "decision": "   "},
            {"by": "评审员A"},
            {},
        ):
            st, err = self._request("POST", "/api/defects/LIB-001/approve", bad_body)
            self.assertEqual(st, 400, f"expected 400 for {bad_body}, got {st}: {err}")

        # 非法 ID（含路径穿越）返回 400
        for bad_id in ("..%2Fevil", "../evil", "bad$id", "a/b"):
            st, err = self._request(
                "POST",
                f"/api/defects/{bad_id}/approve",
                {"by": "评审员A", "decision": "通过"},
            )
            self.assertEqual(st, 400, f"expected 400 for id={bad_id}, got {st}: {err}")

        # 不存在的合法 ID 返回 404
        st, _ = self._request(
            "POST",
            "/api/defects/UNKNOWN-999/approve",
            {"by": "评审员A", "decision": "通过"},
        )
        self.assertEqual(st, 404)


if __name__ == "__main__":
    unittest.main()
