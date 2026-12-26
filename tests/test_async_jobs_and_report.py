"""FR-1 异步运行任务（/api/run, /api/jobs, /api/jobs/<id>/cancel）与 FR-6 HTML 报告下载（/api/runs/<id>/report）测试。"""

from __future__ import annotations

import http.client
from http.cookies import SimpleCookie
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.adapters.base import AgentOutput, BaseAdapter  # noqa: E402
from agentlens.adapters.campus_copilot import CampusCopilotAdapter  # noqa: E402
from agentlens.cases import load_cases  # noqa: E402
from agentlens.runner import run as run_cases  # noqa: E402
from web_demo import server as web_server  # noqa: E402


class _SlowAdapter(BaseAdapter):
    """可控延迟的桩适配器，用于稳定测试进度汇报与运行中取消。"""

    name = "campus_copilot"
    model = "slow-stub"

    def __init__(self, first_started: threading.Event, allow_continue: threading.Event) -> None:
        self._inner = CampusCopilotAdapter()
        self._first_started = first_started
        self._allow_continue = allow_continue
        self.calls: list[str] = []

    def invoke(self, case, *, run_id: str) -> AgentOutput:
        self.calls.append(case.id)
        if len(self.calls) == 1:
            self._first_started.set()
            self._allow_continue.wait(timeout=5)
        return self._inner.invoke(case, run_id=run_id)


class RunnerHooksTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.out_dir = Path(self._tmp.name) / "results"
        self.cases = load_cases(ROOT / "cases")[:3]
        self.assertEqual(len(self.cases), 3)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_on_progress_called_per_case_and_writes_artifacts(self) -> None:
        events: list[tuple[int, int, str, bool]] = []
        result = run_cases(
            self.cases,
            CampusCopilotAdapter(),
            out_dir=self.out_dir,
            llm_judge=False,
            on_progress=lambda d, t, cid, ok: events.append((d, t, cid, ok)),
        )
        self.assertEqual(len(events), 3)
        self.assertEqual([(e[0], e[1], e[2]) for e in events], [
            (1, 3, self.cases[0].id),
            (2, 3, self.cases[1].id),
            (3, 3, self.cases[2].id),
        ])
        self.assertTrue(all(isinstance(e[3], bool) for e in events))
        self.assertIsNotNone(result.out_dir)
        assert result.out_dir is not None
        self.assertTrue((result.out_dir / "traces.jsonl").is_file())
        self.assertTrue((result.out_dir / "summary.json").is_file())

    def test_cancel_event_stops_cleanly_without_partial_run_dir(self) -> None:
        cancel = threading.Event()
        events: list[tuple[int, int, str, bool]] = []

        def on_progress(done: int, total: int, case_id: str, passed: bool) -> None:
            events.append((done, total, case_id, passed))
            if done == 1:
                cancel.set()

        result = run_cases(
            self.cases,
            CampusCopilotAdapter(),
            out_dir=self.out_dir,
            llm_judge=False,
            on_progress=on_progress,
            cancel_event=cancel,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(len(result.pairs), 1)
        self.assertIsNone(result.out_dir)
        self.assertFalse((self.out_dir / result.run_id).exists())


class AsyncJobsAndReportApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.results_dir = Path(self._tmp.name) / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.auth_db = Path(self._tmp.name) / "auth.db"
        self.seed_cases = load_cases(ROOT / "cases")[:3]
        self._orig_results_dir = web_server.RESULTS_DIR
        web_server.RESULTS_DIR = self.results_dir

        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {"seed": self.seed_cases},
            auth_db=self.auth_db,
            judge_env=Path(self._tmp.name) / ".env.judge",
        )
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        self.admin_cookie = self._register_admin()
        self.viewer_cookie = self._create_viewer()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        web_server.RESULTS_DIR = self._orig_results_dir
        self._tmp.cleanup()

    def _extract_cookie(self, headers: http.client.HTTPMessage) -> str | None:
        for hdr in headers.get_all("Set-Cookie") or []:
            jar = SimpleCookie()
            jar.load(hdr)
            if "al_session" in jar and jar["al_session"].value:
                return f"al_session={jar['al_session'].value}"
        return None

    def _request_raw(
        self, method: str, path: str, body: dict | None = None, *, cookie: str | None = None,
    ) -> tuple[int, bytes, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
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
            return resp.status, resp.read(), resp.headers
        finally:
            conn.close()

    def _request_json(
        self, method: str, path: str, body: dict | None = None, *, cookie: str | None = None,
    ) -> tuple[int, dict]:
        st, raw, _ = self._request_raw(method, path, body, cookie=cookie)
        return st, json.loads(raw.decode("utf-8"))

    def _register_admin(self) -> str:
        st, _, hdrs = self._request_raw(
            "POST",
            "/api/auth/register",
            {"username": "admin", "display_name": "管理员", "password": "AdminPassword123"},
            cookie="",
        )
        self.assertEqual(st, 200)
        cookie = self._extract_cookie(hdrs)
        assert cookie is not None
        return cookie

    def _create_viewer(self) -> str:
        st, raw, _ = self._request_raw(
            "POST",
            "/api/auth/register",
            {"username": "viewer1", "display_name": "观察员", "password": "ViewerPassword123"},
            cookie="",
        )
        self.assertEqual(st, 200)
        uid = json.loads(raw.decode("utf-8"))["user"]["id"]
        st_app, _ = self._request_json("POST", f"/api/users/{uid}/approve", {"role": "viewer"})
        self.assertEqual(st_app, 200)
        st_login, _, hdrs = self._request_raw(
            "POST",
            "/api/auth/login",
            {"username": "viewer1", "password": "ViewerPassword123"},
            cookie="",
        )
        self.assertEqual(st_login, 200)
        cookie = self._extract_cookie(hdrs)
        assert cookie is not None
        return cookie

    def _wait_for_job(self, job_id: str, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st, data = self._request_json("GET", "/api/jobs")
            self.assertEqual(st, 200)
            for job in data["jobs"]:
                if job["job_id"] == job_id and job["status"] in ("completed", "failed", "cancelled"):
                    return job
            time.sleep(0.05)
        self.fail(f"job {job_id} did not reach terminal status within {timeout}s")

    def test_async_run_returns_202_and_completes_with_report_download(self) -> None:
        st, job = self._request_json("POST", "/api/run", {
            "suite": "seed",
            "name": "smoke_v1",
            "llm_judge": False,
        })
        self.assertEqual(st, 202)
        expected_keys = {
            "job_id", "status", "suite", "suite_label", "name", "mode", "llm_judge",
            "record", "total", "done", "pass", "fail", "current_case",
            "started_at", "finished_at", "run_id", "error",
        }
        self.assertTrue(expected_keys.issubset(job.keys()))
        self.assertEqual(job["suite"], "seed")
        self.assertEqual(job["name"], "smoke_v1")
        self.assertEqual(job["total"], len(self.seed_cases))
        self.assertIn(job["status"], ("queued", "running", "completed"))

        finished = self._wait_for_job(job["job_id"])
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["done"], len(self.seed_cases))
        self.assertEqual(finished["pass"] + finished["fail"], len(self.seed_cases))
        self.assertIsNotNone(finished["finished_at"])
        self.assertIsNotNone(finished["run_id"])
        self.assertIsNone(finished["error"])

        run_id = finished["run_id"]
        self.assertTrue((self.results_dir / run_id / "traces.jsonl").is_file())

        # Viewer can read /api/jobs and download HTML report
        st_jobs, jobs_data = self._request_json("GET", "/api/jobs", cookie=self.viewer_cookie)
        self.assertEqual(st_jobs, 200)
        self.assertTrue(any(j["job_id"] == job["job_id"] for j in jobs_data["jobs"]))

        st_rep, rep_bytes, rep_headers = self._request_raw(
            "GET", f"/api/runs/{run_id}/report", cookie=self.viewer_cookie,
        )
        self.assertEqual(st_rep, 200)
        self.assertEqual(rep_headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(
            rep_headers.get("Content-Disposition"),
            f'attachment; filename="agentlens-report-{run_id}.html"',
        )
        html = rep_bytes.decode("utf-8")
        self.assertIn("<!doctype html>", html)
        self.assertIn(run_id, html)

        # Unauthenticated gets 401; unknown run_id gets 404
        st_unauth, _, _ = self._request_raw("GET", f"/api/runs/{run_id}/report", cookie="")
        self.assertEqual(st_unauth, 401)
        st_missing, _ = self._request_json("GET", "/api/runs/no_such_run/report", cookie=self.viewer_cookie)
        self.assertEqual(st_missing, 404)

    def test_run_validation_errors_return_400_without_creating_job(self) -> None:
        st1, _ = self._request_json("POST", "/api/run", {"suite": "unknown_suite"})
        self.assertEqual(st1, 400)
        st2, _ = self._request_json("POST", "/api/run", {"suite": "seed", "case_ids": ["not_exist"]})
        self.assertEqual(st2, 400)
        st3, _ = self._request_json("POST", "/api/run", {"suite": "seed", "name": "bad name!"})
        self.assertEqual(st3, 400)

        st_jobs, jobs_data = self._request_json("GET", "/api/jobs")
        self.assertEqual(st_jobs, 200)
        self.assertEqual(jobs_data["jobs"], [])

    def test_cancel_running_job_and_queued_job_and_authz(self) -> None:
        first_started = threading.Event()
        allow_continue = threading.Event()
        slow_adapter = _SlowAdapter(first_started, allow_continue)

        with mock.patch.dict(web_server.SUITES["seed"], {"adapter": lambda: slow_adapter}):
            st1, job1 = self._request_json("POST", "/api/run", {"suite": "seed", "llm_judge": False})
            self.assertEqual(st1, 202)
            self.assertTrue(first_started.wait(timeout=5), "worker did not start first case")

            # Submit a second job while RUN_LOCK is held -> must stay queued
            st2, job2 = self._request_json("POST", "/api/run", {"suite": "seed", "llm_judge": False})
            self.assertEqual(st2, 202)
            self.assertEqual(job2["status"], "queued")

            # Viewer cannot cancel (403); unknown job returns 404
            st_forbid, _ = self._request_json(
                "POST", f"/api/jobs/{job2['job_id']}/cancel", cookie=self.viewer_cookie,
            )
            self.assertEqual(st_forbid, 403)
            st_404, _ = self._request_json("POST", "/api/jobs/nonexistent/cancel")
            self.assertEqual(st_404, 404)

            # Cancel queued job -> immediately cancelled and never executes
            st_c2, c2 = self._request_json("POST", f"/api/jobs/{job2['job_id']}/cancel")
            self.assertEqual(st_c2, 200)
            self.assertEqual(c2["job"]["status"], "cancelled")
            self.assertIsNotNone(c2["job"]["finished_at"])

            # Cancel running job, then unblock first case -> stops before case 2
            st_c1, _ = self._request_json("POST", f"/api/jobs/{job1['job_id']}/cancel")
            self.assertEqual(st_c1, 200)
            allow_continue.set()

            done1 = self._wait_for_job(job1["job_id"])
            self.assertEqual(done1["status"], "cancelled")
            self.assertIsNone(done1["run_id"])
            self.assertEqual(len(slow_adapter.calls), 1)

    def test_job_store_keeps_active_and_recent_20_finished(self) -> None:
        # Create 25 finished jobs + 1 active job
        for i in range(25):
            job, _ = self.httpd.create_job(
                suite="seed", suite_label="Seed", name=f"j{i}", mode="offline",
                llm_judge=False, record=False, total=1,
            )
            self.httpd.update_job(job["job_id"], status="completed", finished_at="2026-12-18T00:00:00Z")
        active, _ = self.httpd.create_job(
            suite="seed", suite_label="Seed", name="active", mode="offline",
            llm_judge=False, record=False, total=1,
        )

        jobs = self.httpd.list_jobs()
        self.assertEqual(len(jobs), 21)
        self.assertEqual(jobs[0]["job_id"], active["job_id"])
        self.assertEqual(jobs[0]["status"], "queued")
        # Newest finished first
        self.assertEqual(jobs[1]["name"], "j24")
        self.assertEqual(jobs[-1]["name"], "j5")


if __name__ == "__main__":
    unittest.main()
