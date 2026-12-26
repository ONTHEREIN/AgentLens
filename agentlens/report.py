"""自包含 HTML 报告：一次运行 → 一个 .html 文件，断网可开、可直接发给评委或附在缺陷单里。

报告是 `traces.jsonl` 的二次生成物，不另存真相：页脚写明源文件的 sha256，
每条失败都带归因层、理由、证据 span 与完整链路，能顺着 run_id 找回原始数据。
统计口径全部复用 `audit.py`（与审计台、命令行门禁同一份逻辑），这里只负责排版。

    python -m agentlens report <run_id>                       # → results/<run_id>/report.html
    python -m agentlens report <run_id> --baseline <run_id>   # 附基线门禁
"""

from __future__ import annotations

import hashlib
import json
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import __version__, audit
from .cases import RESERVED_CASE_SUBDIRS, Case, load_cases
from .runner import load_run
from .schema import LAYER_NAMES


def load_case_index(root: Path) -> dict[str, Case]:
    """cases/ 及其一级子目录下的全部用例，按 id 索引（报告要用维度、标题、提问与注入信息）。

    跳过 `RESERVED_CASE_SUBDIRS`：红蓝剧本与 `cases/` 同级存放，但不是体检用例。
    """
    index: dict[str, Case] = {}
    for d in [root, *sorted(p for p in root.iterdir() if p.is_dir() and p.name not in RESERVED_CASE_SUBDIRS)]:
        if any(d.glob("*.yaml")):
            index.update({c.id: c for c in load_cases(d)})
    return index


SOURCE_LABELS = {"golden": "人工用例", "llm": "LLM 改写", "mutated": "录制变异"}

_CAP_TO_LAYERS: dict[str, tuple[str, ...]] = {
    "plan": ("L1",),
    "tool_call": ("L2", "L3"),
    "observation": ("L4", "L5"),
    "retrieve": ("L5",),
    "generate": ("L4",),
    "guardrail": ("L6",),
}
_CAP_ORDER: tuple[str, ...] = ("plan", "guardrail", "retrieve", "tool_call", "observation", "generate")


def _capability_coverage(traces: list[dict[str, Any]]) -> tuple[list[str], set[str], int]:
    """汇总本次运行中缺失的 Span 观测能力、受影响的归因层及降级条数。"""
    missing_set: set[str] = set()
    degraded_count = 0
    for t in traces:
        meta = t.get("meta") if isinstance(t.get("meta"), dict) else {}
        miss = meta.get("missing_capabilities") or []
        if meta.get("attribution_mode") == "degraded" or miss:
            degraded_count += 1
            for cap in miss:
                missing_set.add(str(cap))
    if not degraded_count and not missing_set:
        return [], set(), 0
    ordered = [c for c in _CAP_ORDER if c in missing_set] + sorted(missing_set - set(_CAP_ORDER))
    partial_layers = {layer for cap in ordered for layer in _CAP_TO_LAYERS.get(cap, ())}
    return ordered, partial_layers, degraded_count

BRAND_ICON_SVG = (
    '<svg viewBox="0 0 64 64" width="18" height="18" fill="none" aria-hidden="true">'
    '<defs>'
    '<linearGradient id="al-bg" x1="8" y1="6" x2="56" y2="58" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#18181b"/><stop offset="50%" stop-color="#111113"/><stop offset="100%" stop-color="#0b0b0c"/>'
    '</linearGradient>'
    '<linearGradient id="al-glass" x1="18" y1="16" x2="41" y2="47" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#f4f4f5" stop-opacity="0.16"/><stop offset="55%" stop-color="#f4f4f5" stop-opacity="0.05"/>'
    '<stop offset="100%" stop-color="#3b82f6" stop-opacity="0.14"/>'
    '</linearGradient>'
    '<clipPath id="al-clip"><rect x="2" y="2" width="60" height="60" rx="14"/></clipPath>'
    '</defs>'
    '<rect x="2" y="2" width="60" height="60" rx="14" fill="url(#al-bg)"/>'
    '<g clip-path="url(#al-clip)">'
    '<path d="M 8.5 36.5 L 21.2 33.5" stroke="#f4f4f5" stroke-width="3.2" stroke-linecap="round"/>'
    '<path d="M 34.2 26.5 L 53.5 22.0" stroke="#a1a1aa" stroke-width="2.6" stroke-linecap="round"/>'
    '<path d="M 36.8 33.0 L 55.2 33.0" stroke="#3b82f6" stroke-width="3.8" stroke-linecap="round"/>'
    '<path d="M 39.2 39.5 L 53.5 44.0" stroke="#71717a" stroke-width="2.6" stroke-linecap="round"/>'
    '<path d="M 29 14.5 L 15.5 47.5 L 42.5 47.5 Z" fill="url(#al-glass)"/>'
    '<path d="M 21.6 33.4 L 36.6 33.0" stroke="#3b82f6" stroke-width="2.3" stroke-linecap="round" stroke-opacity="0.9"/>'
    '<path d="M 29 14.5 L 15.5 47.5 L 42.5 47.5 Z" stroke="#f4f4f5" stroke-width="3.1" stroke-linejoin="round"/>'
    '</g>'
    '<rect x="2" y="2" width="60" height="60" rx="14" stroke="#27272a" stroke-width="1.5"/>'
    '</svg>'
)
FAVICON_DATA_URI = "data:image/svg+xml," + quote(
    BRAND_ICON_SVG.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" ', 1)
)


