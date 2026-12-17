"""提交包打包器测试：D-012 静态对比报告归档、check_public 红线与套件扩展点。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import pack_submission  # noqa: E402


class PackSubmissionTest(unittest.TestCase):
    def test_d012_compare_report_exists_and_self_contained(self) -> None:
        report = pack_submission.D012_COMPARE_REPORT
        self.assertTrue(report.is_file(), f"缺少固化报告：{report}")
        html = report.read_text(encoding="utf-8")
        for needle in (
            "20261112-0958-1278",
            "20261112-1034-ee55",
            "已修复",
            "新增失败",
            "McNemar",
            "p90",
            "perf_notice_search_001",
            "exams_days_left_001",
        ):
            self.assertIn(needle, html)
        self.assertNotIn("<script src=", html)
        self.assertNotIn("<link rel=\"stylesheet\" href=\"http", html)

    def test_copy_compare_report_and_check_public(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "pkg"
            pkg.mkdir()
            dst = pack_submission.copy_compare_report(pkg)
            self.assertEqual(dst, pkg / "05-报告" / "d012-fix-compare-report.html")
            self.assertTrue(dst.is_file())
            pack_submission.check_public(pkg)

    def test_check_public_blocks_real_account_and_secrets_in_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "pkg"
            (pkg / "05-报告").mkdir(parents=True)
            bad_real = pkg / "05-报告" / "bad-real.html"
            bad_real.write_text('<html>{"account": "real"}</html>', encoding="utf-8")
            with self.assertRaises(SystemExit):
                pack_submission.check_public(pkg)
            bad_real.unlink()

            bad_key = pkg / "05-报告" / "bad-key.html"
            bad_key.write_text("<html>sk-1234567890abcdefghijklmno</html>", encoding="utf-8")
            with self.assertRaises(SystemExit):
                pack_submission.check_public(pkg)

    def test_resolve_suites_extends_with_multiturn(self) -> None:
        expected = pack_submission.load_expectations()
        self.assertIn("multiturn", pack_submission.SUITES)
        self.assertEqual(pack_submission.resolve_suites(expected), pack_submission.SUITES)
        self.assertEqual(pack_submission.ADAPTER_OF.get("multiturn"), "library")

        with tempfile.TemporaryDirectory() as tmp:
            cases_root = Path(tmp)
            (cases_root / "extra_suite").mkdir()
            extended = {**expected, "extra_suite": {"reason": "test", "failures": []}}
            resolved = pack_submission.resolve_suites(extended, cases_root=cases_root)
            self.assertEqual(resolved, (*pack_submission.SUITES, "extra_suite"))


if __name__ == "__main__":
    unittest.main()
