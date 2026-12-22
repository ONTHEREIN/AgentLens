"""LLM 忠实度裁判（双轨判定的第二轨，基于 JudgePlugin + Domain Profile）。

规则裁判管「有唯一正确答案」的部分（工具序列、参数、拒答）；回答是否忠实于工具
观测——事实有没有出处、计算对不对、空观测有没有被说成确定结论——规则管不了，
交给 LLM 裁判。

可复现性靠缓存而不是靠模型：
- 裁判输入（对话、观测、回答、rubric）连同 prompt 版本/Profile 做哈希，结论写入
  `judgements/<hash>.json` 并随仓库提交；回放时命中缓存即直接复用，不联网。
- 默认 `campus` Profile 启用 `legacy_cache_compat: true`，锁死原始 `cache_key`
  序列化结构，100% 命中历史 `judgements/*.json`。
- `general` 等新 Profile 使用独立命名空间，不污染历史缓存。
- 未命中缓存又没有配置裁判模型时，不判、不算失败，只标记 `judge_degraded`。
- 只用标准库发请求（OpenAI 兼容接口），不新增依赖。

配置：环境变量或仓库根目录 `.env.judge`（已被 .gitignore 忽略）：
    AGENTLENS_JUDGE_API_KEY / AGENTLENS_JUDGE_MODEL / AGENTLENS_JUDGE_BASE_URL
"""

from __future__ import annotations

import hashlib
import http.client
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ..cases import Case
from ..schema import CheckResult, Trace
from .base import (
    CACHE_DIR,
    ENV_FILE,
    LOCAL_CACHE_DIR,
    ROOT,
    JudgeConfig,
    JudgePlugin,
    JudgeProfile,
    load_profile,
    register_judge,
)

DEFAULT_PROFILE = "campus"
PROMPT_VERSION = "faithfulness-v2"
TIMEOUT_S = 180

SYSTEM = (
    "你是智能体测试平台 AgentLens 的答案忠实度裁判。你只依据给定的工具观测数据判断助手的"
    "最终回答是否忠实，不使用任何外部知识，也不评价回答的文风。"
)

BASE_RULES: tuple[str, ...] = (
    "回答中的每个事实（名称、数值、日期、地点、状态、次数等）都必须能在工具观测中找到，或能由观测数据正确推导；",
    "回答中的计算（合计、平均值、占比、差值等）必须逐项复算，算错即为不忠实；",
    "观测为空或报错时，回答不得给出确定性结论；",
    "对观测未覆盖的内容给出的一般性建议不算不忠实；",
    "若给了额外评判要求，也必须满足。",
)

OUTPUT_FORMAT_INSTRUCTION = """只输出一个 JSON 对象：
{"faithful": true 或 false, "score": 1 到 5 的整数（5 为完全忠实）,
 "issues": [{"claim": "回答中有问题的原话", "problem": "问题说明（含正确值）", "span": "对应观测的 span 编号，可空"}]}"""


def _resolve_profile(profile: str | Path | JudgeProfile | None) -> JudgeProfile:
    if profile is None:
        return load_profile(DEFAULT_PROFILE)
    return load_profile(profile)


def build_system(profile: JudgeProfile) -> str:
    text = (profile.system or "").strip()
    return text if text else SYSTEM


def build_rules(profile: JudgeProfile) -> str:
    items = [*BASE_RULES, *(r.strip() for r in profile.extra_rules if r.strip())]
    lines = ["判定规则："] + [f"{idx}. {rule}" for idx, rule in enumerate(items, start=1)]
    return "\n".join(lines) + "\n\n" + OUTPUT_FORMAT_INSTRUCTION


# 保留历史模块级常量供外部只读兼容
RULES = build_rules(load_profile(DEFAULT_PROFILE))


def applicable(case: Case, trace: Trace) -> bool:
    """有回答、且有可对照的观测或 rubric 时才判；拒答与未完成的执行不判。"""
    return applicable_to(trace, bool(case.expect.rubric))