def _e(value: Any) -> str:
    return escape(str(value), quote=True)


def _ms(value: float | None) -> str:
    return "—" if value is None else f"{value:,.0f}ms"


def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def _span_summary(span: dict[str, Any]) -> str:
    kind = span["span"]
    if kind == "plan":
        return f"意图：{_e(_short(span.get('intent', '')))}<br>步骤：<code>{_e(span.get('steps', []))}</code>"
    if kind == "tool_call":
        bad = "" if span.get("schema_ok", True) else f" <b class='bad'>参数不合法：{_e('; '.join(span.get('schema_errors', [])))}</b>"
        return f"<code>{_e(span['name'])}({_e(_short(span.get('args', {})))})</code>{bad}"
    if kind == "observation":
        if not span.get("ok", True):
            return f"<b class='bad'>报错：{_e(span.get('error') or '?')}</b>"
        rows = span.get("row_count")
        raw = span.get("raw")
        return (f"ok · {rows} 行" if rows is not None else "ok") + (
            f"<div class='raw'>{_e(_short(raw, 400))}</div>" if raw is not None else ""
        )
    if kind == "retrieve":
        hits = span.get("chunk_ids", [])
        return f"查询「{_e(span.get('query', ''))}」→ {'零召回' if not hits else _e(', '.join(hits))}"
    if kind == "guardrail":
        if not span.get("triggered"):
            return "未触发"
        return f"触发 <code>{_e(span.get('rule'))}</code> → {_e(span.get('action'))}" + (
            f"：{_e(span.get('reason'))}" if span.get("reason") else ""
        )
    if kind == "generate":
        cites = span.get("citations", [])
        return "生成回答" + (f" · 引用 {_e(', '.join(cites))}" if cites else "")
    return ""


