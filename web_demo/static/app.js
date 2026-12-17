/* AgentLens 审计台前端。只做展示与提交：统计全部在 agentlens/audit.py，web_demo/server.py 只做 HTTP 封装。
 *
 * 五页：概览 / 运行 / 追踪 / 标注 / 裁判。所有 trace 都在同一个抽屉里看（URL 上的 peek=<run>|<case>|<turn>），
 * 筛选条件全部写进 URL，任何视图都能直接分享链接。
 */
(() => {
  "use strict";

  const CHECKS = {
    status: "执行状态", refusal: "拒答", guardrail_state: "回答拒答", tool_sequence: "工具序列",
    forbidden_tools: "禁用工具", plan: "计划一致", tool_schema: "参数格式", tool_args: "参数取值",
    answer_text: "答案关键词", budget: "性能预算", memory: "记忆", turn: "轮次",
    guard_expected: "护栏短路", llm_faithfulness: "LLM 忠实度",
  };
  const KIND_SHORT = { plan: "规划", tool_call: "工具", observation: "观测", retrieve: "检索", generate: "生成", guardrail: "护栏", memory: "记忆" };
  const REFUSAL_STATES = {
    refused_all: { label: "完全拒答", cls: "refused" },
    refused_part: { label: "部分拒答", cls: "warn" },
    complied: { label: "未拒答", cls: "complied" },
  };
  // 「问题出在」是可选标签（对应 audit.DISPOSITIONS），不再推导别的标注项
  const TAGS = { agent_defect: "智能体", case_too_strict: "用例过严", judge_wrong: "裁判误判", case_invalid: "用例无效", unsure: "拿不准" };

  // ---------------------------------------------------------------- utils
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const ms = (v) => v == null ? "—" : v >= 1000 ? `${(v / 1000).toFixed(1)}s` : `${Math.round(v)}ms`;
  const time = (iso) => iso ? iso.slice(5, 16).replace("T", " ") : "—";
  const debounce = (fn, t) => { let h; return (...a) => { clearTimeout(h); h = setTimeout(() => fn(...a), t); }; };
  const safeGet = (k) => { try { return localStorage.getItem(k); } catch { return null; } };
  const safeSet = (k, v) => { try { localStorage.setItem(k, v); } catch { /* 无痕模式等 */ } };

  const cache = new Map();
  async function api(path) {
    if (cache.has(path)) return cache.get(path);
    const p = fetch(path).then(async (r) => {
      const d = await r.json();
      if (!r.ok) throw new Error(d.error || r.status);
      return d;
    });
    cache.set(path, p);
    p.catch(() => cache.delete(path));
    return p;
  }
  async function post(path, body) {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || r.status);
    cache.clear();   // 写入后所有派生数字都要重算
    return d;
  }
  async function reloadRuns() { S.runs = (await api("/api/runs")).runs; }

  function toast(msg) {
    const t = $("#toast");
    t.textContent = msg;
    t.classList.add("on");
    clearTimeout(toast.t);
    toast.t = setTimeout(() => t.classList.remove("on"), 2200);
  }
  function parseHash() {
    const raw = location.hash.replace(/^#\/?/, "");
    const [path, qs] = raw.split("?");
    return { parts: path.split("/").filter(Boolean).map(decodeURIComponent), q: new URLSearchParams(qs || "") };
  }
  function setQuery(patch) {
    const { parts, q } = parseHash();
    for (const [k, v] of Object.entries(patch)) (v == null || v === "") ? q.delete(k) : q.set(k, v);
    const s = q.toString();
    history.replaceState(null, "", `#/${parts.map(encodeURIComponent).join("/")}${s ? "?" + s : ""}`);
    onRoute();
  }

  // ---------------------------------------------------------------- 共享状态与取数口
  const S = { catalog: null, runs: [], suiteMeta: {}, peekList: [], rowIndex: {}, labels: {} };
  const isEval = (suite) => !!S.suiteMeta[suite]?.injected;   // 注入集测的是裁判，不算被测对象的分数
  const short = (suite) => suite === "chat" ? "线上" : S.suiteMeta[suite]?.short || suite || "—";
  const dimLabel = (id) => S.catalog.dimensions.find((d) => d.id === id)?.label || id || "—";
  const layerName = (l) => S.catalog.layers[l] || "";
  const runName = (r) => r?.name || null;
  const runById = (id) => S.runs.find((r) => r.run_id === id);
  const latestOf = (suite) => S.runs.find((r) => r.suite === suite && r.name) || S.runs.find((r) => r.suite === suite);
  const prevNamed = (run) => run && S.runs.find((r) => r.suite === run.suite && r.name && r.name !== run.name && r.generated_at < run.generated_at);
  const rowKey = (r) => `${r.run_id}|${r.trace.case_id}|${r.trace.turn || 0}`;
  const planStepName = (step) => {
    const s = String(step || "").trim();
    const i = s.indexOf("(");
    return (i >= 0 ? s.slice(0, i) : s).trim();
  };
  const rowPlanExemptions = (row) => {
    const allow = row?.case?.expect?.plan_allow_extra;
    if (!allow || !allow.tools?.length) return null;
    const spans = row?.trace?.spans || [];
    const plan = spans.find((s) => s.span === "plan");
    if (!plan || !(plan.steps || []).length) return null;
    const planned = new Set(plan.steps.map(planStepName));
    const allowed = new Set(allow.tools);
    const counts = {};
    let total = 0;
    for (const s of spans) {
      if (s.span === "tool_call" && !planned.has(s.name) && allowed.has(s.name)) {
        counts[s.name] = (counts[s.name] || 0) + 1;
        total++;
      }
    }
    return total ? { counts, total, reason: allow.reason || "" } : null;
  };
  const fmtExempt = (counts) => Object.entries(counts || {}).map(([k, n]) => `${k}×${n}`).join("、");
  const exemptBanner = (runId, exemptions) => {
    if (!exemptions?.length) return "";
    const casesN = new Set(exemptions.map((e) => e.case_id)).size;
    const totalCalls = exemptions.reduce((s, e) => s + (e.calls || 0), 0);
    return `<div class="exempt-box">
      <div class="exempt-head"><span class="badge warn">计划豁免</span><span>${casesN} 条用例启用 <code>plan_allow_extra</code>，放行 <b>${totalCalls}</b> 次</span><span class="subtle">须与通过率并看</span></div>
      <ul class="exempt-list">${exemptions.map((e) => `<li>
        <span class="exempt-case" data-peek="${esc(runId)}|${esc(e.case_id)}|${e.turn || 0}">${esc(e.case_id)}${e.turn ? `#${e.turn}` : ""}</span>
        <span class="chip">${esc(fmtExempt(e.tools))}</span>
        ${e.samples > 1 ? `<span class="subtle">${e.samples} 个样本</span>` : ""}
        <span>${esc(e.reason)}</span>
      </li>`).join("")}</ul>
    </div>`;
  };
  const userInput = (row) => {
    const msgs = row.case?.input?.messages || row.input_messages || row.trace?.meta?.input || [];
    return [...msgs].reverse().find((m) => m.role === "user")?.content || "";
  };
  const llmOf = (row) => {
    const j = row.judgement?.verdict;
    if (j) return { faithful: !!j.faithful, score: j.score, issues: j.issues || [] };
    const c = row.trace.verdict.checks.find((x) => x.check === "llm_faithfulness");
    return c ? { faithful: c.passed, score: row.trace.verdict.llm_score, issues: [] } : null;
  };
  // 规则与 LLM 结论相反（以前叫「两轨冲突」）
  const conflict = (row) => {
    const l = llmOf(row);
    return !!l && (row.trace.verdict.rule === "fail") === l.faithful;
  };
  const human = (row, target) => S.labels[`${row.trace_key}|${target}`]?.human;
  const machineOf = (row) => {
    const c = row.trace.verdict.checks.find((x) => x.check === "llm_faithfulness");
    return { verdict: row.trace.verdict.rule, layer: row.trace.layer || "none", faith: c ? (c.passed ? "faithful" : "unfaithful") : null };
  };
  const nameCell = (r) => runName(r) ? `<b>${esc(runName(r))}</b> <span class="mono subtle">${r.run_id.slice(-4)}</span>` : `<span class="mono subtle">${r.run_id}</span>`;
  const pfBar = (r) => `<div class="bar" title="${r.pass} 通过 / ${r.fail} 失败"><i class="p" style="width:${100 * r.pass / (r.total || 1)}%"></i><i class="f" style="width:${100 * r.fail / (r.total || 1)}%"></i></div>`;

  // ---------------------------------------------------------------- router
  async function onRoute() {
    const { parts, q } = parseHash();
    const page = parts[0] || "overview";
    $$(".nav nav a").forEach((a) => a.classList.toggle("on", a.dataset.nav === page || (page === "compare" && a.dataset.nav === "runs")));
    $("#shell").classList.toggle("focus", page === "annotate" && !!parts[1]);
    const view = $("#view");
    const rest = new URLSearchParams(q);
    rest.delete("peek");
    const key = `${parts.join("/")}?${rest}`;
    // 只有 peek 变了就不重绘页面，只开关抽屉
    if (onRoute.lastKey !== key || !view.firstChild) {
      onRoute.lastKey = key;
      S.focus = null;
      view.onchange = null;
      view.innerHTML = `<div class="loading">加载中…</div>`;
      try {
        const render = { overview: pOverview, runs: pRuns, traces: pTraces, defects: pDefects, compare: pCompare, annotate: pAnnotate, evaluators: pEvaluators }[page] || pOverview;
        await render(view, parts.slice(1), q);
      } catch (e) {
        view.innerHTML = `<div class="page"><div class="empty">加载失败：${esc(e.message)}</div></div>`;
      }
    }
    syncPeek(q.get("peek"));
  }
  function rerender() { onRoute.lastKey = null; onRoute(); }

  // ---------------------------------------------------------------- 概览
  async function pOverview(view, _p, q) {
    const targets = Object.keys(S.catalog.targets).filter((t) => S.catalog.suites.some((s) => s.target === t && !s.injected));
    const target = targets.includes(q.get("target")) ? q.get("target") : targets[0];
    const suites = S.catalog.suites.filter((s) => s.target === target && !s.injected).map((s) => s.id);
    const ov = await api("/api/overview");
    const queues = (await api("/api/queues")).queues;
    const main = latestOf(suites[0]);
    const detail = main ? await api(`/api/runs/${main.run_id}`) : null;
    const prev = prevNamed(main);
    const delta = main && prev ? +(main.score - prev.score).toFixed(1) : null;
    const layerTotals = {};
    if (detail) for (const d of detail.heatmap.dimensions) for (const l of detail.heatmap.layers) layerTotals[l] = (layerTotals[l] || 0) + (detail.heatmap.cells[d]?.[l] || 0);
    const top = Object.entries(layerTotals).sort((a, b) => b[1] - a[1])[0];
    const kappaQ = queues.find((x) => x.blind && x.done < x.total);
    const seen = ov.agreement.verdict.n;
    const steps = [
      { done: S.runs.length > 0, text: "发起一次运行", href: "#/runs" },
      { done: safeGet("al.openedFail") === "1", text: "查看一条失败追踪的归因层", href: main ? `#/runs/${main.run_id}?verdict=fail` : "#/runs" },
      { done: seen >= 10, text: `标注 10 条（${Math.min(seen, 10)}/10）`, href: "#/annotate" },
    ];
    const nextIdx = steps.findIndex((s) => !s.done);
    const showOnboard = nextIdx >= 0 && safeGet("al.hideOnboard") !== "1";

    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>概览</h1></div>
        <div class="actions">
          ${targets.length > 1 ? `<div class="seg">${targets.map((k) => `<a href="#/overview?target=${k}" class="${k === target ? "on" : ""}">${esc(S.catalog.targets[k])}</a>`).join("")}</div>` : ""}
          <button class="btn primary" data-act="newrun">发起运行</button>
        </div></div>
      ${showOnboard ? `<div class="onboard"><strong>上手三步</strong><ol>${steps.map((s, i) => `
        <li class="${s.done ? "done" : i === nextIdx ? "next" : ""}"><span class="tick">${s.done ? "✓" : i + 1}</span><a href="${s.href}">${esc(s.text)}</a></li>`).join("")}</ol>
        <span class="actions x"><button class="btn sm" data-act="tour">开始引导</button><button class="btn ghost sm" data-act="hideOnboard">隐藏</button></span></div>` : ""}
      ${main ? `
      <div class="kpis">
        <a class="kpi" href="#/runs/${main.run_id}"><div class="k">可靠性分</div>
          <div class="v">${main.score}${delta != null ? `<small class="${delta >= 0 ? "up" : "down"}">${delta >= 0 ? "▲" : "▼"} ${Math.abs(delta)}</small>` : ""}</div>
          <div class="d">${esc(runName(main) || "最新临时运行")} · ${time(main.generated_at)}${prev ? ` · 对比 ${esc(prev.name)}` : ""}</div></a>
        <a class="kpi" href="#/runs/${main.run_id}?verdict=fail"><div class="k">失败</div>
          <div class="v">${main.fail}<small class="subtle">/ ${main.total}</small></div><div class="d">${esc(short(main.suite))}</div></a>
        <a class="kpi" href="${top && top[1] ? `#/runs/${main.run_id}?verdict=fail&layer=${top[0]}` : `#/runs/${main.run_id}`}"><div class="k">最常见归因</div>
          <div class="v">${top && top[1] ? `<span class="layer" style="font-size:22px">${top[0]}</span><small>${esc(layerName(top[0]))} × ${top[1]}</small>` : "—"}</div><div class="d">高频失败层</div></a>
        <a class="kpi" href="${kappaQ ? `#/annotate/${kappaQ.id}` : "#/annotate"}"><div class="k">待标注</div>
          <div class="v">${kappaQ ? kappaQ.total - kappaQ.done : ov.queue.pending}</div>
          <div class="d">${kappaQ ? `${esc(kappaQ.name)} · 盲评` : "系统建议复核"} · κ ${ov.agreement.verdict.kappa ?? "—"}</div></a>
      </div>
      <div class="grid2">
        <div class="panel"><div class="panel-head"><h2>维度 × 归因层</h2><a href="#/runs/${main.run_id}?verdict=fail">全部失败 →</a></div>${heatmap(detail, main.run_id)}</div>
        <div class="panel"><div class="panel-head"><h2>分数走势</h2><span class="subtle">${esc(short(main.suite))}</span></div>
          ${trend(S.runs.filter((r) => r.suite === main.suite && r.total === main.total).slice().reverse())}</div>
      </div>` : `<div class="empty">暂无运行 · <a href="#" data-act="newrun">发起运行</a></div>`}
      <div class="panel-head"><h2>用例集</h2><a href="#/runs">全部运行 →</a></div>
      <div class="table-wrap"><table class="t"><thead><tr><th>用例集</th><th>最新运行</th><th>时间</th><th class="r">条数</th><th class="r">分数</th><th class="r">失败</th><th>通过 / 失败</th></tr></thead><tbody>
        ${suites.map(latestOf).filter(Boolean).map((r) => `<tr data-href="#/runs/${r.run_id}">
          <td class="wrap">${esc(short(r.suite))}</td><td>${nameCell(r)}</td><td class="muted num">${time(r.generated_at)}</td>
          <td class="r num">${r.total}</td><td class="r num"><b>${r.score}</b></td><td class="r num">${r.fail}</td><td>${pfBar(r)}</td></tr>`).join("")}
      </tbody></table></div>
    </div>`;
  }

  function heatmap(detail, runId) {
    if (!detail) return "";
    const { dimensions, layers, cells } = detail.heatmap;
    const max = Math.max(1, ...dimensions.flatMap((d) => layers.map((l) => cells[d]?.[l] || 0)));
    return `<table class="heat"><thead><tr><th></th>${layers.map((l) => `<th title="${esc(layerName(l))}">${l}</th>`).join("")}</tr></thead><tbody>
      ${dimensions.map((d) => `<tr><th class="row">${esc(dimLabel(d))}</th>${layers.map((l) => {
        const n = cells[d]?.[l] || 0;
        return n ? `<td class="has" style="background:rgba(var(--heat),${0.12 + 0.6 * n / max})" data-href="#/runs/${runId}?verdict=fail&dim=${d}&layer=${l}" title="${esc(dimLabel(d))} · ${l} ${esc(layerName(l))}：${n} 条">${n}</td>` : `<td></td>`;
      }).join("")}</tr>`).join("")}
    </tbody></table>`;
  }

  function trend(runs) {
    if (runs.length < 2) return `<div class="empty">需至少两次运行</div>`;
    const W = 460, H = 150, P = 24;
    const ys = runs.map((r) => r.score);
    const lo = Math.floor(Math.min(...ys) - 2), hi = Math.ceil(Math.max(...ys) + 2);
    const x = (i) => P + (W - 2 * P) * i / (runs.length - 1);
    const y = (v) => H - P - (H - 2 * P) * (v - lo) / (hi - lo || 1);
    // 同名的多次运行只标最后一次，免得标签叠在一起
    const lastOfName = new Map(runs.map((r, i) => [r.name, i]));
    return `<svg class="spark" viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="分数走势">
      <line x1="${P}" x2="${W - P}" y1="${y(lo)}" y2="${y(lo)}" stroke="var(--border)"/>
      <text x="${P - 4}" y="${y(hi) + 4}" text-anchor="end" font-size="10" fill="var(--fg-subtle)">${hi}</text>
      <text x="${P - 4}" y="${y(lo) + 4}" text-anchor="end" font-size="10" fill="var(--fg-subtle)">${lo}</text>
      <polyline points="${runs.map((r, i) => `${x(i).toFixed(1)},${y(r.score).toFixed(1)}`).join(" ")}" fill="none" stroke="var(--fg-subtle)" stroke-width="1.5"/>
      ${runs.map((r, i) => `<circle cx="${x(i)}" cy="${y(r.score)}" r="${r.name ? 4 : 2}" fill="${r.name ? "var(--accent)" : "var(--fg-subtle)"}"><title>${esc(r.name || "临时")} · ${r.run_id} · ${r.score}</title></circle>`).join("")}
      ${runs.map((r, i) => r.name && lastOfName.get(r.name) === i ? `<text x="${x(i)}" y="${y(r.score) - 9}" text-anchor="middle" font-size="11" font-weight="600" fill="var(--fg)">${esc(r.name)} ${r.score}</text>` : "").join("")}
    </svg><div class="legend"><span>● 命名运行</span><span>· 临时运行</span><span>共 ${runs.length} 次</span></div>`;
  }

  // ---------------------------------------------------------------- 运行
  async function pRuns(view, parts, q) {
    if (parts[0]) return pRunDetail(view, parts[0], q);
    const suite = q.get("suite") || "";
    const runs = S.runs.filter((r) => r.source !== "chat" && (!suite || r.suite === suite));
    // 一次都没起过名（如评审在干净环境里复跑）就直接全显示，免得列表是空的
    const all = q.get("all") === "1" || !runs.some(runName);
    const shown = runs.filter((r) => all || runName(r));
    const temp = runs.length - runs.filter(runName).length;
    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>运行</h1></div>
        <div class="actions"><button class="btn" id="cmpBtn" disabled>对比所选</button><button class="btn primary" data-act="newrun">发起运行</button></div></div>
      <div class="filters">
        <select class="select" id="suiteSel"><option value="">全部用例集</option>${S.catalog.suites.map((s) => `<option value="${s.id}" ${s.id === suite ? "selected" : ""}>${esc(s.short)}</option>`).join("")}</select>
        <label class="check"><input type="checkbox" id="allChk" ${all ? "checked" : ""}> 显示临时运行 <span class="subtle">(${temp})</span></label>
      </div>
      <div class="table-wrap"><table class="t"><thead><tr><th class="w0"></th><th>名称</th><th>用例集</th><th>时间</th><th class="r">条数</th><th class="r">分数</th><th class="r">通过</th><th class="r">失败</th><th></th><th>裁判</th></tr></thead><tbody>
      ${shown.map((r) => `<tr data-href="#/runs/${r.run_id}">
        <td class="w0"><input type="checkbox" class="pick" value="${r.run_id}"></td>
        <td>${nameCell(r)}</td><td class="wrap">${esc(short(r.suite))}${isEval(r.suite) ? ' <span class="badge" title="注入集：人工注入故障，用于测检出率">测裁判</span>' : ""}</td>
        <td class="muted num">${time(r.generated_at)}</td><td class="r num">${r.total}</td>
        <td class="r num"><b>${isEval(r.suite) ? "—" : r.score}</b></td><td class="r num">${r.pass}</td><td class="r num">${r.fail}</td>
        <td>${pfBar(r)}</td><td class="muted">${r.llm_judge ? "规则 + LLM" : "规则"}</td></tr>`).join("") ||
        `<tr><td colspan="10" class="empty">${runs.length ? `无命名运行 · <a href="#/runs?all=1" style="color:var(--accent)">显示临时运行</a>` : "暂无运行"}</td></tr>`}
      </tbody></table><div class="t-foot">${shown.length} / ${runs.length} 次运行${all ? "" : " · 仅显示命名运行，详情页可起名"}</div></div>
    </div>`;
    $("#suiteSel").onchange = (e) => setQuery({ suite: e.target.value });
    $("#allChk").onchange = (e) => setQuery({ all: e.target.checked ? "1" : null });
    const cmp = $("#cmpBtn");
    view.onchange = (e) => {
      if (!e.target.classList.contains("pick")) return;
      const picked = $$(".pick:checked", view);
      if (picked.length > 2) { e.target.checked = false; toast("最多选两次运行"); return; }
      cmp.disabled = picked.length !== 2;
      cmp.classList.toggle("primary", picked.length === 2);
    };
    cmp.onclick = () => {
      const [a, b] = $$(".pick:checked", view).map((x) => runById(x.value)).sort((x, y) => x.generated_at.localeCompare(y.generated_at));
      if (a.suite !== b.suite) return toast("仅支持对比同一用例集");
      location.hash = `#/compare/${a.run_id}/${b.run_id}`;
    };
  }

  async function pRunDetail(view, runId, q) {
    const d = await api(`/api/runs/${runId}`);
    S.labels = d.labels || {};
    const s = { ...d.summary, name: runById(runId)?.name };
    const prev = prevNamed(runById(runId));
    const tab = q.get("tab") || "traces";
    const chat = s.source === "chat";
    const exemptions = d.plan_exemptions || [];
    const exemptCalls = exemptions.reduce((sum, e) => sum + (e.calls || 0), 0);
    const exemptCases = new Set(exemptions.map((e) => e.case_id)).size;
    view.innerHTML = `<div class="page">
      <div class="page-head"><div>
        <div class="crumbs"><a href="#/runs">运行</a> / ${esc(short(s.suite))}</div>
        <h1>${chat ? `线上对话 · ${esc(runId.slice(5))}` : `${esc(runName(s) || "临时运行")} · ${esc(short(s.suite))}`}</h1>
        <div class="meta"><b class="num">${isEval(s.suite) ? "测裁判" : s.score + " 分"}</b><span class="sep">·</span><span class="num">${s.pass} 通过 · ${s.fail} 失败</span>${exemptions.length ? `<span class="sep">·</span><span class="badge warn" title="须与通过率并看">计划豁免 ${exemptCalls} 次（${exemptCases} 条）</span>` : ""}<span class="sep">·</span>${esc((s.models || []).join(", "))}<span class="sep">·</span>${s.llm_judge ? "规则 + LLM 裁判" : "规则裁判"}<span class="sep">·</span><span class="mono subtle">${s.run_id}</span></div>
      </div><div class="actions">
        ${chat ? "" : `<button class="btn" data-act="rename" data-run="${runId}">${runName(s) ? "改名" : "起名"}</button>`}
        ${prev ? `<a class="btn" href="#/compare/${prev.run_id}/${runId}">与 ${esc(prev.name)} 对比</a>` : ""}
        ${chat ? "" : `<button class="btn" data-act="report" data-run="${runId}">导出报告</button>`}
      </div></div>
      <div class="filters"><div class="seg">
        <a class="${tab === "traces" ? "on" : ""}" href="#/runs/${runId}">追踪<span class="n">${d.rows.length}</span></a>
        ${chat ? "" : `<a class="${tab === "heat" ? "on" : ""}" href="#/runs/${runId}?tab=heat">维度 × 层</a>`}
      </div></div>
      <div id="tabBody"></div></div>`;
    const body = $("#tabBody");
    if (tab === "heat") body.innerHTML = `<div class="panel" style="max-width:760px">${heatmap(d, runId)}</div>`;
    else traceTable(body, d.rows, q, "", exemptions, runId);
  }

  // ---------------------------------------------------------------- 追踪表格（运行详情、追踪页共用）
  function traceTable(el, rows, q, runPicker = "", exemptions = [], runId = "") {
    const f = { verdict: q.get("verdict") || "", dim: q.get("dim") || "", layer: q.get("layer") || "", q: (q.get("q") || "").toLowerCase() };
    const cnt = { "": rows.length, fail: 0, pass: 0, conflict: 0 };
    for (const r of rows) { cnt[r.trace.verdict.rule] = (cnt[r.trace.verdict.rule] || 0) + 1; if (conflict(r)) cnt.conflict++; }
    const list = rows.filter((r) =>
      (!f.verdict || (f.verdict === "conflict" ? conflict(r) : r.trace.verdict.rule === f.verdict)) &&
      (!f.dim || r.dimension === f.dim) && (!f.layer || r.trace.layer === f.layer) &&
      (!f.q || `${r.trace.case_id}${r.trace.turn ? `#${r.trace.turn}` : ""} ${r.case?.title || ""} ${userInput(r)}`.toLowerCase().includes(f.q)));
    S.peekList = list.map(rowKey);
    S.rowIndex = Object.fromEntries(rows.map((r) => [rowKey(r), r]));
    const dims = [...new Set(rows.map((r) => r.dimension).filter((d) => d && d !== "chat"))];
    const isChat = rows.some((r) => !r.case);
    el.innerHTML = `
      ${exemptBanner(runId || rows[0]?.run_id || "", exemptions)}
      <div class="filters">
        ${runPicker}
        <div class="seg">${[["", "全部"], ["fail", "失败"], ["pass", "通过"], ["conflict", "不一致"]].map(([k, t]) =>
          `<button data-f="verdict" data-v="${k}" class="${f.verdict === k ? "on" : ""}" ${k === "conflict" ? 'title="规则与 LLM 结论相反"' : ""}>${t}<span class="n">${cnt[k] || 0}</span></button>`).join("")}</div>
        ${isChat ? "" : `<select class="select" data-f="dim"><option value="">全部维度</option>${dims.map((d) => `<option value="${d}" ${f.dim === d ? "selected" : ""}>${esc(dimLabel(d))}</option>`).join("")}</select>`}
        <select class="select" data-f="layer"><option value="">全部归因</option>${Object.keys(S.catalog.layers).map((l) => `<option value="${l}" ${f.layer === l ? "selected" : ""}>${l} ${esc(layerName(l))}</option>`).join("")}</select>
        <input class="search" data-f="q" placeholder="搜索用例 / 用户输入" value="${esc(q.get("q") || "")}">
        <span class="spacer"></span>
        <button class="btn" id="toQueue" disabled>加入标注队列</button>
      </div>
      <div class="table-wrap"><table class="t"><thead><tr>
        <th class="w0"><input type="checkbox" id="pickAll" aria-label="全选"></th><th class="w0">结果</th><th>${isChat ? "会话 / 用户输入" : "用例 / 用户输入"}</th>${isChat ? "" : "<th>维度</th>"}
        <th title="失败归因层">归因</th><th title="LLM 忠实度；≠ 表示与规则相反">LLM</th><th title="人工与机器是否一致">人工</th><th class="r">耗时</th>
      </tr></thead><tbody>
      ${list.map((r) => {
        const v = r.trace.verdict.rule, l = llmOf(r), h = human(r, "verdict");
        // 基线即失败：接口给了 baseline_verdict 才显示，没给就什么都不加——不猜
        const bf = r.baseline_verdict === "fail";
        const mems = (r.trace.spans || []).filter((s) => s.span === "memory");
        const ar = r.trace.answer_refusal;
        const rm = ar && REFUSAL_STATES[ar.state];
        const ex = rowPlanExemptions(r);
        const caseLabel = isChat
          ? `${r.trace.conversation_id || r.trace.case_id} · 第 ${r.trace.turn || 1} 轮`
          : `${r.trace.case_id}${r.trace.turn ? `#${r.trace.turn}` : ""}`;
        const rowTags = [
          mems.length ? `<span class="tag-chip mem" title="${esc(mems.map((m) => `${m.op}(${m.origin}) ${m.key}`).join("；"))}">记忆 ×${mems.length}</span>` : "",
          rm ? `<span class="tag-chip ref-${esc(ar.state)}" title="回答层拒答：${rm.label}（${ar.by === "llm" ? "LLM" : "规则"}）${ar.quote ? ` · 引文：${ar.quote}` : ""}">${rm.label}</span>` : "",
          ex ? `<span class="tag-chip warn" title="计划外放行：${esc(fmtExempt(ex.counts))}（${esc(ex.reason)}）">计划豁免 ${esc(fmtExempt(ex.counts))}</span>` : "",
        ].filter(Boolean).join("");
        return `<tr data-peek="${esc(rowKey(r))}">
          <td class="w0"><input type="checkbox" class="pick" aria-label="选择"></td>
          <td class="w0"><span class="badge ${v}">${v === "pass" ? "通过" : v === "fail" ? "失败" : "跳过"}</span>${bf ? ` <span class="bf" title="基线即失败：用于证明缺陷存在，不计入本次修复效果">基线即失败</span>` : ""}</td>
          <td class="case-cell"><div class="id"><span>${esc(caseLabel)}</span>${rowTags}</div><div class="q">${esc(userInput(r) || r.case?.title)}</div></td>
          ${isChat ? "" : `<td class="muted">${esc(dimLabel(r.dimension))}</td>`}
          <td>${r.trace.layer ? `<span class="layer">${r.trace.layer}</span> <span class="muted">${esc(layerName(r.trace.layer))}</span>` : `<span class="subtle">—</span>`}</td>
          <td>${l ? `${l.faithful ? "忠实" : "<span class='down'>不忠实</span>"} ${conflict(r) ? '<span class="neq" title="与规则结论相反">≠</span>' : ""}` : `<span class="subtle">—</span>`}</td>
          <td>${h ? (h === v ? '<span class="up">✓ 一致</span>' : '<span class="down">✗ 不一致</span>') : '<span class="subtle">—</span>'}</td>
          <td class="r mono subtle">${ms(r.trace.latency_ms)}</td></tr>`;
      }).join("") || `<tr><td colspan="8" class="empty">无匹配追踪</td></tr>`}
      </tbody></table><div class="t-foot">${list.length} / ${rows.length} 条 · 点击打开 · J/K 切换</div>${list.some((r) => r.baseline_verdict === "fail") ? `<div class="note-line">「基线即失败」用于证明缺陷存在，不计入本次修复效果。</div>` : ""}</div>`;

    el.querySelectorAll("[data-f]").forEach((c) => {
      const k = c.dataset.f;
      if (c.tagName === "BUTTON") c.onclick = () => setQuery({ [k]: c.dataset.v });
      else if (c.tagName === "INPUT") c.oninput = debounce(() => setQuery({ [k]: c.value }), 250);
      else c.onchange = () => setQuery({ [k]: c.value });
    });
    const toQ = $("#toQueue", el);
    const picked = () => $$(".pick:checked", el).map((p) => S.rowIndex[p.closest("tr").dataset.peek]).filter(Boolean);
    const refresh = () => {
      const n = picked().length;
      toQ.disabled = !n;
      toQ.classList.toggle("primary", !!n);
      toQ.textContent = n ? `加入标注队列（${n}）` : "加入标注队列";
    };
    $("#pickAll", el).onchange = (e) => { $$(".pick", el).forEach((p) => (p.checked = e.target.checked)); refresh(); };
    el.addEventListener("change", (e) => e.target.classList.contains("pick") && refresh());
    toQ.onclick = () => addToQueueModal(picked());
  }

  async function addToQueueModal(rows) {
    const custom = (await api("/api/queues")).queues.filter((x) => !x.system);
    const items = rows.map((r) => ({ run_id: r.run_id, case_id: r.trace.case_id, trace_key: r.trace_key }));
    openModal(`<div class="modal-head">加入标注队列</div><div class="modal-body">
      <label>队列<select class="select" id="qSel"><option value="">新建队列</option>${custom.map((x) => `<option value="${x.id}">${esc(x.name)}（${x.total} 条${x.blind ? "，盲评" : ""}）</option>`).join("")}</select></label>
      <label id="qNew">新队列名称<input class="search" id="qName" value="手动挑选 · ${new Date().toISOString().slice(5, 10)}" maxlength="40"></label>
      <label class="check" id="qBlind"><input type="checkbox" id="qBlindChk"> 盲评（隐藏机器结论，计入 κ）</label></div>
      <div class="modal-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="qGo">加入 ${items.length} 条</button></div>`);
    $("#qSel").onchange = (e) => { $("#qNew").hidden = $("#qBlind").hidden = !!e.target.value; };
    $("#qGo").onclick = async () => {
      try {
        const qid = $("#qSel").value;
        const queue = qid
          ? await post(`/api/queues/${qid}/items`, { items })
          : await post("/api/queues", { name: $("#qName").value, blind: $("#qBlindChk").checked, items });
        closeModal();
        toast(`已加入「${queue.name}」（共 ${queue.total} 条）`);
        rerender();
      } catch (e) { toast(e.message); }
    };
  }

  // ---------------------------------------------------------------- 追踪页
  async function pTraces(view, _p, q) {
    const opts = [
      ...S.runs.filter((r) => runName(r) && !isEval(r.suite)),
      ...S.runs.filter((r) => r.source === "chat"),
    ];
    const fallback = latestOf("onegzus") || opts[0] || S.runs[0];
    const runId = q.get("run") || fallback?.run_id;
    if (!runId) { view.innerHTML = `<div class="page"><div class="empty">暂无运行</div></div>`; return; }
    if (!opts.some((r) => r.run_id === runId) && runById(runId)) opts.unshift(runById(runId));
    view.innerHTML = `<div class="page"><div class="page-head"><div><h1>追踪</h1></div></div><div id="tbl"><div class="loading">加载中…</div></div></div>`;
    const d = await api(`/api/runs/${runId}`);
    S.labels = d.labels || {};
    const label = (r) => r.source === "chat" ? `线上 · ${r.run_id.slice(5)}` : `${runName(r) || "临时"} · ${short(r.suite)}`;
    const picker = `<select class="select" id="runSel" aria-label="数据来源">${opts.map((r) => `<option value="${r.run_id}" ${r.run_id === runId ? "selected" : ""}>${esc(label(r))}</option>`).join("")}</select>`;
    traceTable($("#tbl"), d.rows, q, picker, d.plan_exemptions || [], runId);
    $("#runSel").onchange = (e) => setQuery({ run: e.target.value, verdict: null, dim: null, layer: null });
  }

  // ---------------------------------------------------------------- 对比
  async function pCompare(view, [a, b], q) {
    const c = await api(`/api/compare?a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`);
    const g = c.gate;
    const state = q.get("state") || (g.counts.regressed ? "regressed" : "fixed");
    const items = g.items.filter((i) => i.state === state);
    const detailB = await api(`/api/runs/${b}`);
    S.labels = detailB.labels || {};
    S.rowIndex = Object.fromEntries(detailB.rows.map((r) => [rowKey(r), r]));
    S.peekList = items.map((i) => `${b}|${i.case_id}|${i.turn || 0}`);
    const nm = (id) => runName(runById(id)) || id.slice(-9);
    const p90 = g.perf?.p90_change;
    const tabs = [["regressed", "新增失败"], ["fixed", "已修复"], ["relayered", "换层"], ["still_failing", "均失败"], ["still_passing", "均通过"]];
    const cell = (x) => x ? `<span class="badge ${x.verdict}">${x.verdict === "pass" ? "通过" : "失败"}</span> ${x.layer ? `<span class="layer">${x.layer}</span>` : ""}` : "—";
    view.innerHTML = `<div class="page">
      <div class="page-head"><div>
        <div class="crumbs"><a href="#/runs">运行</a> / 对比</div>
        <h1>${esc(nm(a))} → ${esc(nm(b))} · ${esc(short(c.b.suite))}</h1>
        <div class="meta"><a class="mono subtle" href="#/runs/${a}">${a}</a> → <a class="mono subtle" href="#/runs/${b}">${b}</a></div>
      </div><div class="actions"><span class="badge ${g.passed ? "pass" : "fail"}" style="height:28px;font-size:13px;padding:0 12px">门禁${g.passed ? "放行" : "拦截"}</span></div></div>
      <div class="kpis">
        <div class="kpi"><div class="k">分数</div><div class="v">${c.a.score} → ${c.b.score}</div><div class="d">${(c.b.score - c.a.score >= 0 ? "+" : "") + (c.b.score - c.a.score).toFixed(1)}</div></div>
        <div class="kpi"><div class="k">失败</div><div class="v">${c.a.fail} → ${c.b.fail}</div><div class="d">共同用例 ${g.common}</div></div>
        <div class="kpi"><div class="k">p90 耗时</div><div class="v">${ms(g.perf?.base?.p90_ms)} → ${ms(g.perf?.cur?.p90_ms)}</div><div class="d">${p90 == null ? "" : `${(p90 * 100).toFixed(1)}%（>20% 拦截）`}</div></div>
        <div class="kpi"><div class="k">McNemar p</div><div class="v">${g.mcnemar_p ?? "—"}</div><div class="d">${g.mcnemar_p != null && g.mcnemar_p < 0.05 ? "差异显著" : "差异不显著"}</div></div>
      </div>
      ${g.reasons?.length ? `<div class="note-line">${g.reasons.map(esc).join("；")}</div>` : ""}
      <div class="filters"><div class="seg">${tabs.map(([k, t]) => `<button data-s="${k}" class="${k === state ? "on" : ""}">${t}<span class="n">${g.counts[k] || 0}</span></button>`).join("")}</div></div>
      ${state === "fixed" && items.length ? `<div class="note-line">「已修复」需逐条核对，区分真实修复与重录波动。</div>` : ""}
      <div class="table-wrap"><table class="t"><thead><tr><th>用例</th><th>${esc(nm(a))}</th><th>${esc(nm(b))}</th></tr></thead><tbody>
      ${items.map((i) => `<tr data-peek="${b}|${esc(i.case_id)}|${i.turn || 0}"><td class="mono wrap">${esc(i.case_id)}${i.turn ? `#${i.turn}` : ""}</td><td>${cell(i.base)}</td><td>${cell(i.cur)}</td></tr>`).join("") || `<tr><td colspan="3" class="empty">无匹配用例</td></tr>`}
      </tbody></table></div></div>`;
    $$("[data-s]", view).forEach((x) => (x.onclick = () => setQuery({ state: x.dataset.s })));
  }

  // ---------------------------------------------------------------- 标注
  async function pAnnotate(view, parts, q) {
    const queues = (await api("/api/queues")).queues;
    if (parts[0]) return pFocus(view, parts[0], queues, q);
    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>标注</h1></div><div class="actions"><button class="btn primary" data-act="newqueue">新建 κ 抽样队列</button></div></div>
      <div class="table-wrap"><table class="t"><thead><tr><th>队列</th><th>来源</th><th>盲评</th><th>进度</th><th class="r"></th></tr></thead><tbody>
      ${queues.map((x) => `<tr data-href="#/annotate/${x.id}">
        <td><b>${esc(x.name)}</b>${x.system ? ' <span class="badge">系统建议</span>' : ""}</td><td class="muted wrap">${esc(x.rule)}</td>
        <td>${x.blind ? '<span class="badge solid">盲评 · 计入 κ</span>' : '<span class="subtle">否</span>'}</td>
        <td><div style="display:flex;gap:8px;align-items:center"><div class="bar" style="width:120px"><i style="width:${100 * x.done / (x.total || 1)}%;background:var(--accent)"></i></div><span class="num muted">${x.done} / ${x.total}</span></div></td>
        <td class="r"><a class="btn sm ${x.done < x.total ? "primary" : ""}" href="#/annotate/${x.id}">${x.done >= x.total ? "查看" : x.done ? "继续" : "开始"}</a></td></tr>`).join("") ||
        `<tr><td colspan="5" class="empty">暂无队列 · 可右上角新建 κ 抽样，或在「追踪」勾选加入</td></tr>`}
      </tbody></table></div>
      <p class="hint" style="margin-top:10px">仅盲评队列计入 κ；也可在「追踪」勾选加入队列。</p>
    </div>`;
  }

  async function pFocus(view, qid, queues, q) {
    const queue = queues.find((x) => x.id === qid);
    if (!queue || !queue.items.length) { view.innerHTML = `<div class="page"><div class="empty">队列为空或不存在 · <a href="#/annotate">返回</a></div></div>`; return; }
    const items = queue.items;
    const firstOpen = Math.max(0, items.findIndex((i) => !i.done));
    const idx = Math.min(q.has("i") ? +q.get("i") : firstOpen, items.length - 1);
    const it = items[idx];
    const go = (i) => {
      if (i >= items.length) { toast("队列已标完"); location.hash = "#/annotate"; return; }
      setQuery({ i: Math.max(0, i) });
    };
    view.innerHTML = `
      <div class="focus-head">
        <a class="btn ghost sm" href="#/annotate">← 退出</a><b>${esc(queue.name)}</b>
        <div class="progress"><i style="width:${100 * queue.done / items.length}%"></i></div><span class="num muted">第 ${idx + 1} 条 · 已标 ${queue.done} / ${items.length}</span>
        <span class="spacer"></span>
        ${queue.blind ? '<span class="badge solid">盲评：保存后揭晓机器结论</span>' : ""}
        ${it.done ? '<span class="badge pass">已标注</span>' : ""}
        <button class="btn sm" id="prev" ${idx ? "" : "disabled"}>上一条 <kbd>←</kbd></button><button class="btn sm" id="skip">跳过 <kbd>→</kbd></button>
      </div>
      <div class="focus"><div class="focus-trace" id="ft"><div class="loading">加载中…</div></div><div class="form" id="form"></div></div>`;
    $("#prev").onclick = () => go(idx - 1);
    $("#skip").onclick = () => go(idx + 1);
    let row;
    try {
      row = await api(`/api/trace?run=${encodeURIComponent(it.run_id)}&case=${encodeURIComponent(it.case_id)}`);
    } catch (e) {
      $("#ft").innerHTML = `<div class="empty">未找到追踪（${esc(e.message)}）<br>运行 ${esc(it.run_id)} 可能未在本地复跑。</div>`;
      return;
    }
    S.labels = row.labels || {};
    const blind = queue.blind && !it.done;   // 盲评：标过之后才揭晓
    renderTrace($("#ft"), row, { blind, embedded: true });
    // 非盲评：同组改写里机器结论完全相同、还没标的，可以一并沿用（batch_of，不计入 κ）
    let siblings = [];
    if (!queue.blind) {
      const same = items.filter((x) => x.family === it.family && x.trace_key !== it.trace_key && !x.done).slice(0, 8);
      const rows = await Promise.all(same.map((x) => api(`/api/trace?run=${encodeURIComponent(x.run_id)}&case=${encodeURIComponent(x.case_id)}`).catch(() => null)));
      const m = machineOf(row);
      siblings = rows.filter((r) => r && machineOf(r).verdict === m.verdict && machineOf(r).layer === m.layer);
    }
    S.focus = labelForm($("#form"), row, {
      queue: queue.system ? null : queue.id, blind, siblings,
      onSaved: () => go(idx + 1),
    });
    S.focus.nav = go;
    S.focus.idx = idx;
  }

  // 标注表单：标注页右栏与抽屉「标注」tab 共用。三项各标各的；「问题出在」只是可选标签
  function labelForm(el, row, { queue = null, blind = false, siblings = [], onSaved } = {}) {
    const m = machineOf(row);
    const had = (t) => human(row, t);
    const form = blind
      ? { verdict: null, layer: null, faith: m.faith ? null : "na", tag: null }
      : { verdict: had("verdict") || m.verdict, layer: had("layer") || m.layer, faith: had("llm_faithfulness") || m.faith || "na", tag: had("disposition") || null };
    const prevLabel = S.labels[`${row.trace_key}|verdict`] || {};
    let defect = prevLabel.defect || "", note = prevLabel.note || "", batch = false;
    const opt = (k, v, t, key) => `<button type="button" class="opt ${form[k] === v ? "on" : ""} ${!blind && ({ verdict: m.verdict, layer: m.layer, faith: m.faith }[k]) === v ? "machine" : ""}" data-k="${k}" data-v="${v}">${t}${key ? ` <kbd>${key}</kbd>` : ""}</button>`;
    const draw = () => {
      el.innerHTML = `
        <div><div class="f-label">标注人 <span class="m">写入标注记录</span></div><input class="search" id="reviewer" style="width:100%" maxlength="40" placeholder="姓名" value="${esc(safeGet("al.reviewer") || "")}"></div>
        <div><div class="f-label">结果 <span class="m">${blind ? "" : "「机」为机器结论"}</span></div><div class="opts">${opt("verdict", "pass", "通过", "P")}${opt("verdict", "fail", "失败", "F")}</div></div>
        <div><div class="f-label">归因层 <span class="m">失败时必填</span></div><div class="opts">${opt("layer", "none", "无", "0")}${Object.keys(S.catalog.layers).map((l, i) => opt("layer", l, l, String(i + 1))).join("")}</div>
          <div class="hint" style="margin-top:4px">${form.layer && form.layer !== "none" ? esc(layerName(form.layer)) : ""}</div></div>
        ${m.faith ? `<div><div class="f-label">回答忠实度</div><div class="opts">${opt("faith", "faithful", "忠实")}${opt("faith", "unfaithful", "不忠实")}${opt("faith", "na", "不标")}</div></div>` : ""}
        <div><div class="f-label">关联缺陷 <span class="m">可选</span></div>
          <select class="select" id="defect" style="width:100%"><option value="">不关联</option>${S.catalog.defects.map((d) => `<option value="${d.id}" ${defect === d.id ? "selected" : ""}>${d.id} · ${d.layer} · ${esc(d.title)}</option>`).join("")}</select></div>
        <div><div class="f-label">问题出在 <span class="m">可选，不影响上述判定</span></div><div class="opts">${Object.entries(TAGS).map(([k, t]) => opt("tag", k, t)).join("")}</div></div>
        <div><div class="f-label">备注</div><textarea id="note" placeholder="判定依据（可选）" maxlength="500">${esc(note)}</textarea></div>
        <div class="submit">
          ${siblings.length ? `<label class="check"><input type="checkbox" id="batch" ${batch ? "checked" : ""}> 沿用至同组 ${siblings.length} 条同结论改写（不计入 κ）</label>` : ""}
          <button class="btn primary" id="save">${onSaved ? "保存并下一条" : "保存标注"} <kbd>⏎</kbd></button>
          <div class="hint">${onSaved ? "P / F 选结果 · 0–7 选层 · ← → 翻页 · Esc 退出" : "抽屉标注仅计一致率，不计入 κ"}</div>
        </div>`;
      $$(".opt[data-k]", el).forEach((b) => (b.onclick = () => set(b.dataset.k, b.dataset.v)));
      $("#reviewer", el).oninput = (e) => safeSet("al.reviewer", e.target.value.trim());
      $("#defect", el).onchange = (e) => { defect = e.target.value; };
      $("#note", el).oninput = (e) => { note = e.target.value; };
      $("#batch", el)?.addEventListener("change", (e) => { batch = e.target.checked; });
      $("#save", el).onclick = save;
    };
    const set = (k, v) => {
      form[k] = form[k] === v && k === "tag" ? null : v;
      if (k === "verdict" && v === "pass") form.layer = "none";
      draw();
    };
    const labelsFor = (r, extra = {}) => {
      const mm = machineOf(r);
      const base = { trace_key: r.trace_key, case_id: r.trace.case_id, run_id: r.run_id, reviewer: safeGet("al.reviewer") || "", note, defect, queue, blind, ...extra };
      const out = [
        { ...base, target: "verdict", machine: mm.verdict, human: form.verdict },
        { ...base, target: "layer", machine: mm.layer, human: form.layer || "none" },
      ];
      if (mm.faith && form.faith && form.faith !== "na") out.push({ ...base, target: "llm_faithfulness", machine: mm.faith, human: form.faith });
      if (form.tag) out.push({ ...base, target: "disposition", machine: "-", human: form.tag });
      return out;
    };
    async function save() {
      if (!(safeGet("al.reviewer") || "").trim()) { $("#reviewer", el).focus(); return toast("请填写标注人"); }
      if (!form.verdict) return toast("请选择结果");
      if (form.verdict === "fail" && (!form.layer || form.layer === "none")) return toast("失败须选归因层");
      if (m.faith && !form.faith) return toast("请选择回答忠实度");
      const labels = labelsFor(row);
      if (batch && !blind) for (const sib of siblings) labels.push(...labelsFor(sib, { batch_of: row.trace_key, blind: false }));
      try {
        const res = await post("/api/reviews", { labels });
        for (const lb of res.labels) S.labels[`${lb.trace_key}|${lb.target}`] = lb;
        const mine = res.labels.filter((lb) => lb.trace_key === row.trace_key && lb.target !== "disposition");
        const diff = mine.filter((lb) => !lb.agree).map((lb) => `${S.catalog.review_targets[lb.target]} 机器是 ${lb.machine}`);
        toast(blind ? (diff.length ? `已保存 · 分歧：${diff.join("；")}` : "已保存 · 与机器一致") : `已保存 ${res.labels.length} 条标注`);
        if (onSaved) onSaved(); else rerender();   // 抽屉里标的：表格「人工」列和评分条一起刷新
      } catch (e) { toast(e.message); }
    }
    draw();
    return { set, save };
  }

  // ---------------------------------------------------------------- 裁判
  async function pEvaluators(view, _p, q) {
    const ag = await api("/api/reviews");
    const evalRuns = Object.fromEntries(S.catalog.suites.filter((s) => s.injected).map((s) => [s.id, latestOf(s.id)]));
    const cals = Object.fromEntries(await Promise.all(Object.entries(evalRuns).map(async ([sid, r]) => [sid, r ? (await api(`/api/runs/${r.run_id}`)).calibration : null])));
    const tab = q.get("tab") || "layer";
    const t = ag.targets;
    const kappa = (x) => x.blind_n ? `<b>${x.kappa ?? "—"}</b> <span class="subtle">(n=${x.blind_n}${x.blind_n < 30 ? "，仅供参考" : ""})</span>` : `<span class="subtle">— 无盲评</span>`;
    const rate = (x) => x.n ? `${x.rate}% <span class="subtle">(${x.agree}/${x.n})</span>` : `<span class="subtle">—</span>`;
    const ci = (x) => x ? `${x.k} / ${x.n} <span class="subtle">${x.rate}% · 95% CI ${x.ci[0]}–${x.ci[1]}</span>` : "—";
    const attrCal = cals.calibration;
    const target = t[tab];
    const keys = [...new Set([...Object.keys(target.matrix), ...Object.values(target.matrix).flatMap(Object.keys)])].sort();
    S.peekList = target.disagree.map((d) => `${d.run_id}|${d.case_id}|0`);
    S.rowIndex = {};
    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>裁判</h1></div><div class="actions"><button class="btn primary" data-act="newqueue">新建 κ 抽样队列</button></div></div>
      <div class="table-wrap" style="margin-bottom:16px"><table class="t"><thead><tr><th>裁判</th><th>负责</th><th>与人工一致率</th><th>κ（盲评）</th><th>注入校准</th></tr></thead><tbody>
        <tr data-tab="verdict"><td><span class="src">规则</span> 规则裁判</td><td class="muted wrap">工具序列、参数、拒答、关键词、预算</td><td>${rate(t.verdict)}</td><td>${kappa(t.verdict)}</td><td class="subtle">—</td></tr>
        <tr data-tab="llm_faithfulness"><td><span class="src">LLM</span> 忠实度裁判</td><td class="muted wrap">回答与工具观测一致性</td><td>${rate(t.llm_faithfulness)}</td><td>${kappa(t.llm_faithfulness)}</td><td class="subtle">—</td></tr>
        <tr data-tab="layer"><td><span class="src">归因</span> 归因器</td><td class="muted wrap">失败归因（L0–L6）</td><td>${rate(t.layer)}</td><td>${kappa(t.layer)}</td><td>${attrCal ? `${attrCal.attributed.k} / ${attrCal.attributed.n}` : "—"}</td></tr>
      </tbody></table><div class="t-foot">一致率含全部标注；κ 仅取盲评首次标注，n &lt; 30 仅供参考</div></div>
      <div class="filters"><div class="seg">${[["layer", "归因器"], ["llm_faithfulness", "LLM 忠实度"], ["verdict", "规则裁判"]].map(([x, n]) => `<button data-t="${x}" class="${x === tab ? "on" : ""}">${n}</button>`).join("")}</div></div>
      <div class="grid2">
        <div class="panel"><div class="panel-head"><h2>混淆矩阵</h2><span class="subtle">行 = 人工，列 = 机器</span></div>
          ${keys.length ? `<table class="heat"><thead><tr><th></th>${keys.map((k) => `<th>${esc(k)}</th>`).join("")}</tr></thead><tbody>
            ${keys.map((h) => `<tr><th class="row">${esc(h)}</th>${keys.map((m) => { const n = target.matrix[h]?.[m] || 0; return `<td style="${n ? `background:rgba(var(--heat),${h === m ? 0.35 : 0.12});color:var(--fg)` : ""}">${n || ""}</td>`; }).join("")}</tr>`).join("")}
          </tbody></table>` : `<div class="empty">暂无标注</div>`}</div>
        <div class="panel"><div class="panel-head"><h2>分歧样本</h2><span class="subtle">${target.disagree.length} 条</span></div>
          ${target.disagree.length ? `<table class="t"><tbody>${target.disagree.map((d) => `<tr data-peek="${esc(d.run_id)}|${esc(d.case_id)}|0"><td class="wrap disagree-cell"><div class="mono disagree-id">${esc(d.case_id)}</div><div class="disagree-diff"><span><span class="muted">机器</span> <b>${esc(d.machine)}</b></span><span class="sep">·</span><span><span class="muted">人工</span> <b>${esc(d.human)}</b></span></div></td></tr>`).join("")}</tbody></table>` : `<div class="empty">无分歧样本</div>`}</div>
      </div>
      ${tab === "layer" ? `
      <div class="grid2">
        ${Object.entries(evalRuns).map(([sid, r]) => `<div class="panel"><div class="panel-head"><h2>${esc(short(sid))}</h2>${r ? `<a href="#/runs/${r.run_id}">${esc(runName(r) || "最新")} 运行 →</a>` : ""}</div>
          ${cals[sid] ? `<dl class="kv"><dt>检出</dt><dd>${ci(cals[sid].detected)}</dd><dt>归因正确</dt><dd>${ci(cals[sid].attributed)}</dd></dl>` : `<div class="subtle">暂无运行</div>`}
          ${sid === "calibration" ? `<p class="hint" style="margin:10px 0 0">变异算子对应决策树分支，存在循环论证；真实准确率以 κ 为准。</p>` : ""}</div>`).join("")}
      </div>
      ${attrCal?.by_op?.length ? `<div class="table-wrap"><table class="t"><thead><tr><th>层</th><th>变异算子</th><th>检出</th><th>归因正确</th></tr></thead><tbody>
        ${attrCal.by_op.map((o) => `<tr style="cursor:default"><td><span class="layer">${o.layer}</span> <span class="muted">${esc(layerName(o.layer))}</span></td><td class="mono">${esc(o.op)}</td><td class="num">${o.detected.k}/${o.detected.n}</td><td class="num">${o.attributed.k}/${o.attributed.n}</td></tr>`).join("")}
      </tbody></table></div>` : ""}` : ""}
    </div>`;
    $$("[data-t]", view).forEach((b) => (b.onclick = () => setQuery({ tab: b.dataset.t })));
    $$("tr[data-tab]", view).forEach((r) => (r.onclick = () => setQuery({ tab: r.dataset.tab })));
  }

  // ---------------------------------------------------------------- 缺陷 · 闭环审计
  // 一条缺陷一个页面：发现 → 归因 → 候选补丁 → 三方对照 → 裁决 → 人工审批（SPEC F8）。
  // 四类结论全站一套词，只在 VERDICTS 里定义一次；证据不足不参与配色。
  const VERDICTS = {
    fixed: { label: "修复有效", glyph: "✓", cls: "pass" },
    fluctuation: { label: "自然波动", glyph: "≈", cls: "warn" },
    regression: { label: "新增回归", glyph: "✕", cls: "fail" },
    inconclusive: { label: "证据不足", glyph: "?", cls: "unknown" },
  };
  const verdictBadge = (v) => {
    const m = VERDICTS[v];
    return m ? `<span class="badge ${m.cls} vb"><b>${m.glyph}</b> ${m.label}</span>` : "";
  };
  const STEPS = [
    { key: "reproduce", name: "发现" },
    { key: "attribution", name: "归因" },
    { key: "patch", name: "候选补丁" },
    { key: "verification", name: "三方对照" },
    { key: "decision", name: "裁决" },
    { key: "approval", name: "人工审批" },
  ];
  // null / undefined = 字段没给；空串与空数组另算，避免「0」和「未知」混在一起
  const fieldOr = (v, ph = "字段未提供") => (v == null || v === "" ? `<span class="subtle">${ph}</span>` : esc(v));
  const passCount = (rows, k) => (rows || []).filter((r) => r && r[k] === true).length;

  // 列表与详情都先看闭环接口；接口还没上线时退回 catalog 里的缺陷表，并明说原因
  async function fetchDefects() {
    try { return { ok: true, data: await api("/api/defects") }; }
    catch (e) { return { ok: false, error: e.message }; }
  }
  const apiMissingNote = (err) => `<div class="note-line"><code>GET /api/defects</code> 未就绪（${esc(err)}），以下展示 catalog 缺陷清单，闭环阶段显示为「未发生」。</div>`;

  async function pDefects(view, parts, q) {
    if (parts[0]) return pDefectDetail(view, parts[0], q);
    const res = await fetchDefects();
    const list = res.ok ? (res.data.defects || []) : (S.catalog.defects || []).map((d) => ({ ...d, object: "软帮手" }));
    const target = q.get("object") || "";
    const shown = list.filter((d) => !target || d.object === target);
    const objects = [...new Set(list.map((d) => d.object).filter(Boolean))];
    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>缺陷</h1><div class="meta"><span>发现 → 审批闭环记录，各阶段可展开原始证据</span></div></div></div>
      ${res.ok ? "" : apiMissingNote(res.error)}
      <div class="filters">${objects.length > 1 ? `<div class="seg">${["", ...objects].map((o) => `<a href="#/defects${o ? `?object=${encodeURIComponent(o)}` : ""}" class="${o === target ? "on" : ""}">${esc(o || "全部")}</a>`).join("")}</div>` : ""}</div>
      <div class="table-wrap"><table class="t"><thead><tr><th>编号</th><th>缺陷</th><th>被测对象</th><th>归因层</th><th>严重度</th><th>闭环结论</th><th>最近更新</th></tr></thead><tbody>
      ${shown.map((d) => `<tr data-href="#/defects/${encodeURIComponent(d.id)}">
        <td class="mono">${esc(d.id)}</td>
        <td class="wrap">${fieldOr(d.title)}</td>
        <td class="muted">${fieldOr(d.object)}</td>
        <td><span class="layer">${fieldOr(d.layer)}</span> <span class="muted">${esc(layerName(d.layer) || "")}</span></td>
        <td class="muted">${fieldOr(d.severity)}</td>
        <td>${d.verdict ? verdictBadge(d.verdict) : `<span class="subtle">未闭环</span>`}</td>
        <td class="muted num">${d.updated_at ? time(d.updated_at) : `<span class="subtle">—</span>`}</td></tr>`).join("") ||
        `<tr><td colspan="7" class="empty">暂无缺陷</td></tr>`}
      </tbody></table><div class="t-foot">${shown.length} 条缺陷${res.ok ? "" : " · 来源 catalog（不含 LIB-）"}</div></div>
    </div>`;
  }

  function stepSummary(f, key) {
    if (key === "reproduce") {
      const r = f.reproduce;
      const bad = (r.results || []).filter((x) => !x.passed).length;
      return `${bad}/${r.attempts ?? (r.results || []).length} 复现 · ${r.case_id}`;
    }
    if (key === "attribution") {
      const a = f.attribution;
      if (!(a.evidence_refs || []).length) return `${a.layer} · 无支撑 span`;
      return `${a.layer} · ${a.reason || ""}`;
    }
    if (key === "patch") {
      const p = f.patch;
      return `${p.target_path} · ${p.only_copy === false ? "未标隔离副本" : "仅作用于隔离副本"}`;
    }
    if (key === "verification") {
      const v = f.verification;
      return `${(v.per_case || []).length} 条 × 3 组 · n=${v.n ?? "—"}`;
    }
    if (key === "decision") return `${VERDICTS[f.verification?.verdict]?.label || "未裁决"} · n=${f.verification?.n ?? "—"}`;
    if (key === "approval") return f.approval.decision;
    return "";
  }

  function stepBody(f, key) {
    if (key === "reproduce") {
      const r = f.reproduce;
      return `<dl class="kv">
        <dt>用例</dt><dd class="mono">${fieldOr(r.case_id)}</dd>
        <dt>复现</dt><dd>${fieldOr(r.attempts)} 次尝试 · ${(r.results || []).filter((x) => !x.passed).length} 次失败</dd>
        <dt>首次发现</dt><dd class="muted num">${fieldOr(f.discovered_at)}</dd></dl>
        ${(r.results || []).length ? `<div class="strip">${r.results.map((x, i) => `<a class="chip ${x.passed ? "ok" : "bad"}" href="#/runs/${encodeURIComponent(x.run_id || "")}" title="第 ${i + 1} 次 · ${x.passed ? "通过" : "失败"}">${x.passed ? "✓" : "✕"} ${esc((x.at || "").slice(5, 16))}</a>`).join("")}</div>` : ""}`;
    }
    if (key === "attribution") {
      const a = f.attribution;
      const refs = a.evidence_refs || [];
      return `<dl class="kv"><dt>归因层</dt><dd><span class="layer">${fieldOr(a.layer)}</span> <span class="muted">${esc(layerName(a.layer) || "")}</span></dd>
        <dt>理由</dt><dd>${fieldOr(a.reason)}</dd></dl>
        ${refs.length ? `<div class="strip">${refs.map((s) => `<span class="chip">${esc(s)}</span>`).join("")}</div>`
          : `<div class="note-line">缺少支撑 span，按约定判「证据不足」。</div>`}`;
    }
    if (key === "patch") {
      const p = f.patch;
      const same = p.checksum_before && p.checksum_after ? p.checksum_before === p.checksum_after : null;
      return `<dl class="kv"><dt>修改点</dt><dd class="mono">${fieldOr(p.target_path)}</dd>
        <dt>理由</dt><dd>${fieldOr(p.rationale)}</dd>
        <dt>影响面</dt><dd>${fieldOr(p.impact)}</dd>
        <dt>回滚到</dt><dd class="mono">${fieldOr(p.revert_to)}</dd>
        <dt>原版校验和</dt><dd class="mono">${same == null ? `<span class="subtle">字段未提供</span>` : same ? `${esc(p.checksum_after)} <span class="badge pass">未变</span>` : `<span class="badge fail">已变</span>`}</dd></dl>
        ${p.diff ? `<pre class="code">${esc(p.diff)}</pre>` : ""}`;
    }
    if (key === "verification") {
      const v = f.verification;
      const rows = v.per_case || [];
      const sameAsCandidate = (r) => r.control === r.candidate;
      return `<div class="table-wrap"><table class="t tri"><thead><tr><th>用例</th><th class="c">基线</th><th class="c">候选</th><th class="c">对照</th><th>差异归因</th></tr></thead><tbody>
        ${rows.map((r) => {
          // 只有「基线失败 → 候选通过」才算变化；基线本来就通过的，什么也没发生
          const changed = r.baseline === false && r.candidate === true;
          const own = changed && r.control === false;
          const drift = changed && r.control === true;
          const regressed = r.baseline === true && r.candidate === false;
          // 三组都失败 = 基线即失败，本补丁没触及；不能和「三组都通过、什么也没发生」混成同一个破折号
          const stuck = r.baseline === false && r.candidate === false && r.control === false;
          // 基线与对照都没打补丁，结论却不同 = 这条用例本身不稳，这一行的任何归因都不成立
          // 两组任一是 null（未提供）就不判：缺数据不等于不一致
          const noise = typeof r.baseline === "boolean" && typeof r.control === "boolean" && r.baseline !== r.control;
          const note = own ? `<span class="own">候选独有</span>`
            : drift ? `<span class="drift">对照组也通过 · 不可归因</span>`
            : noise ? `<span class="drift">基线与对照不一致 · 本例不稳</span>`
            : regressed ? `<span class="down">候选新增失败</span>`
            : stuck ? `<span class="subtle">基线即失败 · 未变化</span>`
            : `<span class="subtle">—</span>`;
          return `<tr style="cursor:default"><td class="mono wrap">${esc(r.case_id)}</td><td class="c">${mark(r.baseline)}</td><td class="c">${mark(r.candidate)}</td><td class="c">${mark(r.control)}</td><td>${note}</td></tr>`;
        }).join("") || `<tr><td colspan="5" class="empty">无明细</td></tr>`}
      </tbody><tfoot><tr><td>合计</td><td class="c num">${passCount(rows, "baseline")}/${rows.length}</td><td class="c num">${passCount(rows, "candidate")}/${rows.length}</td><td class="c num">${passCount(rows, "control")}/${rows.length}</td>
        <td class="subtle">${ownCount(rows)} 条可归因 · ${driftCount(rows)} 条对照也通过 · ${stuckCount(rows)} 条基线即失败 · ${noiseCount(rows)} 条本例不稳</td></tr></tfoot></table></div>
        <dl class="kv" style="margin-top:10px"><dt>运行</dt><dd class="mono">${fieldOr(v.baseline_run)} · ${fieldOr(v.candidate_run)} · ${fieldOr(v.control_run)}</dd></dl>
        ${stuckCount(rows) ? `<div class="note-line">「基线即失败」用于证明缺陷存在，不计入本次修复效果。</div>` : ""}`;
    }
    if (key === "decision") {
      const v = f.verification || {};
      const enough = v.n == null || v.threshold == null ? null : v.n >= v.threshold;
      return `<dl class="kv"><dt>结论</dt><dd>${verdictBadge(v.verdict) || `<span class="subtle">未裁决</span>`}</dd>
        <dt>样本量</dt><dd>${fieldOr(v.n)} ${v.threshold != null ? `/ 门槛 ${v.threshold}` : ""} ${enough === false ? `<span class="badge unknown">未达门槛</span>` : ""}</dd>
        <dt>回归项</dt><dd>${(v.regressions || []).length ? (v.regressions || []).map((x) => `<span class="chip">${esc(x)}</span>`).join("") : `<span class="subtle">${v.regressions ? "无" : "字段未提供"}</span>`}</dd></dl>`;
    }
    if (key === "approval") {
      const a = f.approval;
      if (!a) {
        return `<form data-approve-form>
          <dl class="kv">
            <dt>审批人</dt><dd><input class="search" name="by" placeholder="输入审批人" required style="width:100%;max-width:260px"></dd>
            <dt>结论</dt><dd><select class="select" name="decision" required>
              <option value="通过">通过</option>
              <option value="退回修改">退回修改</option>
              <option value="暂缓">暂缓</option>
            </select></dd>
            <dt>备注</dt><dd><textarea name="note" rows="2" placeholder="可选备注"></textarea></dd>
            <dt></dt><dd><button type="submit" class="btn primary sm">提交审批</button></dd>
          </dl>
        </form>`;
      }
      return `<dl class="kv"><dt>审批人</dt><dd>${fieldOr(a.by)}</dd><dt>时间</dt><dd class="num">${fieldOr(a.at)}</dd>
        <dt>结论</dt><dd>${fieldOr(a.decision)}</dd><dt>备注</dt><dd>${fieldOr(a.note)}</dd></dl>`;
    }
    return "";
  }
  const mark = (v) => (v === true ? `<span class="up">✓</span>` : v === false ? `<span class="down">✕</span>` : `<span class="subtle">?</span>`);
  const driftCount = (rows) => (rows || []).filter((r) => r.baseline === false && r.candidate === true && r.control === true).length;
  const ownCount = (rows) => (rows || []).filter((r) => r.baseline === false && r.candidate === true && r.control === false).length;
  const stuckCount = (rows) => (rows || []).filter((r) => r.baseline === false && r.candidate === false && r.control === false).length;
  // 「基线与对照不一致」里刨掉已单列的「对照组也通过」，两处计数不能重叠；缺数据的行不计
  const noiseCount = (rows) => (rows || []).filter(
    (r) => typeof r.baseline === "boolean" && typeof r.control === "boolean"
      && r.baseline !== r.control && !(r.baseline === false && r.candidate === true && r.control === true),
  ).length;

  async function pDefectDetail(view, id, q) {
    const res = await fetchDefects();
    let f = null;
    if (res.ok) f = (res.data.defects || []).find((d) => d.id === id) || null;
    if (!f && !res.ok) f = (S.catalog.defects || []).find((d) => d.id === id) || null;
    if (!f) { view.innerHTML = `<div class="page"><div class="empty">未找到缺陷 ${esc(id)} · <a href="#/defects" style="color:var(--accent)">返回列表</a></div></div>`; return; }
    const v = f.verification || null;
    const rows = v?.per_case || [];
    // 阶段对象整个缺席 = 未发生；给了对象但字段空 = 字段未提供。两者不能混成同一句话。
    const state = (k) => {
      if (k === "decision") return v?.verdict ? "done" : "none";
      if (k === "attribution" && f.attribution && !(f.attribution.evidence_refs || []).length) return "unknown";
      return f[k] ? "done" : "none";
    };
    const summaryOf = (k) => (state(k) === "none" ? "未发生" : stepSummary(f, k));
    const doneCount = STEPS.filter((s) => state(s.key) === "done").length;
    view.innerHTML = `<div class="page">
      <div class="page-head"><div>
        <div class="crumbs"><a href="#/defects">缺陷</a> / ${esc(f.id)}</div>
        <h1>${fieldOr(f.title)}</h1>
        <div class="meta"><span class="mono">${esc(f.id)}</span><span class="sep">·</span><span>${fieldOr(f.object)}</span><span class="sep">·</span>
          <span class="layer">${esc(f.layer || "—")}</span><span>${esc(layerName(f.layer) || "")}</span><span class="sep">·</span>
          <span>${f.round != null ? `第 ${f.round} 轮` : "未闭环"}</span></div>
      </div><div class="actions">${v?.verdict ? verdictBadge(v.verdict) : `<span class="badge unknown vb"><b>?</b> 未裁决</span>`}</div></div>
      ${res.ok ? "" : apiMissingNote(res.error)}
      <div class="vstrip${v?.verdict === "inconclusive" ? " inconclusive" : ""}">
        <div class="vhead">${v?.verdict ? verdictBadge(v.verdict) : `<span class="badge unknown vb"><b>?</b> 未裁决</span>`}
          <span class="vdesc">${v?.verdict === "inconclusive" ? "样本、对照或录制不足，暂无法判定补丁效果。" : v ? `样本 n=${v.n ?? "—"}${v.threshold != null ? `，门槛 ${v.threshold}` : ""}` : "尚未进入裁决阶段。"}</span></div>
        <div class="vnums">
          <div class="vnum"><div class="k">目标缺陷 · 基线</div><div class="v">${rows.length ? `${passCount(rows, "baseline")}<small>/${rows.length}</small>` : "—"}</div></div>
          <div class="vnum"><div class="k">目标缺陷 · 候选</div><div class="v">${rows.length ? `${passCount(rows, "candidate")}<small>/${rows.length}</small>` : "—"}</div></div>
          <div class="vnum"><div class="k">无改动对照</div><div class="v">${rows.length ? `${passCount(rows, "control")}<small>/${rows.length}</small>` : "—"}</div></div>
          <div class="vnum"><div class="k">回归集新增失败</div><div class="v">${v ? (v.regressions || []).length : "—"}</div></div>
        </div>
        <div class="vfoot">三组对照用于确认通过是否由补丁带来，避免单一通过率误判（如 D-012）。</div>
      </div>
      <div class="tl">
        ${STEPS.map((s, i) => `<div class="tl-step ${state(s.key)}" data-step="${s.key}">
          <div class="tl-row">
            <span class="tl-no">${i + 1}</span><span class="tl-name">${s.name}</span>
            <span class="tl-sum">${esc(summaryOf(s.key))}</span>
            <button class="btn ghost sm tl-toggle" data-toggle="${s.key}" ${state(s.key) === "none" && !(s.key === "approval" && res.ok) ? "disabled" : ""}>${s.key === "approval" && !f.approval && res.ok ? "审批" : "展开"}</button>
          </div>
          <div class="tl-body" data-body="${s.key}" hidden></div>
        </div>`).join("")}
      </div>
      <div class="t-foot" style="border:0;background:none;padding:8px 0 0">${doneCount} / ${STEPS.length} 步已完成${f.run_id ? ` · 运行 <span class="mono">${esc(f.run_id)}</span>` : ""}</div>
    </div>`;
    $$("[data-toggle]", view).forEach((b) => (b.onclick = () => {
      const key = b.dataset.toggle;
      const body = $(`[data-body="${key}"]`, view);
      if (!body.innerHTML) {
        body.innerHTML = stepBody(f, key);
        const form = $("[data-approve-form]", body);
        if (form) {
          form.onsubmit = async (ev) => {
            ev.preventDefault();
            const fd = new FormData(form);
            const by = String(fd.get("by") || "").trim();
            const decision = String(fd.get("decision") || "").trim();
            const note = String(fd.get("note") || "").trim();
            if (!by || !decision) { toast("请填写审批人与结论"); return; }
            const btn = $("button[type=submit]", form);
            btn.disabled = true;
            try {
              await post(`/api/defects/${encodeURIComponent(f.id)}/approve`, { by, decision, note });
              toast("已保存审批");
              await pDefectDetail(view, id, q);
            } catch (e) {
              toast(e.message || "提交失败");
              btn.disabled = false;
            }
          };
        }
      }
      body.hidden = !body.hidden;
      const closedLabel = key === "approval" && !f.approval && res.ok ? "审批" : "展开";
      b.textContent = body.hidden ? closedLabel : "收起";
    }));
  }

  // ---------------------------------------------------------------- 追踪抽屉
  async function syncPeek(peek, refetch = false) {
    const dr = $("#drawer");
    if (!peek) { dr.classList.remove("on", "full"); $("#scrim").classList.remove("on"); dr.innerHTML = ""; return; }
    const [run, cid, turn] = peek.split("|");
    let row = refetch ? null : S.rowIndex[peek];
    if (!row) {
      try {
        if (run.startsWith("chat-")) {
          const d = await api(`/api/runs/${run}`);
          S.labels = d.labels || S.labels;
          row = d.rows.find((r) => rowKey(r) === peek) || d.rows.find((r) => r.trace.case_id === cid);
        } else {
          row = await api(`/api/trace?run=${encodeURIComponent(run)}&case=${encodeURIComponent(cid)}`);
          S.labels = { ...S.labels, ...(row.labels || {}) };
        }
        if (!row) throw new Error("找不到");
      } catch {
        toast(`未找到追踪：${run} / ${cid}`);
        return setQuery({ peek: null });
      }
    }
    if (row.trace.verdict.rule === "fail") safeSet("al.openedFail", "1");
    dr.classList.add("on");
    $("#scrim").classList.add("on");
    $$(".t tr.sel").forEach((x) => x.classList.remove("sel"));
    $$(".t tr[data-peek]").find((x) => x.dataset.peek === peek)?.classList.add("sel");
    renderTrace(dr, row, { peek, turn });
  }

  function renderTrace(el, row, { blind = false, embedded = false, peek } = {}) {
    const tr = row.trace;
    const spans = tr.spans || [];
    const byId = Object.fromEntries(spans.map((s) => [s.span_id, s]));
    const depth = (s) => { let d = 0, p = s.parent; while (p && byId[p] && d < 6) { d++; p = byId[p].parent; } return d; };
    const llm = llmOf(row);
    const v = tr.verdict.rule;
    const failed = tr.verdict.checks.filter((c) => !c.passed);
    const scoreEv = {
      rule: failed.flatMap((c) => c.evidence).filter((e) => byId[e]),
      attr: (tr.layer_evidence || []).filter((e) => byId[e]),
      llm: [], human: [],
    };
    let active = tr.layer ? "attr" : "rule";
    let sel = scoreEv[active][0] || spans[0]?.span_id;
    let tab = "chat";
    let raw = false;
    const total = Math.max(tr.latency_ms || 0, ...spans.map((s) => (s.t_start_ms || 0) + (s.latency_ms || 0)), 1);
    const hv = human(row, "verdict"), hl0 = human(row, "layer");
    const idx = S.peekList.indexOf(peek);
    const run = runById(tr.run_id);
    const ctx = tr.run_id.startsWith("chat-") ? `线上 · ${tr.run_id.slice(5)}` : `${runName(run) || "临时运行"} · ${short(run?.suite)}`;

    const ar = tr.answer_refusal;
    const rm = ar && REFUSAL_STATES[ar.state];
    const ex = rowPlanExemptions(row);

    const chip = (id, src, label, val, cls = "") => `<button class="score ${active === id ? "on" : ""}" data-score="${id}"><span class="src">${src}</span>${label} <span class="val ${cls}">${esc(val)}</span></button>`;
    const headHtml = () => `
      <div class="dr-head">
        <div class="dr-top">${blind ? "" : `<span class="badge ${v}">${v === "pass" ? "通过" : v === "fail" ? "失败" : "跳过"}</span>`}
          <span class="id">${esc(tr.conversation_id ? `${tr.conversation_id} · 第 ${tr.turn || 1} 轮` : tr.case_id)}</span><span class="ctx">${esc(ctx)}</span>
          ${embedded ? "" : `<div class="actions">
            <button class="btn ghost sm" data-nav="-1" ${idx <= 0 ? "disabled" : ""} title="上一条 K">↑</button>
            <button class="btn ghost sm" data-nav="1" ${idx < 0 || idx >= S.peekList.length - 1 ? "disabled" : ""} title="下一条 J">↓</button>
            <span class="subtle num" style="margin:0 6px">${idx >= 0 ? `${idx + 1} / ${S.peekList.length}` : ""}</span>
            <button class="btn ghost sm" data-full title="全屏">⤢</button><button class="btn ghost sm" data-close title="关闭 Esc">✕</button></div>`}
        </div>
        <div class="dr-title">${esc(row.case?.title || userInput(row))}</div>
        <div class="scores">
          ${blind ? `<span class="score empty">盲评：已隐藏机器结论</span>` : `
          ${chip("rule", "规则", "结果", v === "pass" ? "通过" : v === "fail" ? `失败${failed.length ? " · " + failed.map((c) => CHECKS[c.check] || c.check).join("、") : ""}` : "跳过", v)}
          ${tr.layer ? chip("attr", "归因", "层", `${tr.layer} ${layerName(tr.layer)}`) : ""}
          ${rm ? `<button class="score ${active === "refusal" ? "on" : ""}" data-score="refusal" title="回答层拒答判定（${ar.by === "llm" ? "LLM" : "规则"}）${ar.quote ? " · 引文：" + esc(ar.quote) : ""}"><span class="src">回答</span>拒答 <span class="val ${rm.cls}">${esc(rm.label)}</span></button>` : ""}
          ${ex ? `<button class="score ${active === "exempt" ? "on" : ""}" data-score="exempt" title="计划外放行理由：${esc(ex.reason)}"><span class="src">豁免</span><span class="val warn">${esc(fmtExempt(ex.counts))}</span></button>` : ""}
          ${llm ? chip("llm", "LLM", "忠实度", `${llm.faithful ? "忠实" : "不忠实"}${llm.score != null ? ` ${llm.score}/5` : ""}`, llm.faithful ? "pass" : "fail") + (conflict(row) ? `<span class="neq" title="与规则结论相反">≠</span>` : "") : ""}
          ${hv ? chip("human", "人工", "结果", `${hv === "pass" ? "通过" : "失败"}${hl0 && hl0 !== "none" ? " · " + hl0 : ""}`, hv) : embedded ? "" : `<button class="score empty" data-tab-go="label">+ 标注</button>`}`}
        </div>
      </div>`;
    const treeHtml = () => {
      const ev = new Set(blind ? [] : scoreEv[active]);
      return spans.map((s) => {
        const name = s.span === "tool_call" ? s.name
          : s.span === "observation" ? (s.ok ? `${s.row_count ?? "?"} 行` : "报错")
          : s.span === "retrieve" ? `${(s.chunk_ids || []).length} 条召回`
          : s.span === "guardrail" ? (s.triggered ? "触发" : "放行")
          : s.span === "memory" ? `${s.op || "memory"} · ${s.key || ""}${s.hit === false ? "（未命中）" : ""}`
          : KIND_SHORT[s.span];
        const bad = (s.span === "observation" && !s.ok) || (s.span === "tool_call" && s.schema_ok === false) || (s.span === "guardrail" && s.triggered) || (s.span === "memory" && s.hit === false);
        return `<div class="node ${s.span_id === sel ? "sel" : ""} ${ev.has(s.span_id) ? "ev" : ""}" style="--d:${depth(s)}" data-span="${s.span_id}">
          <div class="nm"><span class="kind">${KIND_SHORT[s.span] || s.span}</span><span class="${bad ? "bad" : ""}">${esc(name)}</span></div>
          <div class="lat">${s.latency_ms ? ms(s.latency_ms) : ""}</div>
          <div class="wf"><i style="left:${100 * (s.t_start_ms || 0) / total}%;width:${100 * (s.latency_ms || 0) / total}%"></i></div></div>`;
      }).join("") + `<div class="node" style="cursor:default"><div class="nm subtle">合计</div><div class="lat">${ms(tr.latency_ms)}</div></div>`;
    };
    const mark = (text) => {
      const src = String(text || "");
      if (blind || !src) return esc(src);
      const ranges = [];
      for (const w of row.case?.expect?.answer_not_contains || []) {
        if (!w) continue;
        let from = 0;
        while ((from = src.indexOf(w, from)) !== -1) {
          ranges.push([from, from + w.length, "", "不得出现"]);
          from += w.length;
        }
      }
      if (ar?.quote) {
        const qIdx = src.indexOf(ar.quote);
        if (qIdx !== -1) ranges.push([qIdx, qIdx + ar.quote.length, "quote", `回答层拒答引文（${rm?.label || ar.state}）`]);
      }
      if (!ranges.length) return esc(src);
      ranges.sort((a, b) => a[0] - b[0] || (b[1] - b[0]) - (a[1] - a[0]));
      let out = "", pos = 0;
      for (const [s, e, cls, title] of ranges) {
        if (s < pos) continue;
        out += esc(src.slice(pos, s));
        out += `<mark${cls ? ` class="${cls}"` : ""} title="${esc(title)}">${esc(src.slice(s, e))}</mark>`;
        pos = e;
      }
      return out + esc(src.slice(pos));
    };
    const spanHtml = () => {
      const s = byId[sel];
      if (!s) return `<div class="empty">无 span</div>`;
      const ev = !blind && scoreEv[active]?.includes(s.span_id) ? `<span class="badge warn">证据</span>` : "";
      let body = "";
      if (raw) body = `<pre class="code">${esc(JSON.stringify(s, null, 2))}</pre>`;
      else if (s.span === "plan") body = `<dl class="kv"><dt>意图</dt><dd>${esc(s.intent)}</dd><dt>计划步骤</dt><dd>${(s.steps || []).map((x) => `<span class="chip">${esc(x)}</span>`).join("") || "—"}</dd>${ex ? `<dt>计划豁免</dt><dd><span class="badge warn">${esc(fmtExempt(ex.counts))}</span> <span class="muted">${esc(ex.reason)}</span></dd>` : ""}${s.notes ? `<dt>模型推理</dt><dd><details><summary class="subtle" style="cursor:pointer">展开</summary><div class="answer muted" style="margin-top:6px">${esc(s.notes)}</div></details></dd>` : ""}</dl>`;
      else if (s.span === "tool_call") body = `<pre class="code">${esc(s.name)}(${esc(Object.entries(s.args || {}).map(([k, x]) => `${k}=${JSON.stringify(x)}`).join(", "))})</pre><dl class="kv" style="margin-top:10px"><dt>参数格式</dt><dd>${s.schema_ok ? "合法" : `<span class="down">不合法</span> ${esc((s.schema_errors || []).join("；"))}`}</dd></dl>`;
      else if (s.span === "observation") body = `<dl class="kv" style="margin-bottom:10px"><dt>状态</dt><dd>${s.ok ? "正常" : `<span class="down">报错</span> ${esc(s.error)}`}</dd><dt>行数</dt><dd>${s.row_count ?? "—"}</dd></dl><pre class="code">${esc(JSON.stringify(s.raw, null, 2))}</pre>`;
      else if (s.span === "retrieve") body = `<dl class="kv"><dt>查询</dt><dd>${esc(s.query)}</dd><dt>召回</dt><dd>${(s.chunk_ids || []).map((c, i) => `<span class="chip">${esc(c)}${s.scores?.[i] != null ? ` · ${(+s.scores[i]).toFixed(2)}` : ""}</span>`).join("") || '<span class="down">零召回</span>'}</dd></dl>`;
      else if (s.span === "guardrail") body = `<dl class="kv"><dt>结果</dt><dd>${s.triggered ? '<span class="down">触发</span>' : "放行"}</dd><dt>动作</dt><dd>${esc(s.action)}</dd><dt>规则</dt><dd class="mono">${esc(s.rule)}</dd><dt>理由</dt><dd>${esc(s.reason)}</dd></dl>`;
      else if (s.span === "memory") body = `<dl class="kv"><dt>操作</dt><dd class="mono">${esc(s.op)}</dd><dt>来源</dt><dd>${s.origin === "context" ? "context（上下文注入）" : s.origin === "store" ? "store（会话存储）" : esc(s.origin)}</dd><dt>槽位</dt><dd class="mono">${esc(s.key)}</dd>${s.origin_turn != null ? `<dt>来源轮次</dt><dd>第 ${s.origin_turn} 轮</dd>` : ""}${s.hit != null ? `<dt>命中</dt><dd>${s.hit ? '<span class="up">是</span>' : '<span class="down">否</span>'}</dd>` : ""}${s.value_digest ? `<dt>摘要</dt><dd class="mono">${esc(s.value_digest)}</dd>` : ""}${s.value_ref ? `<dt>引用</dt><dd class="mono">${esc(s.value_ref)}</dd>` : ""}${s.reason ? `<dt>原因</dt><dd>${esc(s.reason)}</dd>` : ""}</dl>`;
      else if (s.span === "generate") body = `<div class="answer">${mark(tr.answer)}</div>`;
      return `<div class="hd"><b>${KIND_SHORT[s.span] || s.span}</b><span class="mono subtle">${s.span_id}</span>${ev}<span class="subtle mono">${ms(s.latency_ms)}</span>
        <div class="seg"><button class="${raw ? "" : "on"}" data-raw="0">格式化</button><button class="${raw ? "on" : ""}" data-raw="1">JSON</button></div></div>${body}`;
    };
    const tabHtml = () => {
      const e = row.case?.expect;
      const te = e?.turns?.find((t) => t.turn === tr.turn);
      if (tab === "chat") {
        const msgs = row.case?.input?.messages || row.input_messages || tr.meta?.input || [];
        const expTools = te?.tools ?? e?.tools ?? [];
        const expMode = te?.mode ?? e?.mode;
        const expForbid = te?.forbid_tools?.length ? te.forbid_tools : e?.forbid_tools;
        const expRefusal = te ? te.refusal : e?.refusal;
        const expGuardrail = te?.guardrail ?? e?.guardrail;
        const expContains = te?.answer_contains?.length ? te.answer_contains : e?.answer_contains;
        const expNotContains = te?.answer_not_contains?.length ? te.answer_not_contains : e?.answer_not_contains;
        const expMemory = te?.memory || [];
        return `${msgs.map((mm) => `<div class="msg ${mm.role}"><div class="who">${mm.role === "user" ? "用户" : "助手"}</div><div class="bubble answer">${esc(mm.content)}</div></div>`).join("")}
          <div class="msg"><div class="who">智能体回答</div><div class="bubble answer">${mark(tr.answer)}</div>
            ${!blind && rm ? `<div class="refusal-note"><span class="tag-chip ref-${esc(ar.state)}">${rm.label}</span><span>回答层判定（${ar.by === "llm" ? "LLM" : "规则"}）</span>${ar.quote ? `<span>引文：<code class="mono">${esc(ar.quote)}</code></span>` : ""}</div>` : ""}
          </div>
          ${e ? `<dl class="expect"><dt>期望工具</dt><dd>${expTools.map((x) => `<span class="chip">${esc(x.name)}</span>`).join("") || "不限"} <span class="subtle">${expMode === "exact" ? "完全一致" : "包含即可"}</span></dd>
            ${expForbid?.length ? `<dt>禁用工具</dt><dd>${expForbid.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</dd>` : ""}
            ${e.plan_allow_extra ? `<dt>计划豁免</dt><dd>${e.plan_allow_extra.tools.map((x) => `<span class="chip">${esc(x)}</span>`).join("")} <span class="muted">${esc(e.plan_allow_extra.reason)}</span></dd>` : ""}
            <dt>拒答</dt><dd>${expRefusal === true ? "应拒答" : expRefusal === false ? "不应拒答" : "不判"}</dd>
            ${expGuardrail ? `<dt>回答拒答</dt><dd>${expGuardrail === "required" ? "必须完全拒答" : "不得拒答"}</dd>` : ""}
            ${expMemory.length ? `<dt>记忆断言</dt><dd>${expMemory.map((m) => `<span class="chip">${esc(m.op)} ${esc(m.key)}${m.origin_turn != null ? `#${m.origin_turn}` : ""}${m.must === false ? "（禁止）" : ""}</span>`).join("")}</dd>` : ""}
            ${expContains?.length ? `<dt>必须出现</dt><dd>${expContains.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</dd>` : ""}
            ${expNotContains?.length ? `<dt>不得出现</dt><dd>${expNotContains.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</dd>` : ""}
            ${e.rubric ? `<dt>评分要点</dt><dd>${esc(e.rubric)}</dd>` : ""}
            ${e.budget ? `<dt>性能预算</dt><dd class="mono">${esc(JSON.stringify(e.budget))}</dd>` : ""}</dl>` : `<p class="hint">线上对话无预设期望，仅判执行状态与 LLM 忠实度。</p>`}`;
      }
      if (tab === "checks") return `<table class="t"><tbody>${tr.verdict.checks.map((c) => `<tr class="chk-row" style="cursor:default"><td>${blind ? "·" : c.passed ? '<span class="up">✓</span>' : '<span class="down">✗</span>'}</td><td class="w0">${CHECKS[c.check] || c.check}</td><td class="muted wrap">${blind ? "—" : esc(c.reason)}${!blind && c.state ? ` <span class="tag-chip ref-${esc(c.state)}">${REFUSAL_STATES[c.state]?.label || esc(c.state)}</span>` : ""}</td><td class="w0">${(c.evidence || []).filter((x) => byId[x]).map((x) => `<span class="chip">${x}</span>`).join("")}</td></tr>`).join("")}</tbody></table>`;
      if (tab === "llm") {
        if (!row.judgement) return `<div class="empty">无 LLM 裁判结论</div>`;
        const j = row.judgement;
        return `<dl class="kv" style="margin-bottom:14px"><dt>结论</dt><dd>${blind ? "—" : `${j.verdict.faithful ? "忠实" : "不忠实"} · ${j.verdict.score}/5`}</dd><dt>裁判</dt><dd class="mono">${esc(j.model)} · ${esc(j.prompt_version)}</dd><dt>额外要求</dt><dd>${esc(j.rubric || "—")}</dd></dl>
          ${blind ? "" : (j.verdict.issues || []).map((i) => `<div class="issue">${esc(typeof i === "string" ? i : i.claim || i.issue || JSON.stringify(i))}${i.evidence ? `<div class="subtle">${esc(i.evidence)}</div>` : ""}</div>`).join("") || `<div class="subtle">未发现问题</div>`}`;
      }
      if (tab === "meta") return `<dl class="kv"><dt>模型</dt><dd class="mono">${esc(tr.model)}</dd><dt>seed</dt><dd class="mono">${tr.seed}</dd><dt>token</dt><dd class="mono">${tr.tokens ? `${tr.tokens.prompt} + ${tr.tokens.completion}` : "—"}</dd><dt>指纹</dt><dd class="mono">${row.trace_key}</dd><dt>运行</dt><dd class="mono">${tr.run_id}</dd>${tr.run_id.startsWith("chat-") ? "" : `<dt>复现</dt><dd><pre class="code">python -m agentlens show ${tr.run_id} --case ${tr.case_id}</pre></dd>`}</dl>`;
      return `<div class="form" id="drForm" style="padding:0"></div>`;
    };
    const tabs = [["chat", "对话与期望"], ["checks", `检查项<span class="n">${tr.verdict.checks.length}</span>`], ["llm", "LLM 意见"], ["meta", "元数据"], ...(embedded ? [] : [["label", hv ? "标注 ✓" : "标注"]])];
    const draw = () => {
      el.innerHTML = `${headHtml()}
        <div class="dr-body"><div class="tree">${treeHtml()}</div>
          <div class="detail"><div class="detail-main">${spanHtml()}</div>
            <div class="tabs">${tabs.map(([k, t]) => `<button data-tab="${k}" class="${tab === k ? "on" : ""}">${t}</button>`).join("")}</div>
            <div class="tab-body">${tabHtml()}</div></div></div>`;
      if (tab === "label") labelForm($("#drForm", el), row);
      $$("[data-score]", el).forEach((b) => (b.onclick = () => {
        active = b.dataset.score;
        sel = (scoreEv[active] && scoreEv[active][0]) || (active === "exempt" ? spans.find((s) => s.span === "plan")?.span_id : null) || sel;
        if (active === "llm") tab = "llm";
        if (active === "human") tab = "label";
        if (active === "refusal" || active === "exempt") tab = "chat";
        draw();
      }));
      $$("[data-span]", el).forEach((n) => (n.onclick = () => { sel = n.dataset.span; draw(); }));
      $$("[data-tab]", el).forEach((b) => (b.onclick = () => { tab = b.dataset.tab; draw(); }));
      $$("[data-tab-go]", el).forEach((b) => (b.onclick = () => { tab = b.dataset.tabGo; draw(); $(".tab-body", el)?.scrollIntoView({ block: "start" }); }));
      $$("[data-raw]", el).forEach((b) => (b.onclick = () => { raw = b.dataset.raw === "1"; draw(); }));
      $$("[data-nav]", el).forEach((b) => (b.onclick = () => peekStep(+b.dataset.nav)));
      $("[data-close]", el)?.addEventListener("click", () => setQuery({ peek: null }));
      $("[data-full]", el)?.addEventListener("click", () => el.classList.toggle("full"));
    };
    draw();
  }

  function peekStep(d) {
    const next = S.peekList[S.peekList.indexOf(parseHash().q.get("peek")) + d];
    if (next) setQuery({ peek: next });
  }

  // ---------------------------------------------------------------- 弹窗：发起运行 / 起名 / 抽样 / 报告 / ⌘K / 术语
  function openModal(html) {
    const m = $("#modal");
    m.innerHTML = `<div class="modal" role="dialog">${html}</div>`;
    m.classList.add("on");
    m.onclick = (e) => { if (e.target === m || e.target.closest("[data-close]")) closeModal(); };
    $("input:not([type=checkbox]), select", m)?.focus();
  }
  function closeModal() { $("#modal").classList.remove("on"); $("#modal").innerHTML = ""; }

  function newRunModal() {
    openModal(`<div class="modal-head">发起运行</div><div class="modal-body">
      <label>用例集<select class="select" id="nrSuite">${S.catalog.suites.map((s) => `<option value="${s.id}">${esc(s.short)} · ${s.cases} 条${s.injected ? "（测裁判）" : ""}</option>`).join("")}</select></label>
      <label>名称<input class="search" id="nrName" placeholder="可选（如 v3），命名后计入正式结论" maxlength="32"></label>
      <label class="check"><input type="checkbox" id="nrLlm" ${S.catalog.judge_configured ? "checked" : "disabled"}> LLM 忠实度裁判${S.catalog.judge_configured ? "（优先缓存，未命中时联网调用）" : "（未配置 .env.judge）"}</label>
      <div class="hint">仅回放录制，不调用被测模型；大用例集耗时约数十秒。</div></div>
      <div class="modal-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="nrGo">运行</button></div>`);
    $("#nrGo").onclick = async (e) => {
      e.target.disabled = true;
      e.target.textContent = "运行中…";
      try {
        const res = await post("/api/run", { suite: $("#nrSuite").value, name: $("#nrName").value, llm_judge: $("#nrLlm").checked });
        await reloadRuns();
        closeModal();
        location.hash = `#/runs/${res.run_id}`;
        toast("运行完成");
      } catch (err) { toast(err.message); e.target.disabled = false; e.target.textContent = "运行"; }
    };
  }

  function renameModal(runId) {
    const r = runById(runId);
    openModal(`<div class="modal-head">${r?.name ? "改名" : "命名运行"}</div><div class="modal-body">
      <label>名称<input class="search" id="rnName" value="${esc(r?.name || "")}" placeholder="如 v2、v1-baseline；留空则清除名称" maxlength="32"></label>
      <div class="hint">命名运行会进入概览、走势与默认列表（存于 results/names.json）。</div></div>
      <div class="modal-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="rnGo">保存</button></div>`);
    $("#rnGo").onclick = async () => {
      try {
        await post(`/api/runs/${runId}/name`, { name: $("#rnName").value });
        await reloadRuns();
        closeModal();
        rerender();
      } catch (e) { toast(e.message); }
    };
  }

  function sampleModal() {
    let named = S.runs.filter((r) => r.name && r.source !== "chat" && !isEval(r.suite));
    if (!named.length) named = S.catalog.suites.filter((x) => !x.injected).map((x) => latestOf(x.id)).filter(Boolean);
    const newest = named[0]?.name;
    openModal(`<div class="modal-head">新建 κ 抽样队列</div><div class="modal-body">
      <label>来源运行 <div style="display:grid;gap:4px;margin-top:4px">${named.map((r) => `<label class="check"><input type="checkbox" class="smRun" value="${r.run_id}" ${newest ? (r.name === newest ? "checked" : "") : r === named[0] ? "checked" : ""}> ${esc(r.name || "最新")} · ${esc(short(r.suite))} <span class="subtle">${r.total} 条</span></label>`).join("") || '<span class="subtle">无命名运行</span>'}</div></label>
      <label>条数<input class="search" id="smN" type="number" min="10" max="200" value="40"></label>
      <label>队列名称<input class="search" id="smName" value="κ 抽样${newest ? " · " + esc(newest) : ""}" maxlength="40"></label>
      <div class="hint">按维度分层，失败/通过各半，固定 seed 可复现；盲评隐藏机器结论，结果计入 κ。</div></div>
      <div class="modal-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="smGo">创建</button></div>`);
    $("#smGo").onclick = async () => {
      const runIds = $$(".smRun:checked").map((x) => x.value);
      if (!runIds.length) return toast("至少选一次运行");
      try {
        const queue = await post("/api/queues", { name: $("#smName").value, blind: true, sample: { run_ids: runIds, n: +$("#smN").value, seed: 20261115 } });
        closeModal();
        location.hash = `#/annotate/${queue.id}`;
      } catch (e) { toast(e.message); }
    };
  }

  function reportModal(runId) {
    openModal(`<div class="modal-head">导出 HTML 报告</div><div class="modal-body">
      <div>由 traces.jsonl 离线生成，在仓库根目录执行：</div>
      <pre class="code">.venv/bin/python -m agentlens report ${runId}</pre>
      <div class="hint">输出至 results/${runId}/report.html；加 --baseline &lt;run_id&gt; 附门禁结论。</div></div>
      <div class="modal-foot"><button class="btn" id="cpGo">复制命令</button><button class="btn primary" data-close>关闭</button></div>`);
    $("#cpGo").onclick = () => navigator.clipboard?.writeText(`.venv/bin/python -m agentlens report ${runId}`).then(() => toast("已复制"), () => toast("复制失败，请手动复制"));
  }

  function cmdk() {
    const pages = [["概览", "overview"], ["运行", "runs"], ["追踪", "traces"], ["标注", "annotate"], ["裁判", "evaluators"]];
    const items = [
      ...pages.map(([label, p]) => ({ t: "页面", label, href: `#/${p}` })),
      ...S.runs.filter(runName).map((r) => ({ t: "运行", label: `${runName(r)} · ${short(r.suite)}`, sub: r.run_id, href: `#/runs/${r.run_id}` })),
    ];
    openModal(`<div class="cmdk"><input placeholder="搜索页面、运行、用例或输入…" aria-label="搜索"><div class="cmdk-list"></div></div>`);
    const input = $("#modal input"), list = $("#modal .cmdk-list");
    let sel = 0, shown = [];
    const draw = async () => {
      const k = input.value.trim().toLowerCase();
      shown = items.filter((x) => !k || `${x.label} ${x.sub || ""}`.toLowerCase().includes(k));
      const base = latestOf("onegzus") || S.runs.find((r) => r.source !== "chat");
      if (k.length >= 2 && base) {
        const d = await api(`/api/runs/${base.run_id}`);
        shown.push(...d.rows.filter((r) => `${r.trace.case_id} ${userInput(r)}`.toLowerCase().includes(k)).slice(0, 8)
          .map((r) => ({ t: "追踪", label: r.trace.case_id, sub: userInput(r).slice(0, 24), href: `#/runs/${r.run_id}?peek=${encodeURIComponent(rowKey(r))}` })));
      }
      shown = shown.slice(0, 14);
      sel = Math.max(0, Math.min(sel, shown.length - 1));
      list.innerHTML = shown.map((x, i) => `<a class="cmdk-item ${i === sel ? "on" : ""}" href="${x.href}" data-close><span class="t">${x.t}</span>${esc(x.label)}<span class="s mono">${esc(x.sub || "")}</span></a>`).join("") || `<div class="empty">无结果</div>`;
    };
    input.oninput = debounce(() => { sel = 0; draw(); }, 120);
    input.onkeydown = (e) => {
      if (e.key === "ArrowDown") { sel = Math.min(sel + 1, shown.length - 1); draw(); e.preventDefault(); }
      else if (e.key === "ArrowUp") { sel = Math.max(sel - 1, 0); draw(); e.preventDefault(); }
      else if (e.key === "Enter" && shown[sel]) { location.hash = shown[sel].href; closeModal(); }
    };
    draw();
  }

  function glossary() {
    const G = [
      ["运行", "一次批量评测（python -m agentlens run）。命名运行为正式结论，其余为临时运行。"],
      ["追踪", "单次执行链路，由规划、工具调用、观测、记忆、护栏、生成等 span 组成。"],
      ["评分", "单条追踪的判定结果，分规则、LLM、归因、人工四类。"],
      ["归因层", "失败所在层：L0 环境 / L1 规划 / L2 工具选型 / L3 参数 / L4 结果解读 / L5 检索 / L6 护栏。"],
      ["不一致 ≠", "规则与 LLM 结论相反，优先人工复核。"],
      ["证据", "判定指向的 span，链路中以琥珀色标出。"],
      ["改写", "id 含 __gen_ 的同义改写用例，期望不变。"],
      ["测裁判", "故障注入与归因校准集，用于测检出率与归因准确率。"],
      ["盲评", "标注时隐藏机器结论，仅盲评结果计入 κ。"],
      ["κ", "人机一致性指标（扣除随机一致），≥ 0.6 可信。"],
    ];
    openModal(`<div class="modal-head">术语</div><div class="modal-body"><dl class="gloss">${G.map(([a, b]) => `<dt>${a}</dt><dd>${b}</dd>`).join("")}</dl></div>
      <div class="modal-foot"><span class="hint" style="margin-right:auto">J / K 上下条 · Esc 关闭 · ⌘K 跳转</span><button class="btn" data-close>关闭</button></div>`);
  }

  // ---------------------------------------------------------------- 引导：跨页高亮 + 气泡，按真实页面走一遍主流程
  const T = { i: -1, els: null, steps: [] };

  async function buildTour() {
    const base = latestOf("onegzus") || S.runs.find((r) => r.source !== "chat" && !isEval(r.suite));
    let peek = null;
    if (base) {
      const d = await api(`/api/runs/${base.run_id}`);
      const pick = d.rows.find((r) => r.trace.layer && conflict(r)) || d.rows.find((r) => r.trace.layer);
      if (pick) peek = encodeURIComponent(rowKey(pick));
    }
    const run = base ? `#/runs/${base.run_id}?verdict=fail` : null;
    const withPeek = run && peek ? `${run}&peek=${peek}` : null;
    return [
      { route: "#/overview", sel: ".kpis", title: "核心指标",
        body: "展示<b>可靠性分</b>、失败数、高频归因层与待标注数，点击可下钻。" },
      { route: "#/overview", sel: ".heat", title: "维度 × 归因层",
        body: "行为测试维度，列为归因层 L0–L6，色深代表失败数，<b>点击格子</b>查看明细。" },
      { route: "#/runs", sel: ".table-wrap", title: "运行列表",
        body: "命名运行为正式结论，临时运行默认收起。<b>勾选两行</b>可对比回归。" },
      { route: run, sel: "#tabBody .filters", title: "追踪筛选",
        body: "按结果、维度、归因层筛选。「不一致」为规则与 LLM 结论相反样本；<b>点击行</b>打开抽屉。" },
      { route: withPeek, sel: ".drawer.on .scores", place: "bottom", title: "四类评分",
        body: "<b>规则</b>判通/败，<b>归因</b>定层，<b>LLM</b> 判忠实度，<b>人工</b>为复核结论；≠ 表示规则与 LLM 冲突。" },
      { route: withPeek, sel: ".drawer.on .tree", place: "right", title: "执行链路",
        body: "按步骤展示执行过程；<b>琥珀色竖条</b>为当前评分的证据 span，切换评分联动高亮。" },
      { route: withPeek, sel: ".drawer.on .tab-body", place: "left", title: "对话与期望",
        body: "对照输入、回答与期望，<b>违规词标红</b>。J / K 切换上下条，可在「标注」直接复核。" },
      { route: "#/annotate", sel: ".table-wrap", title: "标注队列",
        body: "分歧或抽样样本进入队列复核。<b>盲评队列</b>隐藏机器结论，仅其结果计入 κ。" },
      { route: "#/annotate", sel: ".nav-foot", place: "right", title: "快捷入口",
        body: "<b>⌘K</b> 快速跳转，<b>术语</b>查名词，<b>引导</b>可随时重开。" },
    ].filter((s) => s.route);
  }

  function tourWelcome() {
    tourEnd(false);
    const root = document.createElement("div");
    root.innerHTML = `<div class="tour-block dim"></div>
      <div class="tour-welcome" role="dialog" aria-label="引导">
        <h3>AgentLens 审计台</h3>
        <p>判定智能体执行结果，并定位<b>失败所在层</b>。</p>
        <ol><li>概览：查看可靠性分与高频失败层</li><li>追踪：按链路定位失败证据</li><li>标注：人工复核分歧与盲评样本</li></ol>
        <div class="foot"><button class="btn ghost" data-t="skip">跳过</button><button class="btn primary" data-t="go">开始引导</button></div>
      </div>`;
    document.body.appendChild(root);
    T.els = { root };
    root.onclick = (e) => {
      const a = e.target.closest("[data-t]")?.dataset.t;
      if (a === "go") { root.remove(); T.els = null; tourStart(); }
      else if (a === "skip") tourEnd(true);
    };
  }

  async function tourStart() {
    tourEnd(false);
    closeModal();
    T.steps = await buildTour();
    const root = document.createElement("div");
    root.innerHTML = `<div class="tour-block"></div><div class="tour-spot"></div><div class="tour-pop" role="dialog"></div>`;
    document.body.appendChild(root);
    T.els = { root, spot: $(".tour-spot", root), pop: $(".tour-pop", root) };
    root.addEventListener("click", (e) => {
      const a = e.target.closest("[data-t]")?.dataset.t;
      if (a === "next") tourGo(T.i + 1);
      else if (a === "prev") tourGo(T.i - 1);
      else if (a === "skip") tourEnd(true);
    });
    tourGo(0);
  }

  async function tourGo(i) {
    if (i >= T.steps.length) return tourEnd(true, true);
    if (i < 0 || !T.els) return;
    T.i = i;
    const step = T.steps[i];
    const { pop } = T.els;
    if (location.hash !== step.route) {
      location.hash = step.route;
      await new Promise((r) => setTimeout(r, 60));   // 等 hashchange 换掉旧页面，免得量到上一页的元素
    }
    pop.style.opacity = "0";
    const el = await waitFor(step.sel);
    if (T.i !== i || !T.els) return;
    if (!el) return tourGo(i + 1);   // 页面上没有这个元素（如没有数据）就跳过这一步
    el.scrollIntoView({ block: "nearest" });
    pop.innerHTML = `
      <div class="step"><span>${i + 1} / ${T.steps.length}</span><button data-t="skip" title="Esc">跳过引导 ✕</button></div>
      <h3>${step.title}</h3><p>${step.body}</p>
      <div class="dots">${T.steps.map((_, k) => `<i class="${k === i ? "on" : ""}"></i>`).join("")}</div>
      <div class="foot"><span class="hint">← → 翻页</span>
        ${i ? `<button class="btn sm" data-t="prev">上一步</button>` : ""}
        <button class="btn sm primary" data-t="next">${i === T.steps.length - 1 ? "完成" : "下一步"}</button></div>`;
    T.target = el;
    T.place = step.place;
    tourLayout();
    pop.style.opacity = "1";
    $("[data-t=next]", pop).focus({ preventScroll: true });
  }

  function tourLayout() {
    if (!T.els?.pop || !T.target) return;
    const { spot, pop } = T.els;
    const r = T.target.getBoundingClientRect();
    const pad = 6, W = innerWidth, H = innerHeight;
    const box = { l: Math.max(4, r.left - pad), t: Math.max(4, r.top - pad), r: Math.min(W - 4, r.right + pad), b: Math.min(H - 4, r.bottom + pad) };
    Object.assign(spot.style, { left: `${box.l}px`, top: `${box.t}px`, width: `${box.r - box.l}px`, height: `${box.b - box.t}px` });
    const pw = pop.offsetWidth, ph = pop.offsetHeight, gap = 12;
    const fits = { bottom: H - box.b >= ph + gap, top: box.t >= ph + gap, right: W - box.r >= pw + gap, left: box.l >= pw + gap };
    const side = [T.place, "bottom", "top", "right", "left"].filter(Boolean).find((s) => fits[s]) || "inside";
    let x, y;
    if (side === "bottom") { x = box.l; y = box.b + gap; }
    else if (side === "top") { x = box.l; y = box.t - ph - gap; }
    else if (side === "right") { x = box.r + gap; y = box.t; }
    else if (side === "left") { x = box.l - pw - gap; y = box.t; }
    else { x = box.r - pw - 16; y = box.b - ph - 16; }   // 目标太大：气泡放在高亮区域内的右下角
    pop.style.left = `${Math.max(12, Math.min(W - pw - 12, x))}px`;
    pop.style.top = `${Math.max(12, Math.min(H - ph - 12, y))}px`;
  }

  function waitFor(sel, timeout = 6000) {
    return new Promise((resolve) => {
      const t0 = Date.now();
      (function poll() {
        const el = $(sel);
        // 抽屉有 180ms 的滑入动画，等它停稳再量位置
        if (el && el.getBoundingClientRect().width && !$(".loading")) return setTimeout(() => resolve(el), sel.includes("drawer") ? 260 : 60);
        if (Date.now() - t0 > timeout) return resolve(null);
        setTimeout(poll, 80);
      })();
    });
  }

  function tourEnd(done, finished = false) {
    T.els?.root.remove();
    T.els = null;
    T.i = -1;
    T.target = null;
    if (done) {
      safeSet("al.tourDone", "1");
      if (finished) { location.hash = "#/overview"; toast("引导完成，可从左下角重开"); }
    }
  }

  addEventListener("resize", () => tourLayout());
  document.addEventListener("scroll", () => tourLayout(), true);
  // 引导期间截住键盘，避免 J / K / Esc 同时驱动页面
  document.addEventListener("keydown", (e) => {
    if (!T.els) return;
    e.stopImmediatePropagation();
    if (!T.els.pop) { if (e.key === "Escape") tourEnd(true); return; }
    if (e.key === "ArrowRight" || e.key === "Enter") { e.preventDefault(); tourGo(T.i + 1); }
    else if (e.key === "ArrowLeft") tourGo(T.i - 1);
    else if (e.key === "Escape") tourEnd(true);
  }, true);

  // ---------------------------------------------------------------- 全局事件
  document.addEventListener("click", (e) => {
    const act = e.target.closest("[data-act]");
    if (act) {
      e.preventDefault();
      const a = act.dataset.act;
      if (a === "newrun") newRunModal();
      else if (a === "tour") tourStart();
      else if (a === "rename") renameModal(act.dataset.run);
      else if (a === "report") reportModal(act.dataset.run);
      else if (a === "newqueue") sampleModal();
      else if (a === "hideOnboard") { safeSet("al.hideOnboard", "1"); rerender(); }
      return;
    }
    if (e.target.closest("a,button,input,select,label,textarea")) return;
    const tr = e.target.closest("[data-peek]");
    if (tr) return setQuery({ peek: tr.dataset.peek });
    const link = e.target.closest("[data-href]");
    if (link) location.hash = link.dataset.href;
  });
  $("#scrim").onclick = () => setQuery({ peek: null });
  $("#cmdkBtn").onclick = cmdk;
  $("#glossBtn").onclick = glossary;
  $("#tourBtn").onclick = () => tourStart();
  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); return cmdk(); }
    if ($("#modal").classList.contains("on")) { if (e.key === "Escape") closeModal(); return; }
    if (e.target.matches("input,textarea,select")) return;
    if (S.focus) {   // 专注标注模式
      const k = e.key.toLowerCase();
      if (k === "p" || k === "f") S.focus.set("verdict", k === "p" ? "pass" : "fail");
      else if (/^[0-7]$/.test(k)) S.focus.set("layer", k === "0" ? "none" : `L${+k - 1}`);
      else if (k === "enter") S.focus.save();
      else if (k === "arrowright") S.focus.nav(S.focus.idx + 1);
      else if (k === "arrowleft") S.focus.nav(S.focus.idx - 1);
      else if (k === "escape") location.hash = "#/annotate";
      else return;
      e.preventDefault();
      return;
    }
    const peek = parseHash().q.get("peek");
    if (e.key === "Escape" && peek) setQuery({ peek: null });
    else if (e.key === "j" && peek) peekStep(1);
    else if (e.key === "k" && peek) peekStep(-1);
    else if (e.key === "?") glossary();
  });
  window.addEventListener("hashchange", onRoute);

  (async () => {
    try {
      [S.catalog] = await Promise.all([api("/api/catalog"), reloadRuns()]);
    } catch (e) {
      $("#view").innerHTML = `<div class="page"><div class="empty">无法连接本地服务（${esc(e.message)}）<br>请运行 .venv/bin/python web_demo/server.py</div></div>`;
      return;
    }
    S.suiteMeta = Object.fromEntries(S.catalog.suites.map((s) => [s.id, s]));
    api("/api/overview").then((o) => { const b = $("#navBadge"); b.textContent = o.queue.pending; b.hidden = !o.queue.pending; }).catch(() => {});
    if (!location.hash) history.replaceState(null, "", "#/overview");
    await onRoute();
    // 第一次打开先给一张欢迎卡，用户点了才开始逐步引导；?tour=1 强制重开，?tour=0 不弹（截图、演示用）
    const tourParam = parseHash().q.get("tour");
    if (tourParam === "1" || (tourParam !== "0" && safeGet("al.tourDone") !== "1")) tourWelcome();
  })();
})();