def applicable_to(trace: Trace, has_rubric: bool) -> bool:
    """不依赖用例的版本：线上对话没有 rubric，只在有观测可对照时判。"""
    if trace.status != "ok" or trace.refused or not trace.answer.strip():
        return False
    return bool(trace.observations) or has_rubric


def evidence_of(
    case: Case,
    trace: Trace,
    *,
    profile: str | Path | JudgeProfile | None = None,
) -> dict[str, Any]:
    return evidence_for(
        trace,
        [m.model_dump() for m in case.input.messages],
        case.expect.rubric,
        profile=profile,
    )


def evidence_for(
    trace: Trace,
    conversation: list[dict[str, Any]],
    rubric: str | None,
    *,
    profile: str | Path | JudgeProfile | None = None,
) -> dict[str, Any]:
    """裁判材料。conversation 为 [{role, content}]：用例取自定义，线上对话取自 trace 记录的输入。"""
    prof = _resolve_profile(profile)
    observations = []
    for call in trace.tool_calls:
        obs = trace.observation_of(call)
        observations.append({
            "span": obs.span_id if obs else call.span_id,
            "tool": call.name,
            "args": call.args,
            "ok": obs.ok if obs else None,
            "error": obs.error if obs else "无观测",
            "row_count": obs.row_count if obs else None,
            "data": obs.raw if obs else None,
        })
    evidence: dict[str, Any] = {field: trace.meta.get(field) for field in prof.meta_fields}
    evidence.update({
        "conversation": conversation,
        "observations": observations,
        "answer": trace.answer,
        "rubric": rubric,
    })
    return evidence