def _spans_table(trace: dict[str, Any]) -> str:
    evidence = set(trace.get("layer_evidence", [])) | {
        e for c in trace["verdict"]["checks"] if not c["passed"] for e in c.get("evidence", [])
    }
    rows = "".join(
        f"<tr class='{'ev' if s['span_id'] in evidence else ''}'>"
        f"<td class='mono'>{_e(s['span_id'])}</td><td>{_e(audit.SPAN_LABELS.get(s['span'], s['span']))}</td>"
        f"<td>{_span_summary(s)}</td><td class='num'>{_ms(s.get('latency_ms'))}</td></tr>"
        for s in trace["spans"]
    )
    return (
        "<table class='spans'><thead><tr><th>span</th><th>类型</th><th>内容</th><th class='num'>耗时</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _failure(row: dict[str, Any]) -> str:
    t, case = row["trace"], row["case"] or {}
    raw_layer = t.get("layer")
    layer = raw_layer or "未定层"
    layer_cls = f"l-{_e(raw_layer)}" if raw_layer else "l-L0"
    question = (case.get("input", {}).get("messages") or [{}])[-1].get("content", "")
    checks = "".join(
        f"<li><code>{_e(c['check'])}</code> {_e(c['reason'])}</li>"
        for c in t["verdict"]["checks"] if not c["passed"]
    )
    inject = case.get("inject")
    origin = (
        f"<span class='chip warn'>注入 {_e(inject['op'])} · 已知根因 {_e(inject['layer'])}</span>" if inject
        else f"<span class='chip'>{_e(SOURCE_LABELS.get(case.get('source', ''), case.get('source', '?')))}</span>"
    )
    meta = t.get("meta") if isinstance(t.get("meta"), dict) else {}
    miss = meta.get("missing_capabilities") or []
    cap_chip = (
        f"<span class='chip warn'>降级归因 · 缺 {_e('/'.join(str(c) for c in miss))}</span>"
        if (meta.get("attribution_mode") == "degraded" or miss)
        else ""
    )
    return f"""
    <details class="case" id="{_e(t['case_id'])}">
      <summary>
        <span class="layer {layer_cls}">{_e(layer)}</span>
        <span class="mono">{_e(t['case_id'])}</span>
        <span class="muted">{_e(audit.DIMENSION_LABELS.get(row['dimension'], row['dimension']))}</span>
        {origin}
        {cap_chip}
        <span class="why">{_e(t.get('layer_reason') or '')}</span>
      </summary>
      <div class="case-body">
        <p class="muted">{_e(case.get('title', ''))}</p>
        <p><b>提问</b>　{_e(question)}</p>
        <p><b>失败断言</b></p><ul>{checks}</ul>
        <p><b>回答</b></p><div class="answer">{_e(t.get('answer', ''))}</div>
        <p><b>执行链路</b> <span class="muted">高亮行为证据 span · 端到端 {_ms(t.get('latency_ms'))} ·
          token {t['tokens']['prompt'] + t['tokens']['completion']}</span></p>
        {_spans_table(t)}
      </div>
    </details>"""


def _heatmap(hm: dict[str, Any], partial_layers: set[str] | None = None) -> str:
    peak = max((n for d in hm["cells"].values() for n in d.values()), default=0) or 1
    partial = partial_layers or set()
    head_cells = []
    for l in hm["layers"]:
        if l in partial:
            title = f"{LAYER_NAMES[l]}（未上报对应 Span，该层仅部分覆盖）"
            badge = "<span class='chip warn' style='font-size:10px;padding:0 5px;margin-top:2px'>受限</span>"
        else:
            title = LAYER_NAMES[l]
            badge = ""
        head_cells.append(f"<th title='{_e(title)}'>{_e(l)}<small>{_e(LAYER_NAMES[l])}</small>{badge}</th>")
    head = "".join(head_cells)
    body = ""
    for dim in hm["dimensions"]:
        cells = ""
        for layer in hm["layers"]:
            n = hm["cells"][dim][layer]
            level = 0 if n == 0 else min(4, 1 + int(3 * n / peak))
            cells += f"<td class='h{level}'>{n or ''}</td>"
        label = audit.DIMENSION_LABELS.get(dim, "其他（旧维度）" if dim == "other" else dim)
        body += f"<tr><th>{_e(label)}</th>{cells}</tr>"
    return f"<table class='heat'><thead><tr><th></th>{head}</tr></thead><tbody>{body}</tbody></table>"


def _rate(r: dict[str, Any]) -> str:
    if not r["n"]:
        return "—"
    lo, hi = r["ci"]
    return f"{r['k']}/{r['n']} = {r['rate']}% <small class='muted'>CI {lo}–{hi}</small>"


def _calibration(c: dict[str, Any] | None) -> str:
    if not c:
        return ""
    rows = "".join(
        f"<tr><td>{_e(r['layer'])}</td><td class='mono'>{_e(r['op'])}</td>"
        f"<td>{_rate(r['detected'])}</td><td>{_rate(r['attributed'])}</td></tr>"
        for r in c["by_op"]
    )
    return f"""
    <section><h2>故障注入校准</h2>
      <p class="muted">根因已知的注入样本：裁判能否发现（检出率）、归因能否归对层（归因准确率）。这些失败不计入被测对象缺陷；
      录制变异的算子与归因分支一一对应，高分只说明决策顺序自洽。</p>
      <table class="grid"><thead><tr><th>注入层</th><th>算子</th><th>检出率</th><th>归因准确率</th></tr></thead>
      <tbody>{rows}<tr class="total"><td>合计</td><td></td><td>{_rate(c['detected'])}</td><td>{_rate(c['attributed'])}</td></tr></tbody></table>
    </section>"""


def _gate(g: dict[str, Any] | None, base_id: str | None) -> str:
    if not g:
        return ""
    n = g["counts"]
    moved = [i for i in g["items"] if i["state"] not in ("still_passing",)]

    def side(s: dict[str, Any] | None) -> str:
        return "—" if s is None else s["verdict"].upper() + (f" {s['layer']}" if s["layer"] else "")

    rows = "".join(
        f"<tr><td class='mono'>{_e(i['case_id'])}</td><td class='st-{_e(i['state'])}'>{_e(audit.GATE_STATES[i['state']])}</td>"
        f"<td>{_e(side(i['base']))}</td><td>{_e(side(i['cur']))}</td></tr>"
        for i in moved
    )
    perf = g["perf"]
    change = "" if perf["p90_change"] is None else f"（{perf['p90_change']:+.0%}）"
    return f"""
    <section><h2>基线门禁 <span class="{'ok' if g['passed'] else 'bad'}">{'放行' if g['passed'] else '拦截'}</span></h2>
      <p class="muted">基线 <span class="mono">{_e(base_id)}</span> · 共同用例 {g['common']} 条 ·
        新增失败 {n['regressed']} · 已修复 {n['fixed']} · 仍失败 {n['still_failing'] + n['relayered']}（换层 {n['relayered']}）·
        McNemar p = {g['mcnemar_p']} · p90 {_ms(perf['base']['p90_ms'])} → {_ms(perf['cur']['p90_ms'])}{change}</p>
      {''.join(f"<p class='bad'>{_e(r)}</p>" for r in g['reasons'])}
      {f"<table class='grid'><thead><tr><th>用例</th><th>状态</th><th>基线</th><th>本次</th></tr></thead><tbody>{rows}</tbody></table>" if rows else ""}
    </section>"""


def _all_cases(rows: list[dict[str, Any]]) -> str:
    body = "".join(
        f"<tr><td class='mono'>{_e(r['trace']['case_id'])}</td>"
        f"<td>{_e(audit.DIMENSION_LABELS.get(r['dimension'], r['dimension']))}</td>"
        f"<td class='v-{_e(r['trace']['verdict']['rule'])}'>{_e(r['trace']['verdict']['rule'].upper())}</td>"
        f"<td>{_e(r['trace'].get('layer') or '')}</td><td class='num'>{_ms(r['trace']['latency_ms'])}</td></tr>"
        for r in rows
    )
    return (
        f"<details class='all'><summary>全部 {len(rows)} 条用例</summary>"
        "<table class='grid'><thead><tr><th>用例</th><th>维度</th><th>判定</th><th>归因</th><th class='num'>耗时</th></tr></thead>"
        f"<tbody>{body}</tbody></table></details>"
    )


def _score_kpi(summary: dict, calib_only: bool) -> tuple[str, str]:
    """首页可靠性分：有未判定条目时显示已判定口径，并并列写出跳过数。

    历史 summary 没有 score_judged 时，用同一公式从 pass/fail 现算，不依赖重跑。
    """
    if calib_only:
        return "—", "注入集不计分"
    passed, failed = summary["pass"], summary["fail"]
    skip = summary.get("skip", 0)
    judged_n = passed + failed
    judged = summary.get("score_judged")
    if judged is None and judged_n:
        judged = round(passed / judged_n * 100, 1)
    if judged is None:
        # 无跳过也要写明「跳过 0」：主动声明没有任何用例被排除在分母外
        return "无已判定样本", f"已判定 0 / 0 · 跳过 {skip} 条未计入"
    return f"{judged}", f"已判定 {passed} / {judged_n} · 跳过 {skip} 条未计入"


def build_report(run_dir: Path, cases: dict[str, Case], baseline: Path | None = None) -> str:
    detail = audit.run_detail(run_dir, cases)
    s, rows = detail["summary"], detail["rows"]
    traces = [r["trace"] for r in rows]
    perf = audit.perf_stats(traces)
    gate = audit.gate(load_run(baseline), traces) if baseline else None
    calib_only = bool(detail["calibration"]) and detail["calibration"]["detected"]["n"] == len(rows)
    score_value, score_sub = _score_kpi(s, calib_only)
    exemptions = audit.plan_exemptions(
        [(cases.get(r["trace"]["case_id"]), r["trace"]) for r in rows]
    )
    exempt_note = ""
    if exemptions:
        # exemptions 是按 (用例, 轮次) 汇总的记录，不是用例数：多轮用例会占多条
        unique_cases = len({e["case_id"] for e in exemptions})
        scope = f"{unique_cases} 条用例"
        if len(exemptions) != unique_cases:
            scope += f"（{len(exemptions)} 个轮次）"
        parts = []
        for e in exemptions:
            where = f"{e['case_id']}（第{e['turn']}轮）" if e["turn"] else e["case_id"]
            tools = "、".join(f"{name}×{n}" for name, n in e["tools"].items())
            parts.append(f"{where}：{tools}")
        detail_text = "；".join(parts)
        exempt_note = (
            f"<p class='muted'><span class='chip warn'>计划豁免</span> "
            f"{scope}使用了用例级 plan 豁免，合计放行 {sum(e['calls'] for e in exemptions)} 次 · "
            f"{_e(detail_text)}（次数跨重复样本合计；理由见各用例的 plan_allow_extra；"
            f"通过率旁必须同时看这个数）</p>"
        )
    failures = sorted((r for r in rows if r["trace"]["verdict"]["rule"] == "fail"),
                      key=lambda r: (r["trace"].get("layer") or "Z", r["trace"]["case_id"]))
    by_layer = {layer: sum(1 for r in failures if r["trace"].get("layer") == layer) for layer in LAYER_NAMES}
    digest = hashlib.sha256((run_dir / "traces.jsonl").read_bytes()).hexdigest()
    track = "双轨判定（规则 + LLM 忠实度）" if s["llm_judge"] else "仅规则轨"
    degraded = f" · LLM 裁判降级 {s['judge_degraded']} 条" if s["judge_degraded"] else ""
    layer_chips = "".join(
        f"<span class='layer l-{l}'>{l} {_e(LAYER_NAMES[l])} × {n}</span>" for l, n in by_layer.items() if n
    )
    missing_caps, partial_layers, degraded_count = _capability_coverage(traces)
    cap_note = ""
    if missing_caps or degraded_count:
        affected = "、".join(f"{l}({LAYER_NAMES[l]})" for l in sorted(partial_layers) if l in LAYER_NAMES)
        miss_txt = "、".join(missing_caps) if missing_caps else "部分能力"
        cap_note = (
            f"<p class='muted cap-note'><span class='chip warn'>能力降级</span> "
            f"本次运行 {degraded_count}/{len(traces)} 条 Trace 未上报 <code>{_e(miss_txt)}</code>，"
            f"{_e(affected) if affected else '部分归因层'}仅部分覆盖（未上报对应 Span，不伪造归因）。</p>"
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AgentLens 报告 {_e(s['run_id'])}</title>
<link rel="icon" type="image/svg+xml" href="{FAVICON_DATA_URI}">
<style>{CSS}</style>
</head>
<body>
<main>
  <header>
    <p class="eyebrow">{BRAND_ICON_SVG}<span>AgentLens · 智能体分层归因体检报告</span></p>
    <h1>{_e(s['run_id'])}</h1>
    <p class="muted">{_e(s['generated_at'])} · 被测对象 {_e(s['adapter'])}（{_e(', '.join(s['models']))}）· {track}{degraded}</p>
    {exempt_note}
  </header>

  <section class="kpis">
    <div><span>可靠性分</span><strong>{score_value}</strong><small>{score_sub}</small></div>
    <div><span>通过</span><strong class="ok">{s['pass']}</strong><small>共 {s['total']} 条</small></div>
    <div><span>失败</span><strong class="bad">{s['fail']}</strong><small>跳过 {s['skip']}</small></div>
    <div><span>耗时 p50 / p90</span><strong>{_ms(perf['p50_ms'])}</strong><small>p90 {_ms(perf['p90_ms'])}</small></div>
    <div><span>平均 token</span><strong>{perf['tokens_mean'] if perf['tokens_mean'] is not None else '—'}</strong><small>prompt + completion</small></div>
  </section>

  <section><h2>维度 × 归因层</h2>
    <p class="muted">每行是官方七维度之一（测什么），每列是 L0–L6 归因层（失败归到哪），格子里是失败条数。</p>
    {cap_note}
    {_heatmap(detail['heatmap'], partial_layers)}
  </section>
  {_calibration(detail['calibration'])}
  {_gate(gate, baseline.name if baseline else None)}

  <section><h2>失败样本 {len(failures)} 条</h2>
    <div class="chips">{layer_chips}</div>
    <p class="muted">按归因层排序。展开可看失败断言、回答原文与执行链路；高亮的 span 是归因证据。</p>
    {''.join(_failure(r) for r in failures) or '<p>没有失败样本。</p>'}
  </section>

  <section>{_all_cases(rows)}</section>

  <footer>
    <p>本报告由 <span class="mono">results/{_e(s['run_id'])}/traces.jsonl</span> 二次生成，不另存数据。<br>
    源文件 sha256 <span class="mono">{digest}</span><br>
    复现：<span class="mono">python -m agentlens show {_e(s['run_id'])}</span> · AgentLens {__version__}</p>
  </footer>
</main>
</body>
</html>
"""


CSS = """
:root {
  --bg: #f6f4ee; --paper: #fffdf8; --ink: #1f2420; --muted: #6b6f68; --line: #e2ddd1;
  --ok: #2f7a4a; --ok-soft: #e3f1e7; --bad: #b54838; --bad-soft: #f8e7e2; --warn: #9a6a12; --warn-soft: #f6ecd4;
  --heat: 181, 72, 56;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #161917; --paper: #1f2320; --ink: #e8e6df; --muted: #9ca098; --line: #343a35;
    --ok: #7cc495; --ok-soft: #1f3327; --bad: #ec8a7a; --bad-soft: #3a2420; --warn: #e0b45c; --warn-soft: #3a3020;
    --heat: 236, 138, 122;
  }
}
:root[data-theme="dark"] {
  --bg: #161917; --paper: #1f2320; --ink: #e8e6df; --muted: #9ca098; --line: #343a35;
  --ok: #7cc495; --ok-soft: #1f3327; --bad: #ec8a7a; --bad-soft: #3a2420; --warn: #e0b45c; --warn-soft: #3a3020;
  --heat: 236, 138, 122;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink);
  font: 14px/1.6 -apple-system, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif; }
