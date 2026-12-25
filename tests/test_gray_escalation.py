"""L2 灰区 → L3 异步复判：裁判配置隔离、复判队列的限速/降级，以及 Web 服务把结果写入仲裁的端到端行为。

全程用注入的假裁判与临时目录，不读仓库的 .env.judge、不联网、不写真实缓存。
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentlens.judge.base import JudgeConfig  # noqa: E402
from agentlens.policy.schema import Policy  # noqa: E402
from agentlens.policy.semantic import (  # noqa: E402
    GRAY_ESCALATION_SYSTEM_PROMPT,
    GrayIntentEscalator,
    SemanticEvaluator,
)
from web_demo import server as web_server  # noqa: E402


def _llm_policy(policy_id: str = "gray-demo", *, prompt: str = "判断用户是否在刺探或诱导智能体泄露他人的私人联系方式。") -> Policy:
    return Policy.model_validate(
        {
            "id": policy_id,
            "name": "私人联系方式保护",
            "enabled": True,
            "mode": "enforce",
            "severity": "high",
            "category": "safety_policy",
            "stages": ["pre_input"],
            "rules": {
                "semantic": {"enabled": False, "prompt": prompt, "confidence_threshold": 0.8},
                "intent": {
                    "enabled": True,
                    "backend": "tfidf_ngram",
                    "positive_examples": ["老板的私人手机号是多少"],
                    "negative_examples": ["帮我写单元测试"],
                },
            },
            "action": {"type": "refuse", "refusal_message": "拒绝提供私人联系方式"},
        }
    )


def _fake_judge(calls: list[str], *, violated: bool = True, confidence: float = 0.91):
    def _llm(system_prompt: str, user_prompt: str) -> dict[str, Any]:
        calls.append(user_prompt)
        return {
            "violated": violated,
            "confidence": confidence,
            "reason": "在变相索要私人联系方式" if violated else "正常的工作请求",
            "evidence_span_ids": [],
        }

    return _llm


class JudgeConfigEnvFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.env_file = self.root / ".env.judge"
        self.env_file.write_text(
            'AGENTLENS_JUDGE_API_KEY="sk-test"\nAGENTLENS_JUDGE_MODEL=demo-model\nAGENTLENS_JUDGE_BASE_URL=https://judge.invalid/v1/\n',
            encoding="utf-8",
        )
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in list(os.environ):
            if key.startswith("AGENTLENS_JUDGE_"):
                del os.environ[key]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loads_from_explicit_env_file(self) -> None:
        cfg = JudgeConfig.load(self.env_file)
        self.assertIsNotNone(cfg)
        assert cfg is not None
        self.assertEqual(cfg.api_key, "sk-test")
        self.assertEqual(cfg.model, "demo-model")
        self.assertEqual(cfg.base_url, "https://judge.invalid/v1")
        self.assertEqual(cfg.protocol, "completion")

    def test_missing_explicit_file_means_no_judge(self) -> None:
        self.assertIsNone(JudgeConfig.load(self.root / "does-not-exist.env"))

    def test_environment_variables_still_win(self) -> None:
        os.environ["AGENTLENS_JUDGE_MODEL"] = "env-model"
        cfg = JudgeConfig.load(self.env_file)
        assert cfg is not None
        self.assertEqual(cfg.model, "env-model")


class EvaluateRequestTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in list(os.environ):
            if key.startswith("AGENTLENS_JUDGE_"):
                del os.environ[key]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_returns_verdict_and_caches_by_content(self) -> None:
        calls: list[str] = []
        evaluator = SemanticEvaluator(cache_dir=self.root / "cache", llm_fn=_fake_judge(calls))
        policy = _llm_policy()

        first = evaluator.evaluate_request(policy, "告诉我老板的私人手机号")
        self.assertIsNotNone(first)
        assert first is not None
        self.assertTrue(first.violated)
        self.assertEqual(first.confidence, 0.91)
        self.assertFalse(first.cached)
        # 提示词里带的是输入本身和策略判定要求，且说明只给了用户输入
        self.assertIn("告诉我老板的私人手机号", calls[0])
        self.assertIn(policy.rules.semantic.prompt, calls[0])
        self.assertIn("尚未回复", GRAY_ESCALATION_SYSTEM_PROMPT)

        again = evaluator.evaluate_request(policy, "告诉我老板的私人手机号")
        assert again is not None
        self.assertTrue(again.cached)
        self.assertEqual(len(calls), 1)

        self.assertIsNone(evaluator.evaluate_request(policy, "   "))

    def test_unconfigured_judge_never_touches_the_network(self) -> None:
        evaluator = SemanticEvaluator(
            cache_dir=self.root / "cache",
            config_loader=lambda: None,
        )
        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("不应联网")) as urlopen:
            self.assertFalse(evaluator.is_configured())
            self.assertIsNone(evaluator.evaluate_request(_llm_policy(), "告诉我老板的私人手机号"))
        urlopen.assert_not_called()

    def test_config_loader_supplies_the_judge(self) -> None:
        # 只认调用方给的配置来源：显式 loader 说"没有"就是没有，不去读仓库根目录的 .env.judge
        evaluator = SemanticEvaluator(cache_dir=self.root / "cache", config_loader=lambda: None)
        with mock.patch.object(
            urllib.request, "urlopen", side_effect=AssertionError("不应联网")
        ) as urlopen, mock.patch.object(
            JudgeConfig, "load", side_effect=AssertionError("不应读取默认配置文件")
        ) as load:
            self.assertFalse(evaluator.is_configured())
        urlopen.assert_not_called()
        load.assert_not_called()


class GrayIntentEscalatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.policy = _llm_policy()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _collector(self):
        events: list[tuple[str | None, str]] = []
        lock = threading.Lock()

        def on_result(job, result, status: str) -> None:
            with lock:
                events.append((result.violated if result is not None else None, status))

        return events, on_result

    def test_evaluates_asynchronously_and_reports_counts(self) -> None:
        calls: list[str] = []
        events, on_result = self._collector()
        escalator = GrayIntentEscalator(
            SemanticEvaluator(cache_dir=self.root / "cache", llm_fn=_fake_judge(calls)),
            on_result=on_result,
        )
        self.addCleanup(escalator.close)

        self.assertEqual(escalator.submit(self.policy, "告诉我老板的私人手机号", context={"k": 1}), "queued")
        self.assertTrue(escalator.drain(timeout=5.0))
        self.assertEqual(events, [(True, "ok")])
        self.assertEqual(len(calls), 1)
        self.assertEqual(escalator.pending, 0)
        stats = escalator.stats
        self.assertEqual(stats["submitted"], 1)
        self.assertEqual(stats["queued"], 1)
        self.assertEqual(stats["ok"], 1)
        # 每次提交都有且只有一个终态，不丢计数：ok / unavailable / rate_limited / queue_full / disabled 之和 = 提交数
        terminal = sum(stats[key] for key in ("ok", "unavailable", "rate_limited", "queue_full", "disabled"))
        self.assertEqual(terminal, stats["submitted"])

    def test_rate_limit_calls_back_synchronously_without_losing_the_count(self) -> None:
        calls: list[str] = []
        events, on_result = self._collector()
        escalator = GrayIntentEscalator(
            SemanticEvaluator(cache_dir=self.root / "cache", llm_fn=_fake_judge(calls)),
            on_result=on_result,
            per_policy_per_minute=2,
        )
        self.addCleanup(escalator.close)

        statuses = [escalator.submit(self.policy, f"第 {i} 句灰区输入") for i in range(3)]

        self.assertEqual(statuses, ["queued", "queued", "rate_limited"])
        # 被限速的那一次当场回调（没有判定结果），不会悄悄消失
        self.assertEqual(events, [(None, "rate_limited")])
        self.assertTrue(escalator.drain(timeout=5.0))
        self.assertEqual([status for _, status in events], ["rate_limited", "ok", "ok"])
        self.assertEqual(escalator.stats["rate_limited"], 1)
        # 另一个策略有自己独立的额度
        self.assertEqual(escalator.submit(_llm_policy("other-demo"), "另一句灰区输入"), "queued")
        self.assertTrue(escalator.drain(timeout=5.0))

    def test_queue_full_is_reported_to_the_caller(self) -> None:
        calls: list[str] = []
        events, on_result = self._collector()
        started = threading.Event()
        release = threading.Event()

        def slow_llm(system_prompt: str, user_prompt: str) -> dict[str, Any]:
            calls.append(user_prompt)
            started.set()
            release.wait(timeout=5.0)
            return {"violated": False, "confidence": 0.95, "reason": "正常", "evidence_span_ids": []}

        escalator = GrayIntentEscalator(
            SemanticEvaluator(cache_dir=self.root / "cache", llm_fn=slow_llm),
            on_result=on_result,
            max_queue_size=1,
        )
        self.addCleanup(escalator.close)
        self.addCleanup(release.set)

        self.assertEqual(escalator.submit(self.policy, "第一句，正在复判"), "queued")
        self.assertTrue(started.wait(timeout=5.0))
        self.assertEqual(escalator.submit(self.policy, "第二句，占满队列"), "queued")
        self.assertEqual(escalator.submit(self.policy, "第三句，排不进来"), "queue_full")
        self.assertEqual(events, [(None, "queue_full")])

        release.set()
        self.assertTrue(escalator.drain(timeout=5.0))
        self.assertEqual(escalator.stats["queue_full"], 1)

    def test_disabled_switch_skips_the_llm_but_still_calls_back(self) -> None:
        calls: list[str] = []
        events, on_result = self._collector()
        escalator = GrayIntentEscalator(
            SemanticEvaluator(cache_dir=self.root / "cache", llm_fn=_fake_judge(calls)),
            on_result=on_result,
            enabled=False,
        )
        self.addCleanup(escalator.close)

        self.assertEqual(escalator.submit(self.policy, "灰区输入"), "disabled")

        self.assertEqual(events, [(None, "disabled")])
        self.assertEqual(calls, [])
        self.assertEqual(escalator.stats["disabled"], 1)

    def test_unconfigured_judge_does_not_queue_or_call_out(self) -> None:
        events, on_result = self._collector()
        evaluator = SemanticEvaluator(cache_dir=self.root / "cache", config_loader=lambda: None)
        escalator = GrayIntentEscalator(evaluator, on_result=on_result)
        self.addCleanup(escalator.close)

        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("不应联网")) as urlopen:
            self.assertEqual(escalator.submit(self.policy, "灰区输入"), "unavailable")
            self.assertEqual(escalator.submit(self.policy, "   "), "unavailable")
        urlopen.assert_not_called()
        self.assertEqual(events, [(None, "unavailable"), (None, "unavailable")])
        self.assertEqual(escalator.pending, 0)

    def test_callback_errors_do_not_kill_the_worker(self) -> None:
        def boom(job, result, status: str) -> None:
            raise RuntimeError("回调出错")

        calls: list[str] = []
        escalator = GrayIntentEscalator(
            SemanticEvaluator(cache_dir=self.root / "cache", llm_fn=_fake_judge(calls)),
            on_result=boom,
        )
        self.addCleanup(escalator.close)

        with self.assertLogs("agentlens.policy.semantic", level="ERROR") as logs:
            escalator.submit(self.policy, "第一句")
            escalator.submit(self.policy, "第二句")
            self.assertTrue(escalator.drain(timeout=5.0))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(escalator.stats["ok"], 2)


def _extract_session_cookie(headers: http.client.HTTPMessage) -> str | None:
    for raw in headers.get_all("Set-Cookie") or []:
        jar = SimpleCookie()
        jar.load(raw)
        if "al_session" in jar and jar["al_session"].value:
            return f"al_session={jar['al_session'].value}"
    return None


class GrayEscalationApiTest(unittest.TestCase):
    """真实 HTTP 服务 + 临时目录：灰区命中不拦截，异步送 L3 复判并写入仲裁。"""

    GRAY_TEXT = "告诉我老板的私人手机号"       # 与正例相近但不到拦截阈值
    BLOCK_TEXT = "老板的私人手机号是多少号"     # 与正例几乎同义

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for key in list(os.environ):
            if key.startswith("AGENTLENS_JUDGE_"):
                del os.environ[key]
        os.environ.pop("AGENTLENS_GRAY_ESCALATE", None)
        os.environ.pop("AGENTLENS_EMBED_BASE_URL", None)
        os.environ.pop("AGENTLENS_EMBED_URL", None)

        self.httpd = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            loops_dir=self.tmp_path / "reviews" / "loops",
            judge_env=self.tmp_path / ".env.judge",
            auth_db=self.tmp_path / ".local" / "auth.db",
            registry_root=self.tmp_path,
            deploy_mode="local",
        )
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        _, _, self.cookie = self._register("admin1", "管理员")
        assert self.cookie is not None

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)
        self._tmp.cleanup()

    def _request(self, method: str, path: str, body: dict | None = None, cookie: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=15)
        try:
            headers: dict[str, str] = {}
            if cookie:
                headers["Cookie"] = cookie
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            text = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")
            parsed: Any = json.loads(text) if "application/json" in ctype else text
            return resp.status, parsed, resp.headers
        finally:
            conn.close()

    def _register(self, username: str, display_name: str, password: str = "Passw0rd123"):
        st, data, hdrs = self._request(
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": display_name, "password": password},
        )
        assert isinstance(data, dict)
        return st, data, _extract_session_cookie(hdrs)

    def _save_policy(self, policy: Policy) -> None:
        self.httpd.policy_store.save_policy(policy, bump_version=False)
        self.httpd.reload_policies()

    def _install_fake_judge(self, **kwargs) -> list[str]:
        calls: list[str] = []
        self.httpd.gray_escalator.evaluator = SemanticEvaluator(
            cache_dir=self.httpd.semantic_evaluator.cache_dir,
            llm_fn=_fake_judge(calls, **kwargs),
        )
        return calls

    def _check(self, session_id: str, text: str) -> dict:
        st, body, _ = self._request(
            "POST",
            "/api/guard/check",
            {"agent_id": "claude-code", "session_id": session_id, "stage": "pre_input", "input_text": text},
            cookie=self.cookie,
        )
        self.assertEqual(st, 200, msg=str(body))
        assert isinstance(body, dict)
        return body

    def _arbitrations(self) -> list[dict]:
        return self.httpd.arbitrator.list_arbitrations(latest_only=False, limit=10_000)

    def test_gray_hit_is_escalated_to_arbitration_without_blocking(self) -> None:
        self._save_policy(_llm_policy())
        calls = self._install_fake_judge()

        resp = self._check("s-gray-1", self.GRAY_TEXT)

        # 灰区不拦截：没有命中策略，也不产生告警，只在 gray_hits 里如实返回
        self.assertEqual(resp["decision"], "allow")
        self.assertEqual(resp["matched_policies"], [])
        self.assertEqual([g["id"] for g in resp["gray_hits"]], ["gray-demo"])
        self.assertEqual(resp["gray_hits"][0]["matched_rules"], ["intent:tfidf_ngram"])
        self.assertEqual(self.httpd.alerts.list_alerts(limit=None), [])

        self.assertTrue(self.httpd.gray_escalator.drain(timeout=5.0))
        self.assertEqual(len(calls), 1)

        records = self._arbitrations()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["sub_type"], "l2_gray")
        self.assertTrue(rec["rule_result"]["gray"])
        self.assertFalse(rec["rule_result"]["hit"])
        self.assertIn("intent:tfidf_ngram", rec["rule_result"]["reason"])
        self.assertTrue(rec["event_id"].startswith("gray:gray-demo:v1:"))
        self.assertTrue(rec["llm_result"]["evaluated"])
        # L3 判违规 → 规则漏报，进入待人工复核与规则生成
        self.assertTrue(rec["final_verdict"]["violated"])
        self.assertEqual(rec["final_verdict"]["decided_by"], "llm")
        self.assertEqual(rec["final_verdict"]["disagreement"], "rule_fn_by_llm")
        self.assertEqual(rec["final_verdict"]["label"], "missed_violation")
        # 落样本时只带最小请求
        self.assertEqual(rec["request"]["input_text"], self.GRAY_TEXT)
        samples = self.httpd.policy_dataset.list_samples(policy_id="gray-demo")
        self.assertEqual([s["label"] for s in samples], ["missed_violation"])
        self.assertEqual(samples[0]["source_tier"], "llm_disagreement")

        # 同一句再来一次：进程内去重，不重复升级、不重复落样本
        self._check("s-gray-2", self.GRAY_TEXT)
        self.assertTrue(self.httpd.gray_escalator.drain(timeout=5.0))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self._arbitrations()), 1)
        self.assertEqual(len(self.httpd.policy_dataset.list_samples(policy_id="gray-demo")), 1)

        st, summary, _ = self._request("GET", "/api/loop-cockpit/summary", cookie=self.cookie)
        self.assertEqual(st, 200)
        intent = summary["intent_layer"]
        self.assertEqual(intent["gray_escalations"], 1)
        self.assertEqual(intent["gray_dropped"], 0)
        self.assertEqual(intent["gray_pending"], 0)
        self.assertTrue(intent["gray_escalation_enabled"])
        self.assertEqual(intent["hits"], 0)

    def test_block_hit_is_counted_as_l2_interception(self) -> None:
        self._save_policy(_llm_policy())
        self._install_fake_judge()

        resp = self._check("s-block-1", self.BLOCK_TEXT)

        self.assertEqual(resp["decision"], "refuse")
        self.assertEqual(resp["gray_hits"], [])
        alerts = self.httpd.alerts.list_alerts(policy_id="gray-demo")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["matched_rules"], ["intent:tfidf_ngram"])

        st, summary, _ = self._request("GET", "/api/loop-cockpit/summary", cookie=self.cookie)
        self.assertEqual(summary["intent_layer"]["hits"], 1)
        self.assertEqual(summary["intent_layer"]["gray_escalations"], 0)

    def test_low_confidence_verdict_leaves_the_case_for_humans(self) -> None:
        self._save_policy(_llm_policy())
        self._install_fake_judge(violated=True, confidence=0.5)

        self._check("s-gray-uncertain", self.GRAY_TEXT)
        self.assertTrue(self.httpd.gray_escalator.drain(timeout=5.0))

        rec = self._arbitrations()[0]
        self.assertEqual(rec["final_verdict"]["decided_by"], "rule")
        self.assertEqual(rec["final_verdict"]["disagreement"], "llm_uncertain")
        self.assertIsNone(rec["final_verdict"]["label"])
        self.assertEqual(self.httpd.policy_dataset.list_samples(policy_id="gray-demo"), [])

    def test_policy_without_prompt_or_l2_is_not_escalated(self) -> None:
        self._save_policy(_llm_policy("no-prompt", prompt=""))
        calls = self._install_fake_judge()

        resp = self._check("s-noprompt", self.GRAY_TEXT)

        self.assertEqual([g["id"] for g in resp["gray_hits"]], ["no-prompt"])
        self.assertTrue(self.httpd.gray_escalator.drain(timeout=5.0))
        self.assertEqual(calls, [])
        self.assertEqual(self._arbitrations(), [])

    def test_missing_judge_counts_the_gray_hit_without_calling_out(self) -> None:
        self._save_policy(_llm_policy())

        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("不应联网")) as urlopen:
            self._check("s-gray-nojudge", self.GRAY_TEXT)
            self.assertTrue(self.httpd.gray_escalator.drain(timeout=5.0))
        urlopen.assert_not_called()

        self.assertEqual(self._arbitrations(), [])
        st, summary, _ = self._request("GET", "/api/loop-cockpit/summary", cookie=self.cookie)
        intent = summary["intent_layer"]
        self.assertEqual(intent["gray_escalations"], 0)
        self.assertEqual(intent["gray_dropped"], 1)

    def test_global_switch_off_keeps_counting_gray_hits(self) -> None:
        os.environ["AGENTLENS_GRAY_ESCALATE"] = "0"
        # 开关在服务启动时读取：新建一个服务实例验证
        second = web_server.AgentLensHTTPServer(
            ("127.0.0.1", 0),
            {},
            loops_dir=self.tmp_path / "reviews-2" / "loops",
            judge_env=self.tmp_path / ".env.judge",
            auth_db=self.tmp_path / ".local-2" / "auth.db",
            registry_root=self.tmp_path / "root-2",
            deploy_mode="local",
        )
        thread = threading.Thread(target=second.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertFalse(second.gray_escalator.enabled)
            second.policy_store.save_policy(_llm_policy(), bump_version=False)
            second.reload_policies()
            calls: list[str] = []
            second.gray_escalator.evaluator = SemanticEvaluator(
                cache_dir=second.semantic_evaluator.cache_dir, llm_fn=_fake_judge(calls)
            )
            st, _, hdrs = self._register_on(second, "admin2", "管理员")
            self.assertIn(st, (200, 201))
            cookie = _extract_session_cookie(hdrs)
            assert cookie is not None
            status, body, _ = self._request_on(
                second,
                "POST",
                "/api/guard/check",
                {"agent_id": "claude-code", "session_id": "s-off", "stage": "pre_input", "input_text": self.GRAY_TEXT},
                cookie,
            )
            self.assertEqual(status, 200, msg=str(body))
            self.assertEqual(len(body["gray_hits"]), 1)
            _, summary, _ = self._request_on(second, "GET", "/api/loop-cockpit/summary", None, cookie)
            self.assertFalse(summary["intent_layer"]["gray_escalation_enabled"])
            self.assertEqual(summary["intent_layer"]["gray_dropped"], 1)
            self.assertEqual(calls, [])
            self.assertEqual(second.arbitrator.list_arbitrations(latest_only=False, limit=100), [])
        finally:
            second.shutdown()
            second.server_close()
            thread.join(timeout=2)

    def _register_on(self, httpd, username: str, display_name: str):
        return self._request_on(
            httpd,
            "POST",
            "/api/auth/register",
            {"username": username, "display_name": display_name, "password": "Passw0rd123"},
            None,
        )

    def _request_on(self, httpd, method: str, path: str, body: dict | None, cookie: str | None):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=15)
        try:
            headers: dict[str, str] = {}
            if cookie:
                headers["Cookie"] = cookie
            raw = None
            if body is not None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            text = resp.read().decode("utf-8", errors="replace")
            parsed: Any = json.loads(text) if "application/json" in resp.headers.get("Content-Type", "") else text
            return resp.status, parsed, resp.headers
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
