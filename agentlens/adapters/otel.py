"""OTel / OpenInference 离线回放适配器（Spec §3.2）。

从 `recordings/otel/<suite>/<case_id>.json` 或 `recordings/otel/<case_id>.json`
读取 `agentlens-otel-v1` 录制文件，调用 `agentlens.ingest.otel.translate_otlp()`
生成强类型 `AgentOutput`，无缝接入 `run / compare / report / audit` 管线。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..cases import Case
from ..ingest.otel import OtelIngestError, load_recording, translate_otlp
from ..paths import DATA_DIR
from .base import AgentOutput, BaseAdapter

ROOT = DATA_DIR
DEFAULT_RECORDINGS_DIR = ROOT / "recordings" / "otel"


class OtelAdapter(BaseAdapter):
    name = "otel"
    model = "otel"
    # OTel 外部框架默认不上报显式 plan / guardrail / memory；实际能力以单条录制 meta["capabilities"] 为准
    capabilities: tuple[str, ...] = ("tool_call", "observation", "retrieve", "generate")

    def __init__(
        self,
        recordings_dir: Path | None = None,
        *,
        suite: str | None = None,
        plan_tool: str | None = None,
    ) -> None:
        if recordings_dir is not None:
            self.recordings_dir = Path(recordings_dir)
        elif env_dir := os.environ.get("AGENTLENS_OTEL_RECORDINGS"):
            self.recordings_dir = Path(env_dir)
        else:
            self.recordings_dir = DEFAULT_RECORDINGS_DIR
        self.suite = suite
        self.plan_tool = plan_tool

    def _find_recording(self, case_id: str) -> Path | None:
        if self.suite:
            candidate = self.recordings_dir / self.suite / f"{case_id}.json"
            if candidate.is_file():
                return candidate

        flat = self.recordings_dir / f"{case_id}.json"
        if flat.is_file():
            return flat

        if self.recordings_dir.is_dir():
            nested = sorted(self.recordings_dir.glob(f"*/{case_id}.json"))
            if len(nested) == 1:
                return nested[0]
        return None

    def invoke(self, case: Case, *, run_id: str) -> AgentOutput:  # noqa: ARG002
        rec_path = self._find_recording(case.id)
        if rec_path is None:
            return AgentOutput(
                status="error",
                meta={
                    "error": f"otel recording not found: {case.id} (dir={self.recordings_dir})",
                    "capabilities": list(self.capabilities),
                },
            )

        try:
            recording = load_recording(rec_path)
            rec_caps = recording.get("capabilities")
            out = translate_otlp(
                recording["otlp"],
                plan_tool=self.plan_tool,
                capabilities=rec_caps if isinstance(rec_caps, list) else None,
            )
        except (OSError, json.JSONDecodeError, OtelIngestError, KeyError) as exc:
            return AgentOutput(
                status="error",
                meta={
                    "error": f"otel recording invalid ({rec_path.name}): {exc}",
                    "capabilities": list(self.capabilities),
                },
            )

        rec_model = out.meta.get("model") or recording.get("model")
        if rec_model and rec_model != "unknown":
            self.model = str(rec_model)
            out.meta["model"] = str(rec_model)

        out.meta.setdefault("capabilities", list(self.capabilities))
        out.meta["recording_path"] = str(rec_path)
        return out