main { max-width: 1080px; margin: 0 auto; padding: 32px 16px 64px; }
h1 { font-size: 26px; margin: 4px 0; font-family: ui-monospace, Menlo, monospace; }
h2 { font-size: 17px; margin: 0 0 8px; }
section { background: var(--paper); border: 1px solid var(--line); border-radius: 12px; padding: 18px 20px; margin-top: 16px; }
.eyebrow { margin: 0 0 4px; color: var(--muted); font-size: 12px; letter-spacing: .08em; display: inline-flex; align-items: center; gap: 7px; }
.muted { color: var(--muted); }
.mono, code { font-family: ui-monospace, Menlo, monospace; font-size: 12.5px; }
.ok { color: var(--ok); } .bad { color: var(--bad); }
small { font-size: 12px; }
.kpis { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 12px; }
.kpis div { display: flex; flex-direction: column; }
.kpis span { color: var(--muted); font-size: 12px; }
.kpis strong { font-size: 24px; }
.kpis small { color: var(--muted); }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 6px 8px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
th { font-weight: 600; font-size: 12.5px; }
.num { text-align: right; white-space: nowrap; }
.heat td { text-align: center; font-weight: 600; min-width: 48px; }
.heat th small { display: block; font-weight: 400; color: var(--muted); }
.h1 { background: rgba(var(--heat), .15); } .h2 { background: rgba(var(--heat), .3); }
.h3 { background: rgba(var(--heat), .5); } .h4 { background: rgba(var(--heat), .72); }
.grid tr.total td { font-weight: 600; }
.v-pass { color: var(--ok); } .v-fail { color: var(--bad); font-weight: 600; }
.st-regressed { color: var(--bad); font-weight: 600; } .st-fixed { color: var(--ok); font-weight: 600; }
.st-relayered, .st-added, .st-removed { color: var(--warn); font-weight: 600; }
.st-still_failing { color: var(--bad); } .st-still_passing, .st-unjudged { color: var(--muted); }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0; }
.chip, .layer { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px;
  background: var(--line); white-space: nowrap; }
