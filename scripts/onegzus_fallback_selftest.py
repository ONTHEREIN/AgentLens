"""OneGzusAdapter 同级/提交包路径自动探测与一键离线复现脚本自测。

覆盖：
1. `resolve_api_dir` 探测：
   - 标准同级目录（`AgentLens` 与 `GZUS-PRO-agent` 并排）
   - 提交包 `06-源码/GZUS-PRO-agent/services/api` 回退（同级或上级目录存在 `06-源码/`）
   - 优先选择自带 `.venv` 的目录；无 `.venv` 但含 `app/agent/cli.py` 时仍可命中
2. `OneGzusAdapter`：
   - 未设置 `ONEGZUS_API_DIR` 时通过探测找到提交包内 `GZUS-PRO-agent`
   - 回放模式在无独立 `.venv` 时回退到当前 Python（`sys.executable`）成功执行并返回 `status=ok`
   - 目录确实不存在时仍返回 `status=blocked`
   - 显式传 `ONEGZUS_API_DIR` 优先于自动探测
3. `scripts/reproduce_offline.py` 在独立套件（`--skip-onegzus`）上的端到端离线执行。

    .venv/bin/python scripts/onegzus_fallback_selftest.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentlens.adapters.onegzus import OneGzusAdapter, resolve_api_dir  # noqa: E402
from agentlens.cases import Case  # noqa: E402


def _make_fake_api(api_dir: Path, *, with_venv: bool = False) -> None:
    cli_py = api_dir / "app" / "agent" / "cli.py"
    cli_py.parent.mkdir(parents=True, exist_ok=True)
    (api_dir / "app" / "__init__.py").write_text("", encoding="utf-8")
    (api_dir / "app" / "agent" / "__init__.py").write_text("", encoding="utf-8")
    cli_py.write_text(
        "import json, sys\n"
        "payload = json.loads(sys.stdin.read())\n"
        "print(json.dumps({'status': 'ok', 'answer': 'mock-ok', 'spans': [], "
        "'tokens': {'prompt': 1, 'completion': 1}, 'latency_ms': 1.0, "
        "'meta': {'model': 'mock-gzus'}}))\n",
        encoding="utf-8",
    )
    if with_venv:
        py = api_dir / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.symlink_to(sys.executable)


def test_resolve_api_dir_layouts() -> None:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)

        # 1. 提交包结构：pkg/AgentLens + pkg/06-源码/GZUS-PRO-agent/services/api（无独立 .venv）
        pkg1 = tmp / "pkg_sibling_source"
        al1 = pkg1 / "AgentLens"
        al1.mkdir(parents=True)
        api1 = pkg1 / "06-源码" / "GZUS-PRO-agent" / "services" / "api"
        _make_fake_api(api1, with_venv=False)
        assert resolve_api_dir(al1, cwd=al1) == api1.resolve()

        # 2. 提交包标准结构：pkg/06-源码/AgentLens + pkg/06-源码/GZUS-PRO-agent/services/api
        pkg2 = tmp / "pkg_inside_06"
        al2 = pkg2 / "06-源码" / "AgentLens"
        al2.mkdir(parents=True)
        api2 = pkg2 / "06-源码" / "GZUS-PRO-agent" / "services" / "api"
        _make_fake_api(api2, with_venv=False)
        assert resolve_api_dir(al2, cwd=al2) == api2.resolve()

        # 3. 优先选择带 .venv 的候选目录
        pkg3 = tmp / "prefer_venv"
        al3 = pkg3 / "AgentLens"
        al3.mkdir(parents=True)
        api3_novenv = pkg3 / "GZUS-PRO-agent" / "services" / "api"
        api3_venv = pkg3 / "06-源码" / "GZUS-PRO-agent" / "services" / "api"
        _make_fake_api(api3_novenv, with_venv=False)
        _make_fake_api(api3_venv, with_venv=True)
        assert resolve_api_dir(al3, cwd=al3) == api3_venv.resolve()


def test_adapter_fallback_and_blocked() -> None:
    case = Case.model_validate({
        "id": "selftest_gzus_fallback",
        "title": "探针回退自测",
        "dimension": "functional_accuracy",
        "input": {"messages": [{"role": "user", "content": "测试回放"}]},
        "expect": {"tools": []},
    })

    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        pkg = tmp / "AgentLens-提交包"
        fake_root = pkg / "AgentLens"
        fake_root.mkdir(parents=True)
        api_dir = pkg / "06-源码" / "GZUS-PRO-agent" / "services" / "api"
        _make_fake_api(api_dir, with_venv=False)

        with patch.dict(os.environ, {"AGENTLENS_RECORD": "0"}, clear=False):
            os.environ.pop("ONEGZUS_API_DIR", None)
            with patch("agentlens.adapters.onegzus.ROOT", fake_root), patch("pathlib.Path.cwd", return_value=fake_root):
                adapter = OneGzusAdapter()
                assert adapter.api_dir == api_dir.resolve()
                out = adapter.invoke(case, run_id="test-run")
                assert out.status == "ok", out.meta
                assert out.answer == "mock-ok"
                assert adapter.model == "mock-gzus"

        # 显式不存在的 api_dir 必须返回 blocked
        missing = OneGzusAdapter(api_dir=tmp / "missing" / "services" / "api", record=False)
        out_missing = missing.invoke(case, run_id="test-run")
        assert out_missing.status == "blocked", out_missing

        # ONEGZUS_API_DIR 优先
        with patch.dict(os.environ, {"ONEGZUS_API_DIR": str(api_dir)}):
            explicit = OneGzusAdapter(record=False)
            assert explicit.api_dir == api_dir


def test_reproduce_offline_script() -> None:
    with tempfile.TemporaryDirectory() as raw:
        out_dir = Path(raw) / "repro"
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "reproduce_offline.py"),
                "--skip-onegzus",
                "--out",
                str(out_dir),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"reproduce_offline 失败：\n{proc.stdout}\n{proc.stderr}"
        summary_path = out_dir / "repro-summary.json"
        assert summary_path.is_file()
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        suites = {s["suite"]: s for s in data["suites"]}
        assert set(suites) == {"seed", "library", "multiturn", "dsh"}, suites
        for s in suites.values():
            assert s["report"] and Path(s["report"]).is_file(), s


def main() -> int:
    test_resolve_api_dir_layouts()
    test_adapter_fallback_and_blocked()
    test_reproduce_offline_script()
    print("通过：OneGzusAdapter 提交包路径回退、Python 回放回退、缺省拦截及一键离线复现脚本均正确")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())