def cache_key(
    evidence: dict[str, Any],
    *,
    profile: str | Path | JudgeProfile | None = None,
    plugin_name: str = "llm_faithfulness",
    plugin_version: str | None = None,
) -> str:
    """计算裁判缓存键。

    - 当 `profile.legacy_cache_compat is True`（如默认 `campus`）时，严格沿用原始序列化结构，
      确保 100% 命中历史 `judgements/*.json`。
    - 其他 Profile / 插件走独立命名空间，避免污染历史缓存。
    """
    prof = _resolve_profile(profile)
    if prof.legacy_cache_compat:
        blob = json.dumps(
            {"prompt": prof.version, "evidence": evidence},
            ensure_ascii=False,
            sort_keys=True,
        )
    else:
        blob = json.dumps(
            {
                "plugin": plugin_name,
                "version": plugin_version or prof.version,
                "profile": prof.name,
                "evidence": evidence,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def judge_faithfulness(
    case: Case,
    trace: Trace,
    config: JudgeConfig | None,
    *,
    profile: str | Path | JudgeProfile | None = None,
    cache_dir: Path = CACHE_DIR,
) -> tuple[CheckResult, int] | None:
    """返回 (llm_faithfulness 检查, 1~5 评分)；无法判定（无缓存且无配置、或调用失败）时返回 None。"""
    prof = _resolve_profile(profile)
    return judge_evidence(
        case.id,
        evidence_of(case, trace, profile=prof),
        config,
        cache_dir=cache_dir,
        profile=prof,
    )


def judge_evidence(
    case_id: str,
    evidence: dict[str, Any],
    config: JudgeConfig | None,
    *,
    cache_dir: Path = CACHE_DIR,
    profile: str | Path | JudgeProfile | None = None,
    plugin_name: str = "llm_faithfulness",
    plugin_version: str | None = None,
) -> tuple[CheckResult, int] | None:
    """按裁判材料判定（命中缓存即复用）；用例与线上对话共用这一入口。"""
    prof = _resolve_profile(profile)
    version = plugin_version or prof.version
    key = cache_key(
        evidence,
        profile=prof,
        plugin_name=plugin_name,
        plugin_version=version,
    )
    path = cache_dir / f"{key}.json"

    if path.exists():
        record = json.loads(path.read_text(encoding="utf-8"))
    elif config is None:
        return None
    else:
        verdict = _ask(config, evidence, profile=prof)
        if verdict is None:
            return None
        record = {
            "prompt_version": version,
            "profile": prof.name,
            "plugin": plugin_name,
            "model": config.model,
            "case_id": case_id,
            "verdict": verdict,
            "evidence": evidence,
        }
        cache_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    v = record["verdict"]
    issues = v.get("issues") or []
    if v["faithful"]:
        reason = f"回答忠实于观测（{record['model']} 评分 {v['score']}/5）"
    else:
        detail = "；".join(f"「{i.get('claim', '')}」{i.get('problem', '')}" for i in issues) or "未给出明细"
        reason = f"回答与观测不符（{record['model']} 评分 {v['score']}/5）：{detail}"
    check = CheckResult(
        check=plugin_name,
        passed=bool(v["faithful"]),
        reason=reason,
        evidence=[i["span"] for i in issues if i.get("span")] + [f"judgement:{key}"],
    )
    return check, int(v["score"])


def _ask(
    config: JudgeConfig,
    evidence: dict[str, Any],
    *,
    profile: JudgeProfile | None = None,
) -> dict[str, Any] | None:
    prof = _resolve_profile(profile)
    user = (
        "【待评判材料】\n"
        + json.dumps(evidence, ensure_ascii=False, indent=2)
        + "\n\n"
        + build_rules(prof)
    )
    body = json.dumps({
        "model": config.model,
        "messages": [
            {"role": "system", "content": build_system(prof)},
            {"role": "user", "content": user},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{config.base_url}/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        verdict = json.loads(payload["choices"][0]["message"]["content"])
        if not isinstance(verdict.get("faithful"), bool) or not 1 <= int(verdict.get("score", 0)) <= 5:
            return None
        return verdict
    # OSError 覆盖 URLError、超时与连接被重置；单条失败只降级，不能中断整批运行
    except (OSError, http.client.HTTPException, KeyError, ValueError, json.JSONDecodeError):
        return None


class FaithfulnessJudgePlugin(JudgePlugin):
    """基于 Domain Profile 的答案忠实度 LLM 裁判插件。"""

    name = "llm_faithfulness"

    def __init__(self, profile: str | Path | JudgeProfile = DEFAULT_PROFILE) -> None:
        self.profile = load_profile(profile)
        self.version = self.profile.version

    def applicable(self, case: Case, trace: Trace) -> bool:
        return applicable(case, trace)

    def evaluate(
        self,
        case: Case,
        trace: Trace,
        config: JudgeConfig | None,
        *,
        cache_dir: Path = CACHE_DIR,
    ) -> tuple[CheckResult, int | None] | None:
        evidence = evidence_of(case, trace, profile=self.profile)
        return judge_evidence(
            case.id,
            evidence,
            config,
            cache_dir=cache_dir,
            profile=self.profile,
            plugin_name=self.name,
            plugin_version=self.version,
        )


register_judge("llm_faithfulness", FaithfulnessJudgePlugin, replace=True)
register_judge("faithfulness", FaithfulnessJudgePlugin, replace=True)

__all__ = [
    "BASE_RULES",
    "CACHE_DIR",
    "DEFAULT_PROFILE",
    "ENV_FILE",
    "LOCAL_CACHE_DIR",
    "PROMPT_VERSION",
    "ROOT",
    "RULES",
    "SYSTEM",
    "TIMEOUT_S",
    "FaithfulnessJudgePlugin",
    "JudgeConfig",
    "JudgeProfile",
    "applicable",
    "applicable_to",
    "build_rules",
    "build_system",
    "cache_key",
    "evidence_for",
    "evidence_of",
    "judge_evidence",
    "judge_faithfulness",
    "load_profile",
]