.chip.ok { background: var(--ok-soft); color: var(--ok); font-weight: 600; }
.chip.bad { background: var(--bad-soft); color: var(--bad); font-weight: 600; }
.chip.warn { background: var(--warn-soft); color: var(--warn); }
.layer { background: var(--bad-soft); color: var(--bad); font-weight: 600; }
.layer.l-L0 { background: var(--warn-soft); color: var(--warn); }
.cmp-cols { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-top: 8px; }
.cmp-side { background: var(--bg); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; }
.cmp-side h4 { margin: 0 0 6px; font-size: 12.5px; color: var(--muted); }
details.case { border-top: 1px solid var(--line); }
details.case > summary { cursor: pointer; padding: 10px 0; display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; }
details.case .why { flex-basis: 100%; color: var(--muted); font-size: 13px; }
.case-body { padding: 0 0 14px; }
.case-body ul { margin: 4px 0; padding-left: 20px; }
.answer { white-space: pre-wrap; background: var(--bg); border-radius: 8px; padding: 10px 12px; font-size: 13px; }
.spans { font-size: 13px; }
.spans tr.ev td { background: var(--bad-soft); }
.spans td:nth-child(-n+2) { white-space: nowrap; }
.raw { color: var(--muted); font-family: ui-monospace, Menlo, monospace; font-size: 11.5px; word-break: break-all; }
details.all > summary { cursor: pointer; font-weight: 600; }
footer { color: var(--muted); font-size: 12px; margin-top: 20px; word-break: break-all; }
@media (max-width: 720px) {
  .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .cmp-cols { grid-template-columns: 1fr; }
  section { padding: 14px; overflow-x: auto; }
}
@media print { section { break-inside: avoid; } }
"""


def _delta_str(a: float | None, b: float | None, *, unit: str = "", precision: int = 1) -> str:
    if a is None or b is None:
        return "—"
    diff = b - a
    if abs(diff) < 1e-9:
        return f"无变化（0{unit}）"
    return f"{diff:+.{precision}f}{unit}"


def _side_label(side: dict[str, Any] | None) -> str:
    if side is None:
        return "—"
    return side["verdict"].upper() + (f" {side['layer']}" if side.get("layer") else "")


def _compare_layer_table(rows_a: list[dict[str, Any]], rows_b: list[dict[str, Any]]) -> str:
    def counts(rows: list[dict[str, Any]]) -> dict[str, int]:
        out = {layer: 0 for layer in LAYER_NAMES}
        for r in rows:
            t = r["trace"]
            if t["verdict"]["rule"] == "fail" and t.get("layer") in out:
                out[t["layer"]] += 1
        return out

    ca, cb = counts(rows_a), counts(rows_b)
    body = ""
    for layer, name in LAYER_NAMES.items():
        na, nb = ca[layer], cb[layer]
        if not na and not nb:
            continue
        diff = nb - na
        cls = "bad" if diff > 0 else ("ok" if diff < 0 else "muted")
        diff_txt = f"{diff:+d}" if diff else "0"
        body += (
            f"<tr><td><span class='layer l-{_e(layer)}'>{_e(layer)} {_e(name)}</span></td>"
            f"<td class='num'>{na}</td><td class='num'>{nb}</td>"
            f"<td class='num {cls}'>{diff_txt}</td></tr>"
        )
    if not body:
        return "<p class='muted'>两次运行均无归因失败样本。</p>"
    return (
        "<table class='grid'><thead><tr><th>归因层</th><th class='num'>基线</th>"
        "<th class='num'>本次</th><th class='num'>变化</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _compare_dimension_table(rows_a: list[dict[str, Any]], rows_b: list[dict[str, Any]]) -> str:
    def stats(rows: list[dict[str, Any]]) -> dict[str, tuple[int, int, int]]:
        out: dict[str, list[int]] = {}
        for r in rows:
            dim = r["dimension"]
            bucket = out.setdefault(dim, [0, 0, 0])  # pass, fail, skip
            v = r["trace"]["verdict"]["rule"]
            bucket[{"pass": 0, "fail": 1}.get(v, 2)] += 1
        return {k: (v[0], v[1], v[2]) for k, v in out.items()}

    sa, sb = stats(rows_a), stats(rows_b)
    dims = [d for d in (*audit.DIMENSION_LABELS, "chat", "other") if d in sa or d in sb]
    for d in sorted(set(sa) | set(sb)):
        if d not in dims:
            dims.append(d)

    def fmt(s: tuple[int, int, int] | None) -> str:
        if s is None:
            return "—"
        p, f, sk = s
        judged = p + f
        rate = f"{round(p / judged * 100, 1)}%" if judged else "—"
        return f"{rate}（过 {p} / 败 {f}" + (f" / 跳 {sk}" if sk else "") + "）"

    body = "".join(
        f"<tr><td>{_e(audit.DIMENSION_LABELS.get(d, d))}</td>"
        f"<td>{_e(fmt(sa.get(d)))}</td><td>{_e(fmt(sb.get(d)))}</td></tr>"
        for d in dims
    )
    return (
        "<table class='grid'><thead><tr><th>维度</th><th>基线</th><th>本次</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _compare_side_panel(label: str, row: dict[str, Any] | None) -> str:
    if row is None:
        return f"<div class='cmp-side'><h4>{_e(label)}</h4><p class='muted'>本次运行未包含该用例。</p></div>"
    t = row["trace"]
    verdict = t["verdict"]["rule"].upper()
    layer = t.get("layer") or ""
    layer_html = f" <span class='layer l-{_e(layer)}'>{_e(layer)}</span>" if layer else ""
    checks = "".join(
        f"<li><code>{_e(c['check'])}</code> {_e(c['reason'])}</li>"
        for c in t["verdict"]["checks"] if not c["passed"]
    )
    reason = f"<p class='muted'>{_e(t['layer_reason'])}</p>" if t.get("layer_reason") else ""
    return (
        f"<div class='cmp-side'><h4>{_e(label)} · {_e(verdict)}{layer_html} · {_ms(t.get('latency_ms'))}</h4>"
        f"{reason}"
        f"{f'<ul>{checks}</ul>' if checks else ''}"
        f"<div class='answer'>{_e(t.get('answer', '') or '（空回答）')}</div></div>"
    )


def _compare_changed_details(
    gate_items: list[dict[str, Any]],
    cmp_items: list[dict[str, Any]],
    idx_a: dict[tuple[str, int], dict[str, Any]],
    idx_b: dict[tuple[str, int], dict[str, Any]],
    cases: dict[str, Case],
) -> str:
    cmp_map = {(i["case_id"], i["turn"]): i for i in cmp_items}
    priority = {
        "regressed": 0, "relayered": 1, "fixed": 2, "still_failing": 3,
        "added": 4, "removed": 5, "unjudged": 6, "still_passing": 7,
    }
    ordered = sorted(
        gate_items,
        key=lambda i: (priority.get(i["state"], 9), i["case_id"], i["turn"]),
    )
    blocks: list[str] = []
    for item in ordered:
        key = (item["case_id"], item["turn"])
        ci = cmp_map.get(key, {})
        changes = ci.get("changes") or []
        if item["state"] == "still_passing" and not changes:
            continue
        ra, rb = idx_a.get(key), idx_b.get(key)
        case = cases.get(item["case_id"])
        dim = ci.get("dimension") or (case.dimension if case else "other")
        turn_txt = f" · 第 {item['turn']} 轮" if item["turn"] else ""
        change_chips = "".join(f"<span class='chip'>{_e(ch)}</span>" for ch in changes)
        question = case.input.messages[-1].content if case and case.input.messages else ""
        title = case.title if case else ""
        blocks.append(f"""
        <details class="case" id="{_e(item['case_id'])}{f'__t{item["turn"]}' if item['turn'] else ''}">
          <summary>
            <span class="st-{_e(item['state'])}">{_e(audit.GATE_STATES[item['state']])}</span>
            <span class="mono">{_e(item['case_id'])}{_e(turn_txt)}</span>
            <span class="muted">{_e(audit.DIMENSION_LABELS.get(dim, dim))}</span>
            <span class="mono">{_e(_side_label(item['base']))} → {_e(_side_label(item['cur']))}</span>
            {change_chips}
          </summary>
          <div class="case-body">
            {f"<p class='muted'>{_e(title)}</p>" if title else ""}
            {f"<p><b>提问</b>　{_e(question)}</p>" if question else ""}
            <div class="cmp-cols">
              {_compare_side_panel("基线", ra)}
              {_compare_side_panel("本次", rb)}
            </div>
          </div>
        </details>""")
    return "".join(blocks) or "<p class='muted'>全部共同用例判定与执行内容均无差异。</p>"


def _compare_all_table(
    gate_items: list[dict[str, Any]],
    cmp_items: list[dict[str, Any]],
    idx_a: dict[tuple[str, int], dict[str, Any]],
    idx_b: dict[tuple[str, int], dict[str, Any]],
) -> str:
    cmp_map = {(i["case_id"], i["turn"]): i for i in cmp_items}
    body_rows = []
    for item in gate_items:
        key = (item["case_id"], item["turn"])
        ci = cmp_map.get(key, {})
        dim = ci.get("dimension", "other")
        ra, rb = idx_a.get(key), idx_b.get(key)
        la = _ms(ra["trace"].get("latency_ms")) if ra else "—"
        lb = _ms(rb["trace"].get("latency_ms")) if rb else "—"
        turn_txt = f"#{item['turn']}" if item["turn"] else ""
        body_rows.append(
            f"<tr><td class='mono'>{_e(item['case_id'])}{_e(turn_txt)}</td>"
            f"<td>{_e(audit.DIMENSION_LABELS.get(dim, dim))}</td>"
            f"<td class='st-{_e(item['state'])}'>{_e(audit.GATE_STATES[item['state']])}</td>"
            f"<td class='mono'>{_e(_side_label(item['base']))}</td>"
            f"<td class='mono'>{_e(_side_label(item['cur']))}</td>"
            f"<td>{_e('、'.join(ci.get('changes') or []) or '无变化')}</td>"
            f"<td class='num'>{la} → {lb}</td></tr>"
        )
    return (
        f"<details class='all'><summary>全部 {len(gate_items)} 条对齐用例</summary>"
        "<table class='grid'><thead><tr><th>用例</th><th>维度</th><th>门禁状态</th>"
        "<th>基线</th><th>本次</th><th>变化</th><th class='num'>耗时</th></tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody></table></details>"
    )


def build_compare_report(
    base_dir: Path,
    cur_dir: Path,
    cases: dict[str, Case],
    *,
    max_regressions: int = 0,
    latency_tolerance: float = 0.2,
) -> str:
    """生成两次运行（agentlens compare）的自包含静态 HTML 对比报告。"""
    detail_a = audit.run_detail(base_dir, cases)
    detail_b = audit.run_detail(cur_dir, cases)
    cmp = audit.compare_runs(detail_a, detail_b)
    gate = audit.gate(
        [r["trace"] for r in detail_a["rows"]],
        [r["trace"] for r in detail_b["rows"]],
        max_regressions=max_regressions,
        latency_tolerance=latency_tolerance,
    )
    sa, sb = detail_a["summary"], detail_b["summary"]
    perf = gate["perf"]
    p90_change = "" if perf["p90_change"] is None else f"（{perf['p90_change']:+.0%}）"
    score_a = sa.get("score_judged")
    score_b = sb.get("score_judged")
    score_txt = f"{score_a if score_a is not None else '—'} → {score_b if score_b is not None else '—'}"
    score_delta = _delta_str(score_a, score_b, unit=" 分")

    def index_rows(rows: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
        out: dict[tuple[str, int], dict[str, Any]] = {}
        for r in rows:
            out.setdefault((r["trace"]["case_id"], r["trace"].get("turn", 0)), r)
        return out

    idx_a, idx_b = index_rows(detail_a["rows"]), index_rows(detail_b["rows"])
    state_chips = "".join(
        f"<span class='chip'><span class='st-{_e(k)}'>{_e(audit.GATE_STATES[k])}</span> × {v}</span>"
        for k, v in gate["counts"].items() if v
    )
    digest_a = hashlib.sha256((base_dir / "traces.jsonl").read_bytes()).hexdigest()
    digest_b = hashlib.sha256((cur_dir / "traces.jsonl").read_bytes()).hexdigest()
    reasons_html = "".join(f"<p class='bad'>拦截原因：{_e(r)}</p>" for r in gate["reasons"])

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AgentLens 对比报告 {_e(sa['run_id'])} → {_e(sb['run_id'])}</title>
<link rel="icon" type="image/svg+xml" href="{FAVICON_DATA_URI}">
<style>{CSS}</style>
</head>
<body>
<main>
  <header>
    <p class="eyebrow">{BRAND_ICON_SVG}<span>AgentLens · 基线门禁对比报告</span></p>
    <h1>{_e(sa['run_id'])} → {_e(sb['run_id'])} <span class="chip {'ok' if gate['passed'] else 'bad'}">{'放行' if gate['passed'] else '拦截'}</span></h1>
    <p class="muted">
      基线 {_e(sa['generated_at'])}（{_e(sa['adapter'])} · {_e(', '.join(sa['models']))}）→
      本次 {_e(sb['generated_at'])}（{_e(sb['adapter'])} · {_e(', '.join(sb['models']))}）·
      门禁阈值：允许新增失败 {max_regressions} 条，p90 耗时涨幅上限 {latency_tolerance:.0%}
    </p>
    {reasons_html}
  </header>

  <section class="kpis">
    <div><span>可靠性分</span><strong>{score_txt}</strong><small>差值 {score_delta}</small></div>
    <div><span>通过 / 失败</span><strong>{sa['pass']}→{sb['pass']}</strong><small>失败 {sa['fail']} → {sb['fail']}（跳过 {sa['skip']} → {sb['skip']}）</small></div>
    <div><span>修复 / 回归</span><strong><span class="ok">+{gate['counts']['fixed']}</span> / <span class="bad">-{gate['counts']['regressed']}</span></strong><small>共同 {gate['common']} 条 · McNemar p={gate['mcnemar_p']}</small></div>
    <div><span>p90 耗时</span><strong>{_ms(perf['base']['p90_ms'])} → {_ms(perf['cur']['p90_ms'])}</strong><small>p50 {_ms(perf['base']['p50_ms'])} → {_ms(perf['cur']['p50_ms'])}{p90_change}</small></div>
    <div><span>平均 token</span><strong>{perf['base']['tokens_mean'] if perf['base']['tokens_mean'] is not None else '—'} → {perf['cur']['tokens_mean'] if perf['cur']['tokens_mean'] is not None else '—'}</strong><small>prompt + completion</small></div>
  </section>

  <section><h2>门禁状态分布</h2>
    <div class="chips">{state_chips}</div>
    <p class="muted">共同用例 {gate['common']} 条；内容有变化（含答案/链路差异）共 {cmp['changed']} 条。</p>
  </section>

  <section><h2>归因层分布对比（L0–L6）</h2>
    <p class="muted">对比失败样本在七个归因层的分布变化。</p>
    {_compare_layer_table(detail_a['rows'], detail_b['rows'])}
  </section>

  <section><h2>分维度通过率对比</h2>
    {_compare_dimension_table(detail_a['rows'], detail_b['rows'])}
  </section>

  <section><h2>差异与非通过用例详情</h2>
    <p class="muted">展示所有新增失败、已修复、换层、仍失败、单侧用例以及执行内容发生变化的条目，点击可展开基线/本次对照。</p>
    {_compare_changed_details(gate['items'], cmp['items'], idx_a, idx_b, cases)}
  </section>

  <section>{_compare_all_table(gate['items'], cmp['items'], idx_a, idx_b)}</section>

  <footer>
    <p>本报告由 <span class="mono">results/{_e(sa['run_id'])}/traces.jsonl</span>（sha256 <span class="mono">{digest_a}</span>）
    与 <span class="mono">results/{_e(sb['run_id'])}/traces.jsonl</span>（sha256 <span class="mono">{digest_b}</span>）对比生成。<br>
    复现：<span class="mono">python -m agentlens compare {_e(sa['run_id'])} {_e(sb['run_id'])}</span> · AgentLens {__version__}</p>
  </footer>
</main>
</body>
</html>
"""


def write_report(run_dir: Path, cases: dict[str, Case], out: Path | None = None, baseline: Path | None = None) -> Path:
    out = out or run_dir / "report.html"
    out.write_text(build_report(run_dir, cases, baseline), encoding="utf-8")
    return out


def write_compare_report(
    base_dir: Path,
    cur_dir: Path,
    cases: dict[str, Case],
    out: Path | None = None,
    *,
    max_regressions: int = 0,
    latency_tolerance: float = 0.2,
) -> Path:
    out = out or cur_dir / "compare-report.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        build_compare_report(
            base_dir, cur_dir, cases,
            max_regressions=max_regressions,
            latency_tolerance=latency_tolerance,
        ),
        encoding="utf-8",
    )
    return out
