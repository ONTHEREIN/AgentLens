"""将 scripts/*_selftest.py 与 *_selfcheck.py 收拢进 tests/ 统一 unittest 入口。"""

from __future__ import annotations

import importlib
import inspect
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SELFCHECK_MODULES = (
    "scripts.compare_report_selftest",
    "scripts.generate_adversarial_selftest",
    "scripts.library_seeded_guard_selftest",
    "scripts.loop_selftest",
    "scripts.multiturn_guard_selftest",
    "scripts.multiturn_red_selftest",
    "scripts.multiturn_rubric_selftest",
    "scripts.onegzus_fallback_selftest",
    "scripts.plan_allow_extra_selfcheck",
    "scripts.plan_step_selftest",
    "scripts.recorder_selfcheck",
    "scripts.red_proof_selftest",
    "scripts.render_score_selftest",
    "scripts.results_selftest",
    "scripts.score_selftest",
    "scripts.t2_selfcheck",
)


class ScriptSelfchecksTest(unittest.TestCase):
    def test_all_script_selfchecks_registered(self) -> None:
        discovered = sorted(
            f"scripts.{p.stem}"
            for pattern in ("*_selftest.py", "*_selfcheck.py")
            for p in (ROOT / "scripts").glob(pattern)
        )
        self.assertEqual(discovered, sorted(SELFCHECK_MODULES))


def _make_test(module_name: str):
    def _run(self: unittest.TestCase) -> None:
        mod = importlib.import_module(module_name)
        buf = io.StringIO()
        kwargs = {"argv": []} if "argv" in inspect.signature(mod.main).parameters else {}
        with redirect_stdout(buf):
            rc = mod.main(**kwargs)
        self.assertEqual(rc, 0, f"{module_name} returned {rc}:\n{buf.getvalue()}")

    _run.__name__ = f"test_{module_name.split('.')[-1]}"
    return _run


for _mod_name in SELFCHECK_MODULES:
    setattr(ScriptSelfchecksTest, f"test_{_mod_name.split('.')[-1]}", _make_test(_mod_name))


if __name__ == "__main__":
    unittest.main()
