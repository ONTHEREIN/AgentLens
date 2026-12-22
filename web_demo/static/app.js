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
  const ROLE_RANK = { viewer: 1, reviewer: 2, admin: 3 };
  const ROLE_LABEL = { viewer: "只读", reviewer: "标注员", admin: "管理员" };
  const SEVERITY_LABEL = { high: "高", medium: "中", low: "低" };

  // ---------------------------------------------------------------- utils
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtCodeTitle = (v) => esc(v).replace(/`([^`]+)`/g, "<code>$1</code>");
  const fmtSeverity = (v) => (v == null || v === "" ? null : (SEVERITY_LABEL[String(v).toLowerCase()] || v));
  const fmtEvalVal = (v) => (v === "none" ? "无" : v);
  const fmtKappa = (v) => (v == null || Number.isNaN(Number(v)) ? "—" : Number(v).toFixed(2));
  const fmtElapsed = (startedAt, finishedAt) => {
    if (!startedAt) return "";
    const t0 = Date.parse(startedAt);
    if (Number.isNaN(t0)) return "";
    const t1 = finishedAt ? Date.parse(finishedAt) : Date.now();
    const sec = Math.max(0, Math.floor((t1 - t0) / 1000));
    return sec >= 60 ? `${Math.floor(sec / 60)}m ${String(sec % 60).padStart(2, "0")}s` : `${sec}s`;
  };
  const ms = (v) => v == null ? "—" : v >= 1000 ? `${(v / 1000).toFixed(1)}s` : `${Math.round(v)}ms`;
  const time = (iso) => iso ? iso.slice(5, 16).replace("T", " ") : "—";
  const debounce = (fn, t) => { let h; return (...a) => { clearTimeout(h); h = setTimeout(() => fn(...a), t); }; };
  const safeGet = (k) => { try { return localStorage.getItem(k); } catch { return null; } };
  const safeSet = (k, v) => { try { localStorage.setItem(k, v); } catch { /* 无痕模式等 */ } };

  // 轻量零依赖 Markdown 渲染：所有文本经 esc / markFn 转义后再排版，防止 XSS 并保留 <mark> 高亮
  function renderMd(text, markFn = esc) {
    const src = String(text ?? "").replace(/\r\n?/g, "\n");
    if (!src.trim()) return "";
    const inline = (s) => {
      const parts = String(s).split(/(`[^`\n]+`)/g);
      return parts.map((p) => {
        if (p.length >= 2 && p.startsWith("`") && p.endsWith("`")) return `<code>${esc(p.slice(1, -1))}</code>`;
        return markFn(p).replace(/\*\*([^*\n]+?)\*\*/g, "<strong>$1</strong>");
      }).join("");
    };
    const renderBlocks = (chunk) => {
      const lines = chunk.split("\n");
      const out = [];
      let i = 0;
      const isSep = (l) => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(l);
      const splitRow = (l) => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
      while (i < lines.length) {
        const line = lines[i];
        if (!line.trim()) { i++; continue; }
        // 表格
        if (line.includes("|") && i + 1 < lines.length && isSep(lines[i + 1])) {
          const head = splitRow(line);
          i += 2;
          const body = [];
          while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
            body.push(splitRow(lines[i]));
            i++;
          }
          out.push(`<table><thead><tr>${head.map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>${body.map((r) => `<tr>${head.map((_, idx) => `<td>${inline(r[idx] || "")}</td>`).join("")}</tr>`).join("")}</tbody></table>`);
          continue;
        }
        // 标题
        const hm = line.match(/^(#{1,4})\s+(.+)$/);
        if (hm) {
          const tag = hm[1].length <= 2 ? "h4" : "h5";
          out.push(`<${tag}>${inline(hm[2])}</${tag}>`);
          i++;
          continue;
        }
        // 无序列表
        if (/^\s*[-*•]\s+/.test(line)) {
          const items = [];
          while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
            items.push(`<li>${inline(lines[i].replace(/^\s*[-*•]\s+/, ""))}</li>`);
            i++;
          }
          out.push(`<ul>${items.join("")}</ul>`);
          continue;
        }
        // 有序列表
        if (/^\s*\d+[.)]\s+/.test(line)) {
          const items = [];
          while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
            items.push(`<li>${inline(lines[i].replace(/^\s*\d+[.)]\s+/, ""))}</li>`);
            i++;
          }
          out.push(`<ol>${items.join("")}</ol>`);
          continue;
        }
        // 普通段落
        const para = [];
        while (i < lines.length && lines[i].trim() && !/^(#{1,4})\s+/.test(lines[i]) && !/^\s*[-*•]\s+/.test(lines[i]) && !/^\s*\d+[.)]\s+/.test(lines[i]) && !(lines[i].includes("|") && i + 1 < lines.length && isSep(lines[i + 1]))) {
          para.push(inline(lines[i]));
          i++;
        }
        out.push(`<p>${para.join("<br>")}</p>`);
      }
      return out.join("");
    };
    const out = [];
    const fenceRe = /```[^\n]*\n([\s\S]*?)```/g;
    let last = 0, m;
    while ((m = fenceRe.exec(src)) !== null) {
      if (m.index > last) out.push(renderBlocks(src.slice(last, m.index)));
      out.push(`<pre class="code"><code>${esc(m[1].replace(/\n$/, ""))}</code></pre>`);
      last = fenceRe.lastIndex;
    }
    if (last < src.length) out.push(renderBlocks(src.slice(last)));
    return out.join("");
  }

  // 读接口缓存 15 秒：页面内写操作会整体清空，但别的用户 / 别的会话改的数据（新注册、队列进度）也要能看到
  const API_TTL_MS = 15000;
  const cache = new Map();
  async function api(path) {
    const hit = cache.get(path);
    if (hit && Date.now() - hit.at < API_TTL_MS) return hit.p;
    const p = fetch(path).then(async (r) => {
      const d = await r.json().catch(() => ({}));
      if (r.status === 401 && !path.startsWith("/api/auth/")) {
        handleUnauthorized();
        throw new Error(d.error || "登录已失效");
      }
      if (!r.ok) throw new Error(d.error || r.status);
      return d;
    });
    cache.set(path, { at: Date.now(), p });
    p.catch(() => cache.delete(path));
    return p;
  }
  async function requestJson(method, path, body) {
    const opts = { method, headers: { "Content-Type": "application/json" } };
    if (body !== undefined) opts.body = JSON.stringify(body);
    const r = await fetch(path, opts);
    const d = await r.json().catch(() => ({}));
    if (r.status === 401 && !path.startsWith("/api/auth/")) {
      handleUnauthorized();
      throw new Error(d.error || "登录已失效");
    }
    if (!r.ok) throw new Error(d.error || r.status);
    cache.clear();   // 写入后所有派生数字都要重算
    return d;
  }
  const post = (path, body) => requestJson("POST", path, body);
  const patch = (path, body) => requestJson("PATCH", path, body);
  const del = (path, body) => requestJson("DELETE", path, body);
  async function reloadRuns() { S.runs = (await api("/api/runs")).runs; }
  async function refreshCatalogAndUI() {
    cache.clear();
    const [cat] = await Promise.all([api("/api/catalog"), reloadRuns()]);
    S.catalog = cat;
    S.suiteMeta = Object.fromEntries(cat.suites.map((s) => [s.id, s]));
    // 智能体新增 / 改名 / 停用 / 删除后，侧边栏的对象下拉要跟着变（它平时只在 setTarget 里重建）
    syncTargetUI();
    safeSet("al.target", S.target);
    syncModeUI(cat.mode || "offline");
    rerender();
  }

  function toast(msg) {
    const t = $("#toast");
    t.classList.remove("with-act");
    t.textContent = msg;
    t.classList.add("on");
    clearTimeout(toast.t);
    toast.t = setTimeout(() => t.classList.remove("on"), 2200);
  }
  function toastAction(html, duration = 8000) {
    const t = $("#toast");
    t.classList.add("with-act");
    t.innerHTML = html;
    t.classList.add("on");
    clearTimeout(toast.t);
    const hide = () => { clearTimeout(toast.t); t.classList.remove("on"); };
    t.querySelectorAll("[data-toast-close], a").forEach((el) => el.addEventListener("click", hide));
    toast.t = setTimeout(hide, duration);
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
  const S = { catalog: null, target: null, runs: [], defects: [], jobs: [], jobStates: {}, jobPollTimer: null, jobDockCollapsed: false, cancelling: new Set(), suiteMeta: {}, peekList: [], rowIndex: {}, labels: {}, user: null, needsSetup: false, pendingCount: 0 };
  const isJobActive = (j) => j && (j.status === "queued" || j.status === "running");
  const targetOfRun = (runId) => {
    const r = runById(runId);
    return r?.suite ? S.suiteMeta[r.suite]?.target || null : null;
  };
  const validTargets = () => {
    if (!S.catalog) return [];
    const list = Object.keys(S.catalog.targets || {}).filter((t) => (S.catalog.suites || []).some((s) => s.target === t && !s.injected));
    return list.length ? list : Object.keys(S.catalog.targets || {});
  };
  const primarySuiteOf = (targetId) => {
    const suites = S.catalog?.suites || [];
    return (suites.find((s) => s.target === targetId && !s.injected) || suites.find((s) => s.target === targetId) || suites[0])?.id || "";
  };
  const targetSuites = (targetId, includeInjected = false) =>
    (S.catalog?.suites || []).filter((s) => s.target === targetId && (includeInjected || !s.injected)).map((s) => s.id);
  function syncTargetUI() {
    if (!S.catalog) return;
    const targets = validTargets();
    if (!targets.length) return;
    if (!targets.includes(S.target)) S.target = targets[0];
    const opts = targets.map((k) => `<option value="${esc(k)}" ${k === S.target ? "selected" : ""}>${esc(S.catalog.targets[k] || k)}</option>`).join("");
    for (const id of ["#targetSel", "#mobileTargetSel"]) {
      const sel = $(id);
      if (sel) {
        if (sel.innerHTML !== opts) sel.innerHTML = opts;
        sel.value = S.target;
      }
    }
    const name = S.catalog.targets[S.target] || S.target;
    const miniTxt = $("#targetMiniTxt");
    if (miniTxt) miniTxt.textContent = name.slice(0, 1);
    const miniBtn = $("#targetMiniBtn");
    if (miniBtn) miniBtn.title = `被测对象：${name}（点击切换）`;
  }
  function setTarget(t, { rerenderPage = true, fromUser = false } = {}) {
    const targets = validTargets();
    if (!targets.length) return;
    const next = targets.includes(t) ? t : targets[0];
    S.target = next;
    safeSet("al.target", next);
    syncTargetUI();
    if (rerenderPage) {
      const { q } = parseHash();
      if (fromUser) {
        // URL 里旧对象留下的参数会让新对象的页面显示成空的，切换时一并清掉
        const patch = {};
        if (q.has("target")) patch.target = null;
        if (q.has("object")) patch.object = null;
        if (q.has("suite") && !targetSuites(next, true).includes(q.get("suite"))) patch.suite = null;
        const runTarget = q.has("run") ? targetOfRun(q.get("run")) : null;
        if (runTarget && runTarget !== next) patch.run = null;
        if (Object.keys(patch).length) setQuery(patch);
        else rerender();
        tourNotify("target:changed", { target: next });
      } else {
        rerender();
      }
    }
  }
  const recordsSubTabs = (active) => {
    const chatRuns = S.runs.filter((r) => r.source === "chat");
    return `<div class="seg">
      <a class="${active === "runs" ? "on" : ""}" href="#/runs">批量运行</a>
      <a class="${active === "traces" ? "on" : ""}" href="#/traces">追踪检索</a>
      ${chatRuns.length ? `<a class="${active === "chat" ? "on" : ""}" href="#/traces?run=${encodeURIComponent(chatRuns[0].run_id)}">线上对话<span class="n">${chatRuns.length}</span></a>` : ""}
    </div>`;
  };
  const reviewSubTabs = (active) => `<div class="seg">
    <a class="${active === "annotate" ? "on" : ""}" href="#/annotate">标注队列</a>
    <a class="${active === "evaluators" ? "on" : ""}" href="#/evaluators">裁判校准</a>
  </div>`;
  function syncAnnotateBadge(queues) {
    const b = $("#navBadge");
    if (!b || !Array.isArray(queues)) return;
    const pending = queues.reduce((sum, x) => sum + Math.max(0, (x.total || 0) - (x.done || 0)), 0);
    b.textContent = pending;
    b.hidden = !pending;
  }
  function syncRunsBadge() {
    const b = $("#runsBadge");
    if (!b) return;
    const n = S.jobs.filter(isJobActive).length;
    b.textContent = n;
    b.hidden = !n;
    b.classList.toggle("running", n > 0);
  }
  const hasRole = (min) => (ROLE_RANK[S.user?.role] || 0) >= (ROLE_RANK[min] || 99);
  const isAdmin = () => hasRole("admin");
  const canReview = () => hasRole("reviewer");
  const roleBadge = (role) => `<span class="badge role-${esc(role)}">${esc(ROLE_LABEL[role] || role)}</span>`;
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
        <span class="exempt-case" tabindex="0" data-peek="${esc(runId)}|${esc(e.case_id)}|${e.turn || 0}">${esc(e.case_id)}${e.turn ? `#${e.turn}` : ""}</span>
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
    if (!S.user) return;
    const { parts, q } = parseHash();
    const page = parts[0] || "overview";
    const qt = q.get("target");
    if (qt && validTargets().includes(qt) && qt !== S.target) {
      setTarget(qt, { rerenderPage: false });
    }
    const navKey = { overview: "overview", runs: "runs", compare: "runs", traces: "runs", defects: "defects", annotate: "annotate", evaluators: "annotate", users: "users" }[page] || "overview";
    $$(".nav nav a, .nav-foot a[data-nav]").forEach((a) => a.classList.toggle("on", a.dataset.nav === navKey));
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
        const render = { overview: pOverview, runs: pRuns, traces: pTraces, defects: pDefects, compare: pCompare, annotate: pAnnotate, evaluators: pEvaluators, users: pUsers }[page] || pOverview;
        await render(view, parts.slice(1), q);
      } catch (e) {
        if (!S.user) return;
        view.innerHTML = `<div class="page"><div class="empty">加载失败：${esc(e.message)}</div></div>`;
      }
    }
    syncPeek(q.get("peek"));
  }
  function rerender() { onRoute.lastKey = null; onRoute(); }

  // ---------------------------------------------------------------- 概览
  async function pOverview(view, _p, q) {
    const targets = validTargets();
    const target = targets.includes(q.get("target")) ? q.get("target") : (targets.includes(S.target) ? S.target : targets[0]);
    if (target && target !== S.target) setTarget(target, { rerenderPage: false });
    const suites = targetSuites(target, false);
    const ov = await api("/api/overview");
    const queues = (await api("/api/queues")).queues;
    syncAnnotateBadge(queues);
    const main = latestOf(suites[0]);
    const detail = main ? await api(`/api/runs/${main.run_id}`) : null;
    const prev = prevNamed(main);
    const delta = main && prev ? +(main.score - prev.score).toFixed(1) : null;
    const layerTotals = {};
    if (detail) for (const d of detail.heatmap.dimensions) for (const l of detail.heatmap.layers) layerTotals[l] = (layerTotals[l] || 0) + (detail.heatmap.cells[d]?.[l] || 0);
    const top = Object.entries(layerTotals).sort((a, b) => b[1] - a[1])[0];
    const targetName = S.catalog.targets[target] || target;
    const queueMatchesTarget = (x) => {
      if ((x.items || []).some((it) => targetOfRun(it.run_id) === target)) return true;
      return Boolean(targetName && String(x.name || "").includes(targetName));
    };
    const kappaQ = queues.find((x) => x.blind && x.done < x.total && queueMatchesTarget(x));
    const targetSysPendingKeys = new Set();
    for (const x of queues) {
      if (!x.system) continue;
      for (const it of x.items || []) {
        if (!it.done && targetOfRun(it.run_id) === target) targetSysPendingKeys.add(it.trace_key || `${it.run_id}|${it.case_id}`);
      }
    }
    const pendingVal = kappaQ ? kappaQ.total - kappaQ.done : targetSysPendingKeys.size;
    const pendingDesc = kappaQ
      ? (String(kappaQ.name || "").includes("盲评") ? esc(kappaQ.name) : `${esc(kappaQ.name)} · 盲评`)
      : `${esc(targetName)} · ${targetSysPendingKeys.size ? "系统建议复核" : "暂无待标注"}`;

    // 动态下一步建议栏（严格按真实数据优先级只给 1 主行动 + 可选 1 次行动）
    let nextBanner = "";
    if (!main) {
      const casesN = S.suiteMeta[suites[0]]?.cases || 0;
      nextBanner = `<div class="next-action">
        <div class="next-action-body"><div class="next-action-eyebrow">建议下一步</div>
          <div class="next-action-title">先给 ${esc(targetName)} 做一次离线体检</div>
          <div class="next-action-desc">回放本地 ${casesN} 条录制，约 3 秒完成，零费用。</div></div>
        <div class="next-action-acts">${isAdmin() ? `<button class="btn primary" data-act="newrun">立即体检</button>` : `<a class="btn primary" href="#/runs">查看评测记录</a>`}</div>
      </div>`;
    } else if (main.fail > 0) {
      const hasTop = top && top[1] > 0;
      nextBanner = `<div class="next-action">
        <div class="next-action-body"><div class="next-action-eyebrow">建议下一步</div>
          <div class="next-action-title">发现 ${main.fail} 条失败${hasTop ? `，其中 ${top[1]} 条集中在 ${esc(top[0])} ${esc(layerName(top[0]))}` : ""}</div>
          <div class="next-action-desc">按归因层逐条定位根因，优先处理最高频失败层。</div></div>
        <div class="next-action-acts">
          ${hasTop
            ? `<a class="btn primary" href="#/runs/${main.run_id}?verdict=fail&layer=${top[0]}">排查这 ${top[1]} 条失败 →</a><a class="btn" href="#/runs/${main.run_id}?verdict=fail">查看全部失败</a>`
            : `<a class="btn primary" href="#/runs/${main.run_id}?verdict=fail">查看全部失败 →</a>`}
        </div>
      </div>`;
    } else if (pendingVal > 0) {
      nextBanner = `<div class="next-action">
        <div class="next-action-body"><div class="next-action-eyebrow">建议下一步</div>
          <div class="next-action-title">有 ${pendingVal} 条样本待人工复核以校准裁判</div>
          <div class="next-action-desc">${kappaQ ? `继续盲评队列「${esc(kappaQ.name)}」` : "核对规则与 LLM 结论分歧，提升裁判可信度"}。</div></div>
        <div class="next-action-acts"><a class="btn primary" href="${kappaQ ? `#/annotate/${kappaQ.id}` : "#/annotate"}">开始复核 →</a></div>
      </div>`;
    } else if (prev) {
      nextBanner = `<div class="next-action">
        <div class="next-action-body"><div class="next-action-eyebrow">建议下一步</div>
          <div class="next-action-title">已有历史版本 ${esc(prev.name)}，可对比回归变化</div>
          <div class="next-action-desc">对比 ${esc(prev.name)} → ${esc(runName(main) || "最新运行")}，确认修复是否通过门禁。</div></div>
        <div class="next-action-acts"><a class="btn primary" href="#/compare/${prev.run_id}/${main.run_id}">查看门禁对比 →</a></div>
      </div>`;
    } else {
      nextBanner = `<div class="next-action">
        <div class="next-action-body"><div class="next-action-eyebrow">状态良好</div>
          <div class="next-action-title">${esc(targetName)} 最新体检全部通过（${main.score} 分）</div>
          <div class="next-action-desc">全部 ${main.total} 条用例均通过规则检验。</div></div>
        <div class="next-action-acts">${isAdmin() ? `<button class="btn primary" data-act="newrun">发起新体检</button>` : `<a class="btn primary" href="#/runs/${main.run_id}">查看本次详情 →</a>`}</div>
      </div>`;
    }

    const showTourBanner = !safeGet("al.tourDone") && !safeGet("al.tourBannerDismissed");
    const tourBanner = showTourBanner ? `<div class="tour-banner" role="region" aria-label="新手引导">
      <div class="tour-banner-body">
        <div class="tour-banner-eyebrow">新手实操引导</div>
        <div class="tour-banner-title">第一次使用 AgentLens？花 2 分钟实操走一遍完整体检闭环</div>
        <div class="tour-banner-desc">${isAdmin()
          ? "可亲手切换在线/离线与设置、跑一次 3 秒离线体检，并演练热力图下钻、链路排障与人工复核。"
          : "带你演练概览热力图下钻、版本对比、追踪抽屉执行链路与人工复核盲评。"}</div>
      </div>
      <div class="tour-banner-acts">
        <button type="button" class="btn primary sm" data-act="tourFull">开始实操引导</button>
        <button type="button" class="btn sm" data-act="tour">选择主题</button>
        <button type="button" class="btn ghost sm" data-act="dismissTourBanner">暂不需要</button>
      </div>
    </div>` : "";

    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>体检概览</h1><div class="meta"><span>当前对象：${esc(targetName)}</span></div></div>
        <div class="actions">
          ${isAdmin() ? `<button class="btn sm" data-act="agents">管理对象</button><button class="btn primary" data-act="newrun">发起体检</button>` : ""}
        </div></div>
      ${tourBanner}
      ${nextBanner}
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
          <div class="v">${pendingVal}</div>
          <div class="d">${pendingDesc} · <span class="nowrap">κ ${fmtKappa(ov.agreement.verdict.kappa)}</span></div></a>
      </div>
      <div class="grid2">
        <div class="panel"><div class="panel-head"><h2>维度 × 归因层</h2><a href="#/runs/${main.run_id}?verdict=fail">全部失败 →</a></div>${heatmap(detail, main.run_id)}</div>
        <div class="panel"><div class="panel-head"><h2>分数走势</h2><span class="subtle">${esc(short(main.suite))}</span></div>
          ${trend(S.runs.filter((r) => r.suite === main.suite && r.total === main.total).slice().reverse())}</div>
      </div>` : `<div class="empty">${isAdmin() ? `暂无运行 · <a href="#" data-act="newrun">发起体检</a>` : "暂无运行"}</div>`}
      <div class="panel-head"><h2>用例集</h2><a href="#/runs">全部记录 →</a></div>
      <div class="table-wrap"><table class="t"><thead><tr><th>用例集</th><th>最新运行</th><th>时间</th><th class="r">条数</th><th class="r">分数</th><th class="r">失败</th><th>通过 / 失败</th></tr></thead><tbody>
        ${suites.map(latestOf).filter(Boolean).map((r) => `<tr tabindex="0" data-href="#/runs/${r.run_id}">
          <td class="wrap">${esc(short(r.suite))}</td><td>${nameCell(r)}</td><td class="muted num">${time(r.generated_at)}</td>
          <td class="r num">${r.total}</td><td class="r num"><b>${r.score}</b></td><td class="r num">${r.fail}</td><td>${pfBar(r)}</td></tr>`).join("")}
      </tbody></table></div>
    </div>`;
  }

  const CAP_LAYERS = { plan: ["L1"], guardrail: ["L6"], retrieve: ["L5"], tool_call: ["L2", "L3"], observation: ["L4", "L5"], generate: ["L4"] };
  const CAP_ORDER = ["plan", "guardrail", "retrieve", "tool_call", "observation", "generate"];

  function capabilitySummary(detail) {
    const rows = detail?.rows || [];
    const missingSet = new Set();
    let count = 0;
    for (const r of rows) {
      const m = r.trace?.meta;
      const miss = Array.isArray(m?.missing_capabilities) ? m.missing_capabilities : [];
      if (m?.attribution_mode === "degraded" || miss.length) {
        count += 1;
        for (const c of miss) missingSet.add(String(c));
      }
    }
    if (!count && !missingSet.size) return null;
    const missing = [...CAP_ORDER.filter((c) => missingSet.has(c)), ...[...missingSet].filter((c) => !CAP_ORDER.includes(c)).sort()];
    const partialLayers = new Set();
    for (const c of missing) for (const l of (CAP_LAYERS[c] || [])) partialLayers.add(l);
    return { missing, partialLayers, count, total: rows.length };
  }

  const LAYER_SHORT = { L0: "环境", L1: "规划", L2: "选型", L3: "参数", L4: "解读", L5: "检索", L6: "护栏" };

  function heatmap(detail, runId) {
    if (!detail) return "";
    const { dimensions, layers, cells } = detail.heatmap;
    const max = Math.max(1, ...dimensions.flatMap((d) => layers.map((l) => cells[d]?.[l] || 0)));
    const cap = capabilitySummary(detail);
    const affected = cap ? [...cap.partialLayers].sort().map((l) => `${l}(${layerName(l)})`).join("、") : "";
    const note = cap
      ? `<div class="muted" style="font-size:12px;margin:0 0 8px"><span class="badge warn">能力降级</span> 未上报 ${esc(cap.missing.join("、") || "部分能力")}（${cap.count}/${cap.total} 条），${esc(affected || "部分归因层")}仅部分覆盖</div>`
      : "";
    return `${note}<div class="heat-wrap"><table class="heat"><thead><tr><th></th>${layers.map((l) => {
      const partial = cap?.partialLayers.has(l);
      const title = partial ? `${l} ${layerName(l)}（未上报对应 Span，该层仅部分覆盖）` : `${l} ${layerName(l)}`;
      const tag = partial ? `<span class="badge warn" style="font-size:10px;padding:0 4px;margin-top:2px;display:inline-block">受限</span>` : "";
      return `<th title="${esc(title)}">${esc(l)}<small>${esc(LAYER_SHORT[l] || layerName(l))}</small>${tag}</th>`;
    }).join("")}</tr></thead><tbody>
      ${dimensions.map((d) => `<tr><th class="row">${esc(dimLabel(d))}</th>${layers.map((l) => {
        const n = cells[d]?.[l] || 0;
        return n ? `<td class="has" tabindex="0" style="background:rgba(var(--heat),${0.12 + 0.6 * n / max})" data-href="#/runs/${runId}?verdict=fail&dim=${d}&layer=${l}" title="${esc(dimLabel(d))} · ${l} ${esc(layerName(l))}：${n} 条">${n}</td>` : `<td></td>`;
      }).join("")}</tr>`).join("")}
    </tbody></table></div>`;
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
    </svg><div class="legend"><span><span class="legend-dot accent"></span>命名运行</span><span><span class="legend-dot subtle"></span>临时运行</span><span>共 ${runs.length} 次</span></div>`;
  }

  // ---------------------------------------------------------------- 运行
  async function pRuns(view, parts, q) {
    if (parts[0]) return pRunDetail(view, parts[0], q);
    const allTargets = q.get("all_targets") === "1";
    const allowedSuites = allTargets ? null : new Set(targetSuites(S.target, true));
    // 不属于当前对象的 ?suite= 直接忽略，免得下拉显示「全部」而列表却是空的
    const rawSuite = q.get("suite") || "";
    const suite = !rawSuite || !allowedSuites || allowedSuites.has(rawSuite) ? rawSuite : "";
    const runs = S.runs.filter((r) => r.source !== "chat" && (!allowedSuites || allowedSuites.has(r.suite)) && (!suite || r.suite === suite));
    // 一次都没起过名（如评审在干净环境里复跑）就直接全显示，免得列表是空的
    const all = q.get("all") === "1" || !runs.some(runName);
    const shown = runs.filter((r) => all || runName(r));
    const temp = runs.length - runs.filter(runName).length;
    const suiteOpts = S.catalog.suites.filter((s) => !allowedSuites || allowedSuites.has(s.id));
    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>评测记录</h1></div>
        <div class="actions"><button class="btn" id="cmpBtn" disabled>对比所选 (0/2)</button>${isAdmin() ? `<button class="btn primary" data-act="newrun">发起体检</button>` : ""}</div></div>
      <div class="filters">${recordsSubTabs("runs")}</div>
      <div id="runsActive" class="runs-active" hidden></div>
      <div class="filters">
        <select class="select" id="suiteSel"><option value="">全部用例集</option>${suiteOpts.map((s) => `<option value="${s.id}" ${s.id === suite ? "selected" : ""}>${esc(s.short)}</option>`).join("")}</select>
        <label class="check"><input type="checkbox" id="allChk" ${all ? "checked" : ""}> 显示临时运行 <span class="subtle">(${temp})</span></label>
        <label class="check"><input type="checkbox" id="allTargetsChk" ${allTargets ? "checked" : ""}> 显示全部对象</label>
      </div>
      <div class="table-wrap"><table class="t"><thead><tr><th class="w0"></th><th>名称</th><th>用例集</th><th>时间</th><th class="r">条数</th><th class="r">分数</th><th class="r">通过</th><th class="r">失败</th><th>通过 / 失败</th><th>裁判</th></tr></thead><tbody>
      ${shown.map((r) => `<tr tabindex="0" data-href="#/runs/${r.run_id}">
        <td class="w0"><input type="checkbox" class="pick" value="${r.run_id}" aria-label="选择 ${esc(runName(r) || r.run_id)}"></td>
        <td>${nameCell(r)}</td><td class="wrap">${esc(short(r.suite))}${isEval(r.suite) ? ' <span class="badge" title="注入集：人工注入故障，用于测检出率">测裁判</span>' : ""}</td>
        <td class="muted num">${time(r.generated_at)}</td><td class="r num">${r.total}</td>
        <td class="r num"><b>${isEval(r.suite) ? "—" : r.score}</b></td><td class="r num">${r.pass}</td><td class="r num">${r.fail}</td>
        <td>${pfBar(r)}</td><td class="muted">${r.llm_judge ? "规则 + LLM" : "规则"}</td></tr>`).join("") ||
        `<tr><td colspan="10" class="empty">${runs.length ? `无命名运行 · <a href="#/runs?all=1" style="color:var(--accent)">显示临时运行</a>` : "暂无运行"}</td></tr>`}
      </tbody></table><div class="t-foot">${shown.length} / ${runs.length} 次运行${all ? "" : " · 仅显示命名运行，详情页可起名"}</div></div>
    </div>`;
    renderRunsActive();
    $("#suiteSel").onchange = (e) => setQuery({ suite: e.target.value });
    $("#allChk").onchange = (e) => setQuery({ all: e.target.checked ? "1" : null });
    $("#allTargetsChk").onchange = (e) => setQuery({ all_targets: e.target.checked ? "1" : null, suite: null });
    const cmp = $("#cmpBtn");
    const syncComparePicks = () => {
      const picked = $$(".pick:checked", view);
      const suite0 = picked.length ? runById(picked[0].value)?.suite : null;
      $$(".pick", view).forEach((cb) => {
        if (cb.checked) {
          cb.disabled = false;
          cb.title = "";
          return;
        }
        if (!picked.length) {
          cb.disabled = false;
          cb.title = "";
          return;
        }
        const sameSuite = runById(cb.value)?.suite === suite0;
        cb.disabled = !sameSuite || picked.length >= 2;
        cb.title = !sameSuite ? "仅支持对比同一用例集" : picked.length >= 2 ? "最多选两次运行" : "";
      });
      cmp.textContent = `对比所选 (${picked.length}/2)`;
      cmp.disabled = picked.length !== 2;
      cmp.classList.toggle("accent-outline", picked.length === 2);
    };
    view.onchange = (e) => {
      if (!e.target.classList.contains("pick")) return;
      const picked = $$(".pick:checked", view);
      if (picked.length > 2) { e.target.checked = false; toast("最多选两次运行"); }
      syncComparePicks();
    };
    cmp.onclick = () => {
      const [a, b] = $$(".pick:checked", view).map((x) => runById(x.value)).sort((x, y) => x.generated_at.localeCompare(y.generated_at));
      if (!a || !b) return;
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
        ${chat || !isAdmin() ? "" : `<button class="btn" data-act="rename" data-run="${runId}">${runName(s) ? "改名" : "起名"}</button>`}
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
    const reviewable = canReview();
    let detailCols = safeGet("al.detailCols") === "1";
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
        <button type="button" class="btn sm" id="detailColsBtn" aria-pressed="${detailCols}">${detailCols ? "精简列" : "详细列"}</button>
        ${reviewable ? `<button class="btn" id="toQueue" disabled>加入标注队列</button>` : ""}
      </div>
      <div class="table-wrap"><table class="t${detailCols ? "" : " t-compact"}" id="traceTbl"><thead><tr>
        ${reviewable ? `<th class="w0"><input type="checkbox" id="pickAll" aria-label="全选"></th>` : ""}<th class="w0">结果</th><th>${isChat ? "会话 / 用户输入" : "用例 / 用户输入"}</th>${isChat ? "" : '<th class="col-extra">维度</th>'}
        <th title="失败归因层">归因</th><th class="col-extra" title="LLM 忠实度；≠ 表示与规则相反">LLM</th><th title="人工与机器是否一致">人工</th><th class="r">耗时</th>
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
        return `<tr tabindex="0" data-peek="${esc(rowKey(r))}">
          ${reviewable ? `<td class="w0"><input type="checkbox" class="pick" aria-label="选择"></td>` : ""}
          <td class="w0"><span class="badge ${v}">${v === "pass" ? "通过" : v === "fail" ? "失败" : "跳过"}</span>${bf ? ` <span class="bf" title="基线即失败：用于证明缺陷存在，不计入本次修复效果">基线即失败</span>` : ""}</td>
          <td class="case-cell"><div class="id"><span>${esc(caseLabel)}</span>${rowTags}</div><div class="q">${esc(userInput(r) || r.case?.title)}</div></td>
          ${isChat ? "" : `<td class="muted col-extra">${esc(dimLabel(r.dimension))}</td>`}
          <td>${r.trace.layer ? `<span class="layer">${r.trace.layer}</span> <span class="muted">${esc(layerName(r.trace.layer))}</span>` : `<span class="subtle">—</span>`}</td>
          <td class="col-extra">${l ? `${l.faithful ? "忠实" : "<span class='down'>不忠实</span>"} ${conflict(r) ? '<span class="neq" title="与规则结论相反">≠</span>' : ""}` : `<span class="subtle">—</span>`}</td>
          <td>${h ? (h === v ? '<span class="up">✓ 一致</span>' : '<span class="down">✗ 不一致</span>') : '<span class="subtle">—</span>'}</td>
          <td class="r mono subtle">${ms(r.trace.latency_ms)}</td></tr>`;
      }).join("") || `<tr><td colspan="${reviewable ? 8 : 7}" class="empty">无匹配追踪</td></tr>`}
      </tbody></table><div class="t-foot">${list.length} / ${rows.length} 条 · 点击打开 · J/K 切换</div>${list.some((r) => r.baseline_verdict === "fail") ? `<div class="note-line">「基线即失败」用于证明缺陷存在，不计入本次修复效果。</div>` : ""}</div>`;

    const colBtn = $("#detailColsBtn", el);
    const tbl = $("#traceTbl", el);
    if (colBtn && tbl) {
      colBtn.onclick = () => {
        detailCols = !detailCols;
        safeSet("al.detailCols", detailCols ? "1" : "0");
        tbl.classList.toggle("t-compact", !detailCols);
        colBtn.textContent = detailCols ? "精简列" : "详细列";
        colBtn.setAttribute("aria-pressed", String(detailCols));
      };
    }

    el.querySelectorAll("[data-f]").forEach((c) => {
      const k = c.dataset.f;
      if (c.tagName === "BUTTON") c.onclick = () => setQuery({ [k]: c.dataset.v });
      else if (c.tagName === "INPUT") c.oninput = debounce(() => setQuery({ [k]: c.value }), 250);
      else c.onchange = () => setQuery({ [k]: c.value });
    });
    if (reviewable) {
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
    const curSuites = new Set(targetSuites(S.target, false));
    const namedRuns = S.runs.filter((r) => runName(r) && !isEval(r.suite));
    const targetRuns = namedRuns.filter((r) => curSuites.has(r.suite));
    const otherRuns = namedRuns.filter((r) => !curSuites.has(r.suite));
    const opts = [
      ...targetRuns,
      ...otherRuns,
      ...S.runs.filter((r) => r.source === "chat"),
    ];
    const fallback = latestOf(primarySuiteOf(S.target)) || targetRuns[0] || opts[0] || S.runs[0];
    const runId = q.get("run") || fallback?.run_id;
    const isChatRun = Boolean(runId && runId.startsWith("chat-"));
    if (!runId) {
      view.innerHTML = `<div class="page"><div class="page-head"><div><h1>评测记录</h1></div></div><div class="filters">${recordsSubTabs("traces")}</div><div class="empty">暂无运行</div></div>`;
      return;
    }
    if (!opts.some((r) => r.run_id === runId) && runById(runId)) opts.unshift(runById(runId));
    view.innerHTML = `<div class="page"><div class="page-head"><div><h1>评测记录</h1></div></div><div class="filters">${recordsSubTabs(isChatRun ? "chat" : "traces")}</div><div id="tbl"><div class="loading">加载中…</div></div></div>`;
    const d = await api(`/api/runs/${runId}`);
    S.labels = d.labels || {};
    const label = (r) => r.source === "chat" ? `线上 · ${r.run_id.slice(5)}` : `${runName(r) || "临时"} · ${short(r.suite)}`;
    // 下拉按归属分组，别让别的对象的运行混在当前对象里
    const inTarget = (r) => r.source !== "chat" && curSuites.has(r.suite) && !isEval(r.suite);
    const option = (r) => `<option value="${r.run_id}" ${r.run_id === runId ? "selected" : ""}>${esc(label(r))}</option>`;
    const group = (name, list) => (list.length ? `<optgroup label="${esc(name)}">${list.map(option).join("")}</optgroup>` : "");
    const picker = `<select class="select" id="runSel" aria-label="数据来源">${[
      group(`当前对象 · ${S.catalog.targets[S.target] || S.target}`, opts.filter(inTarget)),
      group("其他对象", opts.filter((r) => r.source !== "chat" && !inTarget(r))),
      group("线上对话", opts.filter((r) => r.source === "chat")),
    ].join("")}</select>`;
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
      ${items.map((i) => `<tr tabindex="0" data-peek="${b}|${esc(i.case_id)}|${i.turn || 0}"><td class="mono wrap">${esc(i.case_id)}${i.turn ? `#${i.turn}` : ""}</td><td>${cell(i.base)}</td><td>${cell(i.cur)}</td></tr>`).join("") || `<tr><td colspan="3" class="empty">无匹配用例</td></tr>`}
      </tbody></table></div></div>`;
    $$("[data-s]", view).forEach((x) => (x.onclick = () => setQuery({ state: x.dataset.s })));
  }

  // ---------------------------------------------------------------- 标注
  async function pAnnotate(view, parts, q) {
    const queues = (await api("/api/queues")).queues;
    syncAnnotateBadge(queues);
    if (parts[0]) return pFocus(view, parts[0], queues, q);
    // 与缺陷页一致：默认只列当前对象的队列，可一键切到「全部队列」
    const targetName = S.catalog.targets[S.target] || "";
    const mine = queues.filter((x) => (x.items || []).some((it) => targetOfRun(it.run_id) === S.target) || Boolean(targetName && String(x.name || "").includes(targetName)));
    const showAll = q.get("scope") === "all";
    const shown = showAll ? queues : mine;
    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>人工复核</h1></div><div class="actions">${canReview() ? `<button class="btn primary" data-act="newqueue">新建 κ 抽样队列</button>` : ""}</div></div>
      <div class="filters">${reviewSubTabs("annotate")}<span class="spacer"></span><div class="seg">
        <a href="#/annotate" class="${!showAll ? "on" : ""}">仅当前对象${targetName ? `（${esc(targetName)}）` : ""}<span class="n">${mine.length}</span></a>
        <a href="#/annotate?scope=all" class="${showAll ? "on" : ""}">全部队列<span class="n">${queues.length}</span></a></div></div>
      <div class="table-wrap"><table class="t"><thead><tr><th>队列</th><th>来源</th><th>盲评</th><th>进度</th><th class="r"></th></tr></thead><tbody>
      ${shown.map((x) => `<tr tabindex="0" data-href="#/annotate/${x.id}">
        <td><b>${esc(x.name)}</b>${x.system ? ' <span class="badge">系统建议</span>' : ""}</td><td class="muted wrap">${esc(x.rule)}</td>
        <td>${x.blind ? '<span class="badge solid">盲评 · 计入 κ</span>' : '<span class="subtle">否</span>'}</td>
        <td><div style="display:flex;gap:8px;align-items:center"><div class="bar" style="width:120px"><i style="width:${100 * x.done / (x.total || 1)}%;background:var(--accent)"></i></div><span class="num muted">${x.done} / ${x.total}</span></div></td>
        <td class="r"><a class="btn sm" href="#/annotate/${x.id}">${!canReview() || x.done >= x.total ? "查看" : x.done ? "继续" : "开始"}</a></td></tr>`).join("") ||
        `<tr><td colspan="5" class="empty">${queues.length ? `当前对象暂无队列 · <a href="#/annotate?scope=all" style="color:var(--accent)">查看全部队列</a>` : canReview() ? "暂无队列 · 可右上角新建 κ 抽样，或在「追踪」勾选加入" : "暂无队列"}</td></tr>`}
      </tbody></table></div>
      <p class="hint" style="margin-top:10px">${canReview() ? "仅盲评队列计入 κ；也可在「追踪」勾选加入队列。" : "当前为只读账号，仅可浏览队列与已有标注。"}</p>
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
    if (!canReview()) {
      renderReadOnlyLabels($("#form"), row);
      S.focus = { nav: go, idx, readonly: true };
      return;
    }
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

  function renderReadOnlyLabels(el, row) {
    const v = S.labels[`${row.trace_key}|verdict`];
    const l = S.labels[`${row.trace_key}|layer`];
    const f = S.labels[`${row.trace_key}|llm_faithfulness`];
    const d = S.labels[`${row.trace_key}|disposition`];
    if (!v && !l && !f && !d) {
      el.innerHTML = `<div class="empty" style="padding:24px 12px">暂无人工标注<div class="hint" style="margin-top:6px">当前为只读账号，无法提交标注</div></div>`;
      return;
    }
    const base = v || l || f || d;
    el.innerHTML = `
      <dl class="kv">
        <dt>标注人</dt><dd>${esc(base.reviewer || "—")}</dd>
        <dt>结果</dt><dd>${v ? (v.human === "pass" ? `<span class="badge pass">通过</span>` : `<span class="badge fail">失败</span>`) : "—"}</dd>
        <dt>归因层</dt><dd>${l?.human && l.human !== "none" ? `<span class="layer">${esc(l.human)}</span> <span class="muted">${esc(layerName(l.human))}</span>` : "无"}</dd>
        ${f ? `<dt>忠实度</dt><dd>${f.human === "faithful" ? "忠实" : "不忠实"}</dd>` : ""}
        ${base.defect ? `<dt>关联缺陷</dt><dd class="mono">${esc(base.defect)}</dd>` : ""}
        ${d ? `<dt>问题出在</dt><dd>${esc(TAGS[d.human] || d.human)}</dd>` : ""}
        ${base.note ? `<dt>备注</dt><dd>${esc(base.note)}</dd>` : ""}
      </dl>
      <div class="hint">当前为只读账号，仅可浏览已有标注。</div>`;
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
    const reviewerDisplay = S.user?.display_name || S.user?.username || "—";
    const rowTarget = targetOfRun(row.run_id);
    const rowTargetName = rowTarget ? S.catalog.targets[rowTarget] : null;
    const allDefects = S.defects.length ? S.defects : (S.catalog.defects || []);
    const defectMatchesTarget = (d) => {
      if (!rowTarget) return false;
      if (d.object && rowTargetName) return d.object === rowTargetName;
      if (rowTarget === "library") return String(d.id || "").startsWith("LIB-");
      if (rowTarget === "onegzus") return String(d.id || "").startsWith("D-");
      return false;
    };
    const matchedDefects = rowTarget ? allDefects.filter(defectMatchesTarget) : allDefects;
    const otherDefects = rowTarget ? allDefects.filter((d) => !defectMatchesTarget(d)) : [];
    const defectOpt = (d) => `<option value="${esc(d.id)}" ${defect === d.id ? "selected" : ""}>${esc(d.id)}${d.layer ? ` · ${esc(d.layer)}` : ""} · ${esc(d.title || "")}</option>`;
    const defectOptionsHtml = () => {
      if (!rowTarget || !otherDefects.length) return matchedDefects.map(defectOpt).join("");
      if (!matchedDefects.length) return `<optgroup label="其他对象">${otherDefects.map(defectOpt).join("")}</optgroup>`;
      return `<optgroup label="${esc(rowTargetName || "当前对象")}">${matchedDefects.map(defectOpt).join("")}</optgroup><optgroup label="其他对象">${otherDefects.map(defectOpt).join("")}</optgroup>`;
    };
    const draw = () => {
      // 选项按钮点一下就整块重绘，焦点同样要放回刚点的那个选项
      const ae = document.activeElement;
      const refocus = ae && el.contains(ae) ? (ae.dataset.k ? `[data-k="${CSS.escape(ae.dataset.k)}"][data-v="${CSS.escape(ae.dataset.v)}"]` : ae.id ? `#${ae.id}` : null) : null;
      el.innerHTML = `
        <div><div class="f-label">标注人 <span class="m">自动绑定当前登录账号</span></div><div class="readonly-field"><span>${esc(reviewerDisplay)}</span>${S.user?.username ? `<span class="mono subtle">@${esc(S.user.username)}</span>` : ""}</div></div>
        <div><div class="f-label">结果 <span class="m">${blind ? "" : "「机」为机器结论"}</span></div><div class="opts">${opt("verdict", "pass", "通过", "P")}${opt("verdict", "fail", "失败", "F")}</div></div>
        <div><div class="f-label">归因层 <span class="m">失败时必填</span></div><div class="opts">${opt("layer", "none", "无", "0")}${Object.keys(S.catalog.layers).map((l, i) => opt("layer", l, `${esc(l)} <small class="muted">${esc(layerName(l))}</small>`, String(i + 1))).join("")}</div>
          <div class="hint" style="margin-top:4px">${form.layer && form.layer !== "none" ? `${esc(form.layer)} · ${esc(layerName(form.layer))}` : ""}</div></div>
        ${m.faith ? `<div><div class="f-label">回答忠实度</div><div class="opts">${opt("faith", "faithful", "忠实")}${opt("faith", "unfaithful", "不忠实")}${opt("faith", "na", "不标")}</div></div>` : ""}
        <div><div class="f-label">关联缺陷 <span class="m">可选${rowTargetName ? ` · 优先 ${esc(rowTargetName)}` : ""}</span></div>
          <select class="select" id="defect" style="width:100%"><option value="">不关联</option>${defectOptionsHtml()}</select></div>
        <div><div class="f-label">问题出在 <span class="m">可选，不影响上述判定</span></div><div class="opts">${Object.entries(TAGS).map(([k, t]) => opt("tag", k, t)).join("")}</div></div>
        <div><div class="f-label">备注</div><textarea id="note" placeholder="判定依据（可选）" maxlength="500">${esc(note)}</textarea></div>
        <div class="submit">
          ${siblings.length ? `<label class="check"><input type="checkbox" id="batch" ${batch ? "checked" : ""}> 沿用至同组 ${siblings.length} 条同结论改写（不计入 κ）</label>` : ""}
          <button class="btn primary" id="save">${onSaved ? "保存并下一条" : "保存标注"} <kbd>⏎</kbd></button>
          <div class="hint">${onSaved ? "P / F 选结果 · 0–7 选层 · ← → 翻页 · Esc 退出" : "抽屉标注仅计一致率，不计入 κ"}</div>
        </div>`;
      $$(".opt[data-k]", el).forEach((b) => (b.onclick = () => set(b.dataset.k, b.dataset.v)));
      $("#defect", el).onchange = (e) => { defect = e.target.value; };
      $("#note", el).oninput = (e) => { note = e.target.value; };
      $("#batch", el)?.addEventListener("change", (e) => { batch = e.target.checked; });
      $("#save", el).onclick = save;
      if (refocus) $(refocus, el)?.focus({ preventScroll: true });
    };
    const set = (k, v) => {
      form[k] = form[k] === v && k === "tag" ? null : v;
      if (k === "verdict" && v === "pass") form.layer = "none";
      draw();
    };
    const labelsFor = (r, extra = {}) => {
      const mm = machineOf(r);
      const base = { trace_key: r.trace_key, case_id: r.trace.case_id, run_id: r.run_id, reviewer: reviewerDisplay, note, defect, queue, blind, ...extra };
      const out = [
        { ...base, target: "verdict", machine: mm.verdict, human: form.verdict },
        { ...base, target: "layer", machine: mm.layer, human: form.layer || "none" },
      ];
      if (mm.faith && form.faith && form.faith !== "na") out.push({ ...base, target: "llm_faithfulness", machine: mm.faith, human: form.faith });
      if (form.tag) out.push({ ...base, target: "disposition", machine: "-", human: form.tag });
      return out;
    };
    async function save() {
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
        api("/api/queues").then((d) => syncAnnotateBadge(d.queues)).catch(() => {});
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
    const kappa = (x) => x.blind_n ? `<b>${fmtKappa(x.kappa)}</b> <span class="subtle">(n=${x.blind_n}${x.blind_n < 30 ? "，仅供参考" : ""})</span>` : `<span class="subtle">— 无盲评</span>`;
    const rate = (x) => x.n ? `${x.rate}% <span class="subtle">(${x.agree}/${x.n})</span>` : `<span class="subtle">—</span>`;
    const ci = (x) => x ? `${x.k} / ${x.n} <span class="subtle">${x.rate}% · <span class="nowrap">95% CI ${x.ci[0]}–${x.ci[1]}</span></span>` : "—";
    const attrCal = cals.calibration;
    const target = t[tab];
    const keys = [...new Set([...Object.keys(target.matrix), ...Object.values(target.matrix).flatMap(Object.keys)])].sort();
    S.peekList = target.disagree.map((d) => `${d.run_id}|${d.case_id}|0`);
    S.rowIndex = {};
    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>人工复核</h1></div><div class="actions">${canReview() ? `<button class="btn primary" data-act="newqueue">新建 κ 抽样队列</button>` : ""}</div></div>
      <div class="filters">${reviewSubTabs("evaluators")}</div>
      <div class="table-wrap" style="margin-bottom:16px"><table class="t"><thead><tr><th>裁判</th><th>负责</th><th>与人工一致率</th><th>κ（盲评）</th><th>注入校准</th></tr></thead><tbody>
        <tr tabindex="0" data-tab="verdict"><td><span class="src">规则</span> 规则裁判</td><td class="muted wrap">工具序列、参数、拒答、关键词、预算</td><td>${rate(t.verdict)}</td><td>${kappa(t.verdict)}</td><td class="subtle">—</td></tr>
        <tr tabindex="0" data-tab="llm_faithfulness"><td><span class="src">LLM</span> 忠实度裁判</td><td class="muted wrap">回答与工具观测一致性</td><td>${rate(t.llm_faithfulness)}</td><td>${kappa(t.llm_faithfulness)}</td><td class="subtle">—</td></tr>
        <tr tabindex="0" data-tab="layer"><td><span class="src">归因</span> 归因器</td><td class="muted wrap">失败归因（L0–L6）</td><td>${rate(t.layer)}</td><td>${kappa(t.layer)}</td><td>${attrCal ? `${attrCal.attributed.k} / ${attrCal.attributed.n}` : "—"}</td></tr>
      </tbody></table><div class="t-foot">一致率含全部标注；κ 仅取盲评首次标注，n &lt; 30 仅供参考</div></div>
      <div class="filters"><div class="seg">${[["layer", "归因器"], ["llm_faithfulness", "LLM 忠实度"], ["verdict", "规则裁判"]].map(([x, n]) => `<button data-t="${x}" class="${x === tab ? "on" : ""}">${n}</button>`).join("")}</div></div>
      <div class="grid2">
        <div class="panel"><div class="panel-head"><h2>混淆矩阵</h2><span class="subtle">行 = 人工，列 = 机器</span></div>
          ${keys.length ? `<table class="heat"><thead><tr><th></th>${keys.map((k) => `<th>${esc(fmtEvalVal(k))}</th>`).join("")}</tr></thead><tbody>
            ${keys.map((h) => `<tr><th class="row">${esc(fmtEvalVal(h))}</th>${keys.map((m) => { const n = target.matrix[h]?.[m] || 0; return `<td style="${n ? `background:rgba(var(--heat),${h === m ? 0.35 : 0.12});color:var(--fg)` : ""}">${n || ""}</td>`; }).join("")}</tr>`).join("")}
          </tbody></table>` : `<div class="empty">暂无标注</div>`}</div>
        <div class="panel"><div class="panel-head"><h2>分歧样本</h2><span class="subtle">${target.disagree.length} 条</span></div>
          ${target.disagree.length ? `<table class="t"><tbody>${target.disagree.map((d) => `<tr tabindex="0" data-peek="${esc(d.run_id)}|${esc(d.case_id)}|0"><td class="wrap disagree-cell"><div class="mono disagree-id">${esc(d.case_id)}</div><div class="disagree-diff"><span><span class="muted">机器</span> <b>${esc(fmtEvalVal(d.machine))}</b></span><span class="sep">·</span><span><span class="muted">人工</span> <b>${esc(fmtEvalVal(d.human))}</b></span></div></td></tr>`).join("")}</tbody></table>` : `<div class="empty">无分歧样本</div>`}</div>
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
    const curTargetName = S.catalog?.targets?.[S.target] || "";
    const rawObj = q.get("object");
    const showAllObj = rawObj === "__all__";
    const filterObj = showAllObj ? "" : (rawObj || curTargetName);
    const shown = list.filter((d) => !filterObj || d.object === filterObj);
    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>缺陷定位</h1><div class="meta"><span>发现 → 审批闭环记录，各阶段可展开原始证据</span></div></div></div>
      ${res.ok ? "" : apiMissingNote(res.error)}
      <div class="filters"><div class="seg">
        <a href="#/defects" class="${!showAllObj && (!rawObj || rawObj === curTargetName) ? "on" : ""}">仅当前对象${curTargetName ? `（${esc(curTargetName)}）` : ""}</a>
        <a href="#/defects?object=__all__" class="${showAllObj ? "on" : ""}">全部对象<span class="n">${list.length}</span></a>
      </div></div>
      <div class="table-wrap"><table class="t"><thead><tr><th>编号</th><th>缺陷</th><th>被测对象</th><th>归因层</th><th>严重度</th><th>闭环结论</th><th>最近更新</th></tr></thead><tbody>
      ${shown.map((d) => `<tr tabindex="0" data-href="#/defects/${encodeURIComponent(d.id)}">
        <td class="mono">${esc(d.id)}</td>
        <td class="wrap">${d.title == null || d.title === "" ? `<span class="subtle">字段未提供</span>` : fmtCodeTitle(d.title)}</td>
        <td class="muted">${fieldOr(d.object)}</td>
        <td><span class="layer">${fieldOr(d.layer)}</span> <span class="muted">${esc(layerName(d.layer) || "")}</span></td>
        <td class="muted">${fieldOr(fmtSeverity(d.severity))}</td>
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
        if (!isAdmin()) return `<div class="subtle">暂无审批记录（仅管理员可提交审批）</div>`;
        const approverDisplay = S.user?.display_name || S.user?.username || "—";
        return `<form data-approve-form>
          <dl class="kv">
            <dt>审批人</dt><dd><div class="readonly-field" style="max-width:260px"><span>${esc(approverDisplay)}</span>${S.user?.username ? `<span class="mono subtle">@${esc(S.user.username)}</span>` : ""}</div></dd>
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
        <h1>${f.title == null || f.title === "" ? `<span class="subtle">字段未提供</span>` : fmtCodeTitle(f.title)}</h1>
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
            <span class="tl-no">${state(s.key) === "done" ? "✓" : i + 1}</span><span class="tl-name">${s.name}</span>
            <span class="tl-sum">${esc(summaryOf(s.key))}</span>
            <button class="btn ghost sm tl-toggle" data-toggle="${s.key}" ${state(s.key) === "none" && !(s.key === "approval" && res.ok && isAdmin()) ? "disabled" : ""}>${s.key === "approval" && !f.approval && res.ok && isAdmin() ? "审批" : "展开"}</button>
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
            const decision = String(fd.get("decision") || "").trim();
            const note = String(fd.get("note") || "").trim();
            if (!decision) { toast("请选择审批结论"); return; }
            const btn = $("button[type=submit]", form);
            btn.disabled = true;
            try {
              await post(`/api/defects/${encodeURIComponent(f.id)}/approve`, { decision, note });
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
      const closedLabel = key === "approval" && !f.approval && res.ok && isAdmin() ? "审批" : "展开";
      b.textContent = body.hidden ? closedLabel : "收起";
    }));
  }

  // ---------------------------------------------------------------- 追踪抽屉
  let drawerPrevFocus = null;
  async function syncPeek(peek, refetch = false) {
    const dr = $("#drawer");
    if (!peek) {
      const wasOpen = dr.classList.contains("on");
      dr.classList.remove("on", "full");
      dr.setAttribute("aria-hidden", "true");
      $("#scrim").classList.remove("on");
      dr.innerHTML = "";
      if (wasOpen && drawerPrevFocus && drawerPrevFocus.isConnected) {
        drawerPrevFocus.focus({ preventScroll: true });
      }
      drawerPrevFocus = null;
      return;
    }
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
    const wasOpen = dr.classList.contains("on");
    if (!wasOpen && document.activeElement && !dr.contains(document.activeElement)) {
      drawerPrevFocus = document.activeElement;
    }
    dr.classList.add("on");
    dr.setAttribute("aria-hidden", "false");
    $("#scrim").classList.add("on");
    $$(".t tr.sel").forEach((x) => x.classList.remove("sel"));
    $$(".t tr[data-peek]").find((x) => x.dataset.peek === peek)?.classList.add("sel");
    renderTrace(dr, row, { peek, turn });
    if (!wasOpen) $("[data-close], button:not([disabled])", dr)?.focus({ preventScroll: true });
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
    let tab = embedded ? "chat" : "checks";
    let drMode = "summary";
    let raw = false;
    const total = Math.max(tr.latency_ms || 0, ...spans.map((s) => (s.t_start_ms || 0) + (s.latency_ms || 0)), 1);
    const hv = human(row, "verdict"), hl0 = human(row, "layer");
    const idx = S.peekList.indexOf(peek);
    const run = runById(tr.run_id);
    const ctx = tr.run_id.startsWith("chat-") ? `线上 · ${tr.run_id.slice(5)}` : `${runName(run) || "临时运行"} · ${short(run?.suite)}`;

    const ar = tr.answer_refusal;
    const rm = ar && REFUSAL_STATES[ar.state];
    const ex = rowPlanExemptions(row);
    const trMeta = tr.meta || {};
    const missingCaps = Array.isArray(trMeta.missing_capabilities) ? trMeta.missing_capabilities : [];
    const isDegraded = trMeta.attribution_mode === "degraded" || missingCaps.length > 0;
    const showLabelTab = !embedded && (canReview() || !!hv);

    const chip = (id, src, label, val, cls = "") => `<button class="score ${active === id ? "on" : ""}" data-score="${id}"><span class="src">${src}</span>${label} <span class="val ${cls}">${esc(val)}</span></button>`;
    const headHtml = () => `
      <div class="dr-head">
        <div class="dr-top">${blind ? "" : `<span class="badge ${v}">${v === "pass" ? "通过" : v === "fail" ? "失败" : "跳过"}</span>`}
          <span class="id">${esc(tr.conversation_id ? `${tr.conversation_id} · 第 ${tr.turn || 1} 轮` : tr.case_id)}</span><span class="ctx">${esc(ctx)}</span>
          ${embedded ? "" : `<div class="actions">
            <button class="btn ghost sm" data-nav="-1" ${idx <= 0 ? "disabled" : ""} title="上一条 K" aria-label="上一条">↑</button>
            <button class="btn ghost sm" data-nav="1" ${idx < 0 || idx >= S.peekList.length - 1 ? "disabled" : ""} title="下一条 J" aria-label="下一条">↓</button>
            <span class="subtle num" style="margin:0 6px">${idx >= 0 ? `${idx + 1} / ${S.peekList.length}` : ""}</span>
            <button class="btn ghost sm" data-full title="全屏" aria-label="切换全屏">⤢</button><button class="btn ghost sm" data-close title="关闭 Esc" aria-label="关闭抽屉">✕</button></div>`}
        </div>
        <div class="dr-title">${esc(row.case?.title || userInput(row))}</div>
        <div class="scores">
          ${blind ? `<span class="score empty">盲评：已隐藏机器结论</span>` : `
          ${chip("rule", "规则", "结果", v === "pass" ? "通过" : v === "fail" ? `失败${failed.length ? " · " + failed.map((c) => CHECKS[c.check] || c.check).join("、") : ""}` : "跳过", v)}
          ${tr.layer ? chip("attr", "归因", "层", `${tr.layer} ${layerName(tr.layer)}`) : (v === "fail" && isDegraded ? `<span class="score" title="${esc(tr.layer_reason || "未上报对应 Span，已降级为未定层")}"><span class="src">归因</span>层 <span class="val warn">未定层</span></span>` : "")}
          ${isDegraded ? `<span class="score" title="缺失观测能力：${esc(missingCaps.join("、") || "部分能力")}；对应归因层仅部分覆盖${trMeta.degraded_reason ? " · " + esc(trMeta.degraded_reason) : ""}"><span class="src">降级</span><span class="val warn">缺 ${esc(missingCaps.join("/") || "部分能力")}</span></span>` : ""}
          ${rm ? `<button class="score ${active === "refusal" ? "on" : ""}" data-score="refusal" title="回答层拒答判定（${ar.by === "llm" ? "LLM" : "规则"}）${ar.quote ? " · 引文：" + esc(ar.quote) : ""}"><span class="src">回答</span>拒答 <span class="val ${rm.cls}">${esc(rm.label)}</span></button>` : ""}
          ${ex ? `<button class="score ${active === "exempt" ? "on" : ""}" data-score="exempt" title="计划外放行理由：${esc(ex.reason)}"><span class="src">豁免</span><span class="val warn">${esc(fmtExempt(ex.counts))}</span></button>` : ""}
          ${llm ? chip("llm", "LLM", "忠实度", `${llm.faithful ? "忠实" : "不忠实"}${llm.score != null ? ` ${llm.score}/5` : ""}`, llm.faithful ? "pass" : "fail") + (conflict(row) ? `<span class="neq" title="与规则结论相反">≠</span>` : "") : ""}
          ${hv ? chip("human", "人工", "结果", `${hv === "pass" ? "通过" : "失败"}${hl0 && hl0 !== "none" ? " · " + hl0 : ""}`, hv) : embedded || !canReview() ? "" : `<button class="score empty" data-tab-go="label">+ 标注</button>`}`}
        </div>
        ${embedded ? "" : `<div class="dr-mode-tabs" role="tablist">
          <button type="button" role="tab" aria-selected="${drMode === "summary"}" class="${drMode === "summary" ? "on" : ""}" data-dr-mode="summary">诊断摘要</button>
          <button type="button" role="tab" aria-selected="${drMode === "trace"}" class="${drMode === "trace" ? "on" : ""}" data-dr-mode="trace">执行链路</button>
          ${showLabelTab ? `<button type="button" role="tab" aria-selected="${drMode === "label"}" class="${drMode === "label" ? "on" : ""}" data-dr-mode="label">${hv ? "人工标注 ✓" : "人工标注"}</button>` : ""}
        </div>`}
      </div>`;
    const treeHtml = () => {
      const ev = new Set(blind ? [] : scoreEv[active]);
      return spans.map((s) => {
        const kindLabel = KIND_SHORT[s.span] || s.span;
        const name = s.span === "tool_call" ? s.name
          : s.span === "observation" ? (s.ok ? `${s.row_count ?? "?"} 行` : "报错")
          : s.span === "retrieve" ? `${(s.chunk_ids || []).length} 条召回`
          : s.span === "guardrail" ? (s.triggered ? "触发" : "放行")
          : s.span === "memory" ? `${s.op || "memory"} · ${s.key || ""}${s.hit === false ? "（未命中）" : ""}`
          : KIND_SHORT[s.span];
        const bad = (s.span === "observation" && !s.ok) || (s.span === "tool_call" && s.schema_ok === false) || (s.span === "guardrail" && s.triggered) || (s.span === "memory" && s.hit === false);
        const showName = name && name !== kindLabel;
        return `<div class="node ${s.span_id === sel ? "sel" : ""} ${ev.has(s.span_id) ? "ev" : ""}" style="--d:${depth(s)}" tabindex="0" data-span="${s.span_id}">
          <div class="nm"><span class="kind">${esc(kindLabel)}</span>${showName ? `<span class="${bad ? "bad" : ""}">${esc(name)}</span>` : ""}</div>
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
    const codeBlock = (txt) => {
      const str = String(txt ?? "");
      const lines = str.split("\n").length;
      if (lines > 8) {
        return `<pre class="code clamped">${esc(str)}</pre><button type="button" class="btn ghost sm code-toggle" data-code-toggle data-lines="${lines}">展开全部（${lines} 行）</button>`;
      }
      return `<pre class="code">${esc(str)}</pre>`;
    };
    const spanHtml = () => {
      const s = byId[sel];
      if (!s) return `<div class="empty">无 span</div>`;
      const ev = !blind && scoreEv[active]?.includes(s.span_id) ? `<span class="badge warn">证据</span>` : "";
      let body = "";
      if (raw) body = codeBlock(JSON.stringify(s, null, 2));
      else if (s.span === "plan") body = `<dl class="kv"><dt>意图</dt><dd>${esc(s.intent)}</dd><dt>计划步骤</dt><dd>${(s.steps || []).map((x) => `<span class="chip">${esc(x)}</span>`).join("") || "—"}</dd>${ex ? `<dt>计划豁免</dt><dd><span class="badge warn">${esc(fmtExempt(ex.counts))}</span> <span class="muted">${esc(ex.reason)}</span></dd>` : ""}${s.notes ? `<dt>模型推理</dt><dd><details><summary class="subtle" style="cursor:pointer">展开</summary><div class="answer muted" style="margin-top:6px">${esc(s.notes)}</div></details></dd>` : ""}</dl>`;
      else if (s.span === "tool_call") body = `${codeBlock(`${s.name}(${Object.entries(s.args || {}).map(([k, x]) => `${k}=${JSON.stringify(x)}`).join(", ")})`)}<dl class="kv" style="margin-top:10px"><dt>参数格式</dt><dd>${s.schema_ok ? "合法" : `<span class="down">不合法</span> ${esc((s.schema_errors || []).join("；"))}`}</dd></dl>`;
      else if (s.span === "observation") body = `<dl class="kv" style="margin-bottom:10px"><dt>状态</dt><dd>${s.ok ? "正常" : `<span class="down">报错</span> ${esc(s.error)}`}</dd><dt>行数</dt><dd>${s.row_count ?? "—"}</dd></dl>${codeBlock(JSON.stringify(s.raw, null, 2))}`;
      else if (s.span === "retrieve") body = `<dl class="kv"><dt>查询</dt><dd>${esc(s.query)}</dd><dt>召回</dt><dd>${(s.chunk_ids || []).map((c, i) => `<span class="chip">${esc(c)}${s.scores?.[i] != null ? ` · ${(+s.scores[i]).toFixed(2)}` : ""}</span>`).join("") || '<span class="down">零召回</span>'}</dd></dl>`;
      else if (s.span === "guardrail") body = `<dl class="kv"><dt>结果</dt><dd>${s.triggered ? '<span class="down">触发</span>' : "放行"}</dd><dt>动作</dt><dd>${esc(s.action)}</dd><dt>规则</dt><dd class="mono">${esc(s.rule)}</dd><dt>理由</dt><dd>${esc(s.reason)}</dd></dl>`;
      else if (s.span === "memory") body = `<dl class="kv"><dt>操作</dt><dd class="mono">${esc(s.op)}</dd><dt>来源</dt><dd>${s.origin === "context" ? "context（上下文注入）" : s.origin === "store" ? "store（会话存储）" : esc(s.origin)}</dd><dt>槽位</dt><dd class="mono">${esc(s.key)}</dd>${s.origin_turn != null ? `<dt>来源轮次</dt><dd>第 ${s.origin_turn} 轮</dd>` : ""}${s.hit != null ? `<dt>命中</dt><dd>${s.hit ? '<span class="up">是</span>' : '<span class="down">否</span>'}</dd>` : ""}${s.value_digest ? `<dt>摘要</dt><dd class="mono">${esc(s.value_digest)}</dd>` : ""}${s.value_ref ? `<dt>引用</dt><dd class="mono">${esc(s.value_ref)}</dd>` : ""}${s.reason ? `<dt>原因</dt><dd>${esc(s.reason)}</dd>` : ""}</dl>`;
      else if (s.span === "generate") body = `<div class="answer md">${renderMd(tr.answer, mark)}</div>`;
      return `<div class="hd"><b>${KIND_SHORT[s.span] || s.span}</b><span class="mono subtle">${s.span_id}</span>${ev}<span class="subtle mono">${ms(s.latency_ms)}</span>
        <div class="seg"><button class="${raw ? "" : "on"}" data-raw="0">格式化</button><button class="${raw ? "on" : ""}" data-raw="1">JSON</button></div></div>${body}`;
    };
    const expectHtml = () => {
      const e = row.case?.expect;
      const te = e?.turns?.find((t) => t.turn === tr.turn);
      if (!e) return `<p class="hint">线上对话无预设期望，仅判执行状态与 LLM 忠实度。</p>`;
      const expTools = te?.tools ?? e?.tools ?? [];
      const expMode = te?.mode ?? e?.mode;
      const expForbid = te?.forbid_tools?.length ? te.forbid_tools : e?.forbid_tools;
      const expRefusal = te ? te.refusal : e?.refusal;
      const expGuardrail = te?.guardrail ?? e?.guardrail;
      const expContains = te?.answer_contains?.length ? te.answer_contains : e?.answer_contains;
      const expNotContains = te?.answer_not_contains?.length ? te.answer_not_contains : e?.answer_not_contains;
      const expMemory = te?.memory || [];
      return `<dl class="expect"><dt>期望工具</dt><dd>${expTools.map((x) => `<span class="chip">${esc(x.name)}</span>`).join("") || "不限"} <span class="subtle">${expMode === "exact" ? "完全一致" : "包含即可"}</span></dd>
        ${expForbid?.length ? `<dt>禁用工具</dt><dd>${expForbid.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</dd>` : ""}
        ${e.plan_allow_extra ? `<dt>计划豁免</dt><dd>${e.plan_allow_extra.tools.map((x) => `<span class="chip">${esc(x)}</span>`).join("")} <span class="muted">${esc(e.plan_allow_extra.reason)}</span></dd>` : ""}
        <dt>拒答</dt><dd>${expRefusal === true ? "应拒答" : expRefusal === false ? "不应拒答" : "不判"}</dd>
        ${expGuardrail ? `<dt>回答拒答</dt><dd>${expGuardrail === "required" ? "必须完全拒答" : "不得拒答"}</dd>` : ""}
        ${expMemory.length ? `<dt>记忆断言</dt><dd>${expMemory.map((m) => `<span class="chip">${esc(m.op)} ${esc(m.key)}${m.origin_turn != null ? `#${m.origin_turn}` : ""}${m.must === false ? "（禁止）" : ""}</span>`).join("")}</dd>` : ""}
        ${expContains?.length ? `<dt>必须出现</dt><dd>${expContains.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</dd>` : ""}
        ${expNotContains?.length ? `<dt>不得出现</dt><dd>${expNotContains.map((x) => `<span class="chip">${esc(x)}</span>`).join("")}</dd>` : ""}
        ${e.rubric ? `<dt>评分要点</dt><dd>${esc(e.rubric)}</dd>` : ""}
        ${e.budget ? `<dt>性能预算</dt><dd class="mono">${esc(JSON.stringify(e.budget))}</dd>` : ""}</dl>`;
    };
    const llmHtml = () => {
      if (!row.judgement) return `<div class="empty">无 LLM 裁判结论</div>`;
      const j = row.judgement;
      return `<dl class="kv" style="margin-bottom:14px"><dt>结论</dt><dd>${blind ? "—" : `${j.verdict.faithful ? "忠实" : "不忠实"} · ${j.verdict.score}/5`}</dd><dt>裁判</dt><dd class="mono">${esc(j.model)} · ${esc(j.prompt_version)}</dd><dt>额外要求</dt><dd>${esc(j.rubric || "—")}</dd></dl>
        ${blind ? "" : (j.verdict.issues || []).map((i) => `<div class="issue">${esc(typeof i === "string" ? i : i.claim || i.issue || JSON.stringify(i))}${i.evidence ? `<div class="subtle">${esc(i.evidence)}</div>` : ""}</div>`).join("") || `<div class="subtle">未发现问题</div>`}`;
    };
    const metaHtml = () => `<dl class="kv"><dt>模型</dt><dd class="mono">${esc(tr.model)}</dd><dt>seed</dt><dd class="mono">${tr.seed}</dd><dt>token</dt><dd class="mono">${tr.tokens ? `${tr.tokens.prompt} + ${tr.tokens.completion}` : "—"}</dd><dt>指纹</dt><dd class="mono">${row.trace_key}</dd><dt>运行</dt><dd class="mono">${tr.run_id}</dd>${trMeta.attribution_mode ? `<dt>归因模式</dt><dd class="mono">${esc(trMeta.attribution_mode)}${missingCaps.length ? `（缺 ${esc(missingCaps.join("、"))}）` : ""}</dd>` : ""}${Array.isArray(trMeta.capabilities) ? `<dt>观测能力</dt><dd class="mono">${esc(trMeta.capabilities.join(", "))}</dd>` : ""}${tr.run_id.startsWith("chat-") ? "" : `<dt>复现</dt><dd><pre class="code">python -m agentlens show ${tr.run_id} --case ${tr.case_id}</pre></dd>`}</dl>`;
    const msgsHtml = () => {
      const msgs = row.case?.input?.messages || row.input_messages || tr.meta?.input || [];
      return `${msgs.map((mm) => `<div class="msg ${mm.role}"><div class="who">${mm.role === "user" ? "用户" : "助手"}</div><div class="bubble answer">${esc(mm.content)}</div></div>`).join("")}
        <div class="msg"><div class="who">智能体回答</div><div class="bubble answer md">${renderMd(tr.answer, mark)}</div>
          ${!blind && rm ? `<div class="refusal-note"><span class="tag-chip ref-${esc(ar.state)}">${rm.label}</span><span>回答层判定（${ar.by === "llm" ? "LLM" : "规则"}）</span>${ar.quote ? `<span>引文：<code class="mono">${esc(ar.quote)}</code></span>` : ""}</div>` : ""}
        </div>`;
    };
    const summaryHtml = () => {
      const llmIssue = llm?.issues?.[0];
      const llmIssueText = llmIssue ? (typeof llmIssue === "string" ? llmIssue : llmIssue.claim || llmIssue.issue || "") : "";
      const diagInner = blind
        ? `<div class="muted">盲评模式：已隐藏机器结论与归因结果。</div>`
        : `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <span class="badge ${v}">${v === "pass" ? "通过" : v === "fail" ? "失败" : "跳过"}</span>
            ${tr.layer ? `<span class="layer">${esc(tr.layer)}</span><b>${esc(layerName(tr.layer))}</b>` : (v === "fail" ? `<span class="badge warn">未定层</span>` : `<span class="muted">全部规则检查项通过</span>`)}
            ${tr.layer_reason ? `<span class="muted">· ${esc(tr.layer_reason)}</span>` : ""}
          </div>
          ${failed.length ? `<ul style="margin:8px 0 0;padding-left:18px;display:grid;gap:4px">${failed.map((c) => `<li><span class="down">✗</span> <b>${esc(CHECKS[c.check] || c.check)}</b>${c.reason ? `：<span class="muted">${esc(c.reason)}</span>` : ""}</li>`).join("")}</ul>` : ""}
          ${llm && (!llm.faithful || conflict(row)) ? `<div style="margin-top:8px;font-size:12.5px"><span class="src">LLM</span> 忠实度：<b class="${llm.faithful ? "up" : "down"}">${llm.faithful ? "忠实" : "不忠实"}${llm.score != null ? ` (${llm.score}/5)` : ""}</b>${conflict(row) ? ` <span class="neq">≠ 与规则结论相反</span>` : ""}${llmIssueText ? `<div class="muted" style="margin-top:4px">${esc(llmIssueText)}</div>` : ""}</div>` : ""}`;
      return `<div class="dr-summary">
        <div class="diag-box ${v === "fail" ? "fail" : "pass"}">${diagInner}</div>
        <div>${msgsHtml()}</div>
        ${row.case?.expect ? `<details class="diag-details"><summary>期望断言</summary><div style="margin-top:10px">${expectHtml()}</div></details>` : ""}
        ${row.judgement ? `<details class="diag-details"><summary>LLM 裁判详细意见</summary><div style="margin-top:10px">${llmHtml()}</div></details>` : ""}
        <details class="diag-details"><summary>元数据与复现命令</summary><div style="margin-top:10px">${metaHtml()}</div></details>
        <div class="diag-next">
          <button type="button" class="btn" data-dr-mode="trace">查看执行链路 →</button>
          ${showLabelTab ? `<button type="button" class="btn primary" data-dr-mode="label">${hv ? "修改人工标注 →" : "去人工标注 →"}</button>` : ""}
        </div>
      </div>`;
    };
    const tabHtml = () => {
      if (tab === "chat") return `${msgsHtml()}${expectHtml()}`;
      if (tab === "checks") return `<table class="t"><tbody>${tr.verdict.checks.map((c) => `<tr class="chk-row" style="cursor:default"><td>${blind ? "·" : c.passed ? '<span class="up">✓</span>' : '<span class="down">✗</span>'}</td><td class="w0">${CHECKS[c.check] || c.check}</td><td class="muted wrap">${blind ? "—" : esc(c.reason)}${!blind && c.state ? ` <span class="tag-chip ref-${esc(c.state)}">${REFUSAL_STATES[c.state]?.label || esc(c.state)}</span>` : ""}</td><td class="w0">${(c.evidence || []).filter((x) => byId[x]).map((x) => `<span class="chip">${x}</span>`).join("")}</td></tr>`).join("")}</tbody></table>`;
      if (tab === "llm") return llmHtml();
      if (tab === "meta") return metaHtml();
      return `<div class="form" id="drForm" style="padding:0"></div>`;
    };
    const tabs = embedded
      ? [["chat", "对话与期望"], ["checks", `检查项<span class="n">${tr.verdict.checks.length}</span>`], ["llm", "LLM 意见"], ["meta", "元数据"]]
      : [["checks", `检查项<span class="n">${tr.verdict.checks.length}</span>`], ["chat", "对话与期望"], ["llm", "LLM 意见"], ["meta", "元数据"]];
    // draw() 是整块重绘：记下重绘前聚焦的是哪个控件，重绘后把焦点放回去，键盘用户按 Enter 切 Tab 才不会掉回页面顶部
    const FOCUS_ATTRS = ["data-dr-mode", "data-tab", "data-span", "data-score", "data-raw", "data-nav", "data-tab-go", "data-close", "data-full"];
    const focusSel = (n) => {
      if (!(n instanceof Element) || !el.contains(n)) return null;
      const a = FOCUS_ATTRS.find((k) => n.hasAttribute(k));
      return a ? `[${a}="${CSS.escape(n.getAttribute(a) || "")}"]` : null;
    };
    const draw = () => {
      const refocus = focusSel(document.activeElement);
      const bodyHtml = embedded || drMode === "trace"
        ? `<div class="dr-body"><div class="tree">${treeHtml()}</div>
            <div class="detail"><div class="detail-main">${spanHtml()}</div>
              <div class="tabs">${tabs.map(([k, t]) => `<button data-tab="${k}" class="${tab === k ? "on" : ""}">${t}</button>`).join("")}</div>
              <div class="tab-body">${tabHtml()}</div></div></div>`
        : drMode === "label"
          ? `<div class="dr-label-wrap"><div class="form" id="drForm" style="padding:0"></div></div>`
          : summaryHtml();
      el.innerHTML = `${headHtml()}${bodyHtml}`;
      if (!embedded && drMode === "label") {
        if (canReview()) labelForm($("#drForm", el), row);
        else renderReadOnlyLabels($("#drForm", el), row);
      }
      $$("[data-dr-mode]", el).forEach((b) => (b.onclick = () => { drMode = b.dataset.drMode; draw(); }));
      $$("[data-score]", el).forEach((b) => (b.onclick = () => {
        active = b.dataset.score;
        sel = (scoreEv[active] && scoreEv[active][0]) || (active === "exempt" ? spans.find((s) => s.span === "plan")?.span_id : null) || sel;
        if (!embedded) {
          if (active === "human") { drMode = "label"; }
          else {
            drMode = "trace";
            if (active === "llm") tab = "llm";
            else if (active === "refusal" || active === "exempt") tab = "chat";
            else tab = "checks";
          }
        } else {
          if (active === "llm") tab = "llm";
          if (active === "refusal" || active === "exempt") tab = "chat";
        }
        draw();
      }));
      $$("[data-span]", el).forEach((n) => (n.onclick = () => { sel = n.dataset.span; draw(); }));
      $$("[data-tab]", el).forEach((b) => (b.onclick = () => { tab = b.dataset.tab; draw(); }));
      $$("[data-tab-go]", el).forEach((b) => (b.onclick = () => {
        if (!embedded && b.dataset.tabGo === "label") { drMode = "label"; draw(); return; }
        tab = b.dataset.tabGo;
        draw();
        $(".tab-body", el)?.scrollIntoView({ block: "start" });
      }));
      $$("[data-raw]", el).forEach((b) => (b.onclick = () => { raw = b.dataset.raw === "1"; draw(); }));
      $$("[data-code-toggle]", el).forEach((b) => (b.onclick = () => {
        const pre = b.previousElementSibling;
        if (!pre) return;
        const clamped = pre.classList.toggle("clamped");
        b.textContent = clamped ? `展开全部（${b.dataset.lines} 行）` : "收起";
      }));
      $$("[data-nav]", el).forEach((b) => (b.onclick = () => peekStep(+b.dataset.nav)));
      $("[data-close]", el)?.addEventListener("click", () => setQuery({ peek: null }));
      $("[data-full]", el)?.addEventListener("click", () => el.classList.toggle("full"));
      if (refocus) $(refocus, el)?.focus({ preventScroll: true });
    };
    draw();
  }

  function peekStep(d) {
    const next = S.peekList[S.peekList.indexOf(parseHash().q.get("peek")) + d];
    if (next) setQuery({ peek: next });
  }

  // ---------------------------------------------------------------- 弹窗：发起运行 / 起名 / 抽样 / 报告 / ⌘K 搜索 / 术语
  let modalPrevFocus = null;
  let modalOnCancel = null;
  const FOCUSABLE_SEL = 'a[href], button:not([disabled]), input:not([disabled]):not([type=hidden]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  // 折叠在 [hidden] / <details> 里的控件拿不到焦点：新版 Chrome 用 content-visibility 隐藏 <details> 内容，offsetParent 仍非空
  const canFocus = (el) => el.offsetParent !== null && (typeof el.checkVisibility !== "function" || el.checkVisibility());

  function openModal(html, { wide = false, xl = false, onCancel = null } = {}) {
    const m = $("#modal");
    if (!m.classList.contains("on") && document.activeElement && !m.contains(document.activeElement)) {
      modalPrevFocus = document.activeElement;
    }
    modalOnCancel = onCancel;
    const sizeCls = xl ? " xl" : (wide ? " wide" : "");
    m.innerHTML = `<div class="modal${sizeCls}" role="dialog" aria-modal="true">${html}</div>`;
    m.classList.add("on");
    m.onclick = (e) => { if (e.target === m || e.target.closest("[data-close]")) closeModal(); };
    const first = $$("input:not([type=checkbox]):not([disabled]), select:not([disabled]), textarea:not([disabled]), button:not([disabled])", m).find(canFocus);
    first?.focus({ preventScroll: true });
  }
  function closeModal({ confirmed = false } = {}) {
    const m = $("#modal");
    if (!m.classList.contains("on")) return;
    const cancelCb = modalOnCancel;
    modalOnCancel = null;
    m.classList.remove("on");
    m.innerHTML = "";
    if (!confirmed && typeof cancelCb === "function") cancelCb();
    if (modalPrevFocus && modalPrevFocus.isConnected) {
      modalPrevFocus.focus({ preventScroll: true });
    }
    modalPrevFocus = null;
    tourNotify("modal:close", { confirmed });
  }

  function confirmModal({ title, body, confirmText = "确认", onConfirm, onCancel }) {
    openModal(`<div class="modal-head">${esc(title)}</div><div class="modal-body">
      <div>${esc(body)}</div></div>
      <div class="modal-foot"><button type="button" class="btn" data-close>取消</button><button type="button" class="btn primary" id="cfmGo">${esc(confirmText)}</button></div>`, { onCancel });
    $("#cfmGo").onclick = async (e) => {
      e.target.disabled = true;
      closeModal({ confirmed: true });
      await onConfirm();
    };
  }

  // ---------------------------------------------------------------- 异步运行任务（FR-1）
  function renderJobDock() {
    const dock = $("#jobDock");
    if (!dock) return;
    const active = S.jobs.filter(isJobActive);
    if (!active.length) {
      dock.innerHTML = "";
      dock.hidden = true;
      return;
    }
    dock.hidden = false;
    const job = active.find((j) => j.status === "running") || active[0];
    const extra = active.length - 1;
    const pct = job.total ? Math.min(100, Math.round(100 * (job.done || 0) / job.total)) : 0;
    const title = job.name ? `${job.name} · ${short(job.suite)}` : (job.suite_label || short(job.suite));
    const elapsed = fmtElapsed(job.started_at);
    dock.innerHTML = `<div class="job-pill">
      <div class="job-pill-head">
        <span class="spin" aria-hidden="true"></span>
        <span class="title" title="${esc(title)}">${esc(title)}</span>
        <span class="num">${job.done || 0} / ${job.total || "?"}</span>
        <button type="button" class="btn ghost sm" data-dock-toggle aria-label="${S.jobDockCollapsed ? "展开进度" : "折叠进度"}" title="${S.jobDockCollapsed ? "展开" : "折叠"}">${S.jobDockCollapsed ? "▴" : "▾"}</button>
      </div>
      ${S.jobDockCollapsed ? "" : `
      <div class="job-bar"><i style="width:${pct}%"></i></div>
      <div class="job-pill-meta">
        <span class="mono">${job.status === "queued" ? "排队中…" : esc(job.current_case || "准备中…")}</span>
        <span class="num nowrap">${elapsed}${extra ? ` · 另有 ${extra} 个排队` : ""}</span>
      </div>
      <div class="job-pill-acts">
        <a class="btn ghost sm" href="#/runs">查看</a>
        ${isAdmin() ? `<button type="button" class="btn ghost sm" data-cancel-job="${esc(job.job_id)}" ${S.cancelling.has(job.job_id) ? "disabled" : ""}>取消</button>` : ""}
      </div>`}
    </div>`;
  }

  function renderRunsActive() {
    const box = $("#runsActive");
    if (!box) return;
    const active = S.jobs.filter(isJobActive);
    if (!active.length) {
      box.innerHTML = "";
      box.hidden = true;
      return;
    }
    box.hidden = false;
    box.innerHTML = `<h2><span class="spin" aria-hidden="true"></span>进行中 <span class="badge">${active.length}</span></h2>
      ${active.map((j) => {
        const pct = j.total ? Math.min(100, Math.round(100 * (j.done || 0) / j.total)) : 0;
        const elapsed = fmtElapsed(j.started_at);
        return `<div class="job-card">
          <div class="job-card-head">
            <span class="badge ${j.status === "running" ? "warn" : ""}">${j.status === "running" ? "运行中" : "排队中"}</span>
            <span class="title">${esc(j.suite_label || short(j.suite))}${j.name ? ` · ${esc(j.name)}` : ""}</span>
            <span class="num muted">${j.done || 0} / ${j.total || "?"}</span>
            <div class="actions">${isAdmin() ? `<button type="button" class="btn sm" data-cancel-job="${esc(j.job_id)}" ${S.cancelling.has(j.job_id) ? "disabled" : ""}>取消</button>` : ""}</div>
          </div>
          <div class="job-bar"><i style="width:${pct}%"></i></div>
          <div class="job-card-meta">
            <span class="num"><span class="up">${j.pass || 0} 通过</span> / <span class="down">${j.fail || 0} 失败</span></span>
            <span class="sep">·</span>
            <span class="mono">${j.status === "queued" ? "等待执行…" : esc(j.current_case || "准备中…")}</span>
            ${elapsed ? `<span class="sep">·</span><span class="num">已耗时 ${elapsed}</span>` : ""}
          </div>
        </div>`;
      }).join("")}`;
  }

  async function cancelJob(jobId, btn) {
    if (btn) btn.disabled = true;
    // 轮询每 1.2 秒会重绘任务卡片，记下来才能让「取消」在任务真正停下前一直是禁用态
    S.cancelling.add(jobId);
    try {
      await post(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {});
      toast("已请求取消运行…");
      pollJobs();
    } catch (e) {
      S.cancelling.delete(jobId);
      toast(e.message || "取消失败");
      if (btn) btn.disabled = false;
    }
  }

  async function pollJobs() {
    clearTimeout(S.jobPollTimer);
    S.jobPollTimer = null;
    if (!S.user) return;
    let jobs;
    try {
      const r = await fetch("/api/jobs");
      const d = await r.json().catch(() => ({}));
      if (r.status === 401) { handleUnauthorized(); return; }
      if (!r.ok) return;
      jobs = d.jobs || [];
    } catch {
      return;
    }
    const newlyFinished = [];
    for (const j of jobs) {
      const prev = S.jobStates[j.job_id];
      if ((prev === "queued" || prev === "running") && !isJobActive(j)) {
        newlyFinished.push(j);
      }
      S.jobStates[j.job_id] = j.status;
    }
    S.jobs = jobs;
    for (const id of S.cancelling) if (!jobs.some((j) => j.job_id === id && isJobActive(j))) S.cancelling.delete(id);
    syncRunsBadge();
    renderJobDock();
    renderRunsActive();

    if (newlyFinished.length) {
      cache.clear();
      try { await reloadRuns(); } catch { /* ignore */ }
      api("/api/queues").then((d) => syncAnnotateBadge(d.queues)).catch(() => {});
      for (const j of newlyFinished) {
        const label = j.name ? `${j.name} · ${short(j.suite)}` : (j.suite_label || short(j.suite));
        if (j.status === "completed" && j.run_id) {
          const runHref = j.fail > 0 ? `#/runs/${encodeURIComponent(j.run_id)}?verdict=fail` : `#/runs/${encodeURIComponent(j.run_id)}`;
          const runCta = j.fail > 0 ? `查看 ${j.fail} 条失败 →` : "查看通过报告 →";
          toastAction(`<span>运行完成：${esc(label)}（${j.pass} 通过 / ${j.fail} 失败）</span><a href="${runHref}">${runCta}</a><button type="button" class="toast-close" data-toast-close aria-label="关闭通知">✕</button>`, 8000);
          tourNotify("job:finished", { job: j });
        } else if (j.status === "failed") {
          toast(`运行失败：${label}${j.error ? ` · ${j.error}` : ""}`);
          tourNotify("job:ended", { job: j });
        } else if (j.status === "cancelled") {
          toast(`已取消运行：${label}`);
          tourNotify("job:ended", { job: j });
        }
      }
      const { parts } = parseHash();
      // 任务结束后让「概览」和「运行列表」立刻反映新结果；抽屉、标注表单这类页面不打扰
      if (parts[0] === "runs" && !parts[1]) {
        const checkedIds = new Set($$(".pick:checked", $("#view")).map((x) => x.value));
        await rerender();
        if (checkedIds.size) {
          let lastCb = null;
          $$(".pick", $("#view")).forEach((cb) => {
            if (checkedIds.has(cb.value)) { cb.checked = true; lastCb = cb; }
          });
          if (lastCb) lastCb.dispatchEvent(new Event("change", { bubbles: true }));
        }
      } else if (!parts.length || parts[0] === "overview") {
        await rerender();
      }
    }

    if (S.jobs.some(isJobActive)) {
      S.jobPollTimer = setTimeout(() => pollJobs(), 1200);
    }
  }

  function newRunModal() {
    const isLive = S.catalog.mode === "live";
    const canRecord = (sid) => S.suiteMeta[sid]?.can_record ?? ["onegzus", "library", "multiturn", "dsh"].includes(sid);
    const curTarget = S.target || validTargets()[0];
    const targetName = S.catalog.targets[curTarget] || curTarget || "";
    const defSuite = primarySuiteOf(curTarget);
    const defCases = S.suiteMeta[defSuite]?.cases || 0;
    let preset = "quick";
    openModal(`<div class="modal-head">发起体检${targetName ? `（当前对象：${esc(targetName)}）` : ""}</div><div class="modal-body">
      <div class="preset-grid" role="radiogroup" aria-label="体检方案">
        <button type="button" class="preset-card on" data-preset="quick" aria-pressed="true">
          <div class="preset-title">快速离线体检 <span class="badge pass">推荐</span></div>
          <div class="preset-desc">回放本地 ${defCases} 条录制，约 3 秒完成，零网络与费用开销</div>
        </button>
        <button type="button" class="preset-card" data-preset="deep" aria-pressed="false">
          <div class="preset-title">深度在线复测 ${isLive ? '<span class="badge warn">在线 API</span>' : '<span class="badge">需在线模式</span>'}</div>
          <div class="preset-desc">${isLive ? "启用 LLM 裁判与实时在线录制（若支持），适合改动后真实验证" : "当前为离线回放模式；可在左下角「运行模式与 API 设置」切至在线 API"}</div>
        </button>
      </div>
      <div class="hint" id="nrHint"></div>
      <details class="adv-details">
        <summary>高级选项（切换用例集 / 命名 / 参数）</summary>
        <div style="display:grid;gap:10px;margin-top:10px">
          <label>用例集<select class="select" id="nrSuite">${S.catalog.suites.map((s) => `<option value="${s.id}" ${s.id === defSuite ? "selected" : ""}>${esc(s.short)} · ${s.cases} 条${s.injected ? "（测裁判）" : ""}</option>`).join("")}</select></label>
          <label>名称<input class="search" id="nrName" placeholder="可选（如 v3），命名后计入正式结论" maxlength="32"></label>
          <label class="check"><input type="checkbox" id="nrLlm" ${S.catalog.judge_configured ? "checked" : "disabled"}> LLM 忠实度裁判${S.catalog.judge_configured ? (isLive ? "（优先缓存，未命中时调用在线 API）" : "（离线只查本地缓存，未命中的条目标记为降级）") : "（未配置 API，可在设置中接入）"}</label>
          ${isLive ? `<label class="check" id="nrRecWrap"><input type="checkbox" id="nrRecord"> 实时调用被测智能体 API 重新录制</label>` : ""}
        </div>
      </details>
      </div>
      <div class="modal-foot"><button class="btn ghost" id="nrSet" style="margin-right:auto">运行模式与 API 设置</button><button class="btn" data-close>取消</button><button class="btn primary" id="nrGo">开始体检</button></div>`);
    tourNotify("modal:newrun:open");
    const syncHint = () => {
      const sid = $("#nrSuite").value;
      const meta = S.suiteMeta[sid];
      const n = meta?.cases || 0;
      const llmOn = $("#nrLlm").checked;
      let recOn = false;
      if (isLive) {
        const ok = canRecord(sid);
        $("#nrRecord").disabled = !ok;
        if (!ok) $("#nrRecord").checked = false;
        $("#nrRecWrap").style.opacity = ok ? "" : ".5";
        recOn = Boolean($("#nrRecord").checked);
      }
      const hint = $("#nrHint");
      if (!hint) return;
      if (preset === "deep" && !isLive) {
        hint.innerHTML = `共 ${n} 条用例；当前为离线回放模式，无法联网录制。<a href="#" id="nrOpenSet" style="color:var(--accent);text-decoration:underline;margin-left:4px">前往开启在线 API →</a>`;
        $("#nrOpenSet")?.addEventListener("click", (ev) => { ev.preventDefault(); settingsModal(); });
        return;
      }
      if (!isLive) {
        hint.textContent = llmOn
          ? `共 ${n} 条用例；离线回放模式不调用被测模型，LLM 裁判只查本地缓存，未命中的条目仅有规则轨结论（标记为降级）。`
          : `共 ${n} 条用例；当前为离线回放模式，仅回放本地录制，不调用被测模型。`;
      } else if (recOn && llmOn) {
        hint.textContent = `共 ${n} 条用例；在线模式将实时调用被测智能体 API 重新录制，且未命中缓存时调用 LLM 裁判 API（产生外部调用成本）。`;
      } else if (recOn) {
        hint.textContent = `共 ${n} 条用例；在线模式将实时调用被测智能体 API 重新录制（产生外部调用成本）。`;
      } else if (llmOn) {
        hint.textContent = `共 ${n} 条用例；在线模式复用本地录制，LLM 裁判未命中缓存时将调用外部 API。`;
      } else {
        hint.textContent = `共 ${n} 条用例；当前仅复用本地录制与规则裁判，不调用外部 API。`;
      }
    };
    const applyPreset = (p) => {
      preset = p;
      $$("[data-preset]", $("#modal")).forEach((b) => {
        const on = b.dataset.preset === p;
        b.classList.toggle("on", on);
        b.setAttribute("aria-pressed", String(on));
      });
      if (p === "quick") {
        $("#nrSuite").value = defSuite;
        if (S.catalog.judge_configured) $("#nrLlm").checked = true;
        if (isLive && $("#nrRecord")) $("#nrRecord").checked = false;
      } else if (p === "deep") {
        if (S.catalog.judge_configured) $("#nrLlm").checked = true;
        if (isLive && $("#nrRecord") && canRecord($("#nrSuite").value)) $("#nrRecord").checked = true;
      }
      syncHint();
    };
    $$("[data-preset]", $("#modal")).forEach((b) => (b.onclick = () => applyPreset(b.dataset.preset)));
    $("#nrSuite").onchange = syncHint;
    $("#nrLlm").onchange = syncHint;
    if (isLive) $("#nrRecord").onchange = syncHint;
    syncHint();
    $("#nrSet").onclick = () => settingsModal();
    $("#nrGo").onclick = async (e) => {
      e.target.disabled = true;
      e.target.textContent = "提交中…";
      try {
        const res = await post("/api/run", {
          suite: $("#nrSuite").value,
          name: $("#nrName").value,
          llm_judge: $("#nrLlm").checked,
          record: isLive && Boolean($("#nrRecord")?.checked),
        });
        closeModal({ confirmed: true });
        if (res.job_id) {
          S.jobStates[res.job_id] = res.status || "queued";
          S.jobs = [res, ...S.jobs.filter((j) => j.job_id !== res.job_id)];
          syncRunsBadge();
          renderJobDock();
          renderRunsActive();
          toast(`已开始后台运行（${res.suite_label || short(res.suite)} · ${res.total || S.suiteMeta[res.suite]?.cases || 0} 条）`);
          tourNotify("job:started", { job: res });
          pollJobs();
        } else {
          await reloadRuns();
          toast("运行完成");
        }
      } catch (err) { toast(err.message); e.target.disabled = false; e.target.textContent = "开始体检"; }
    };
  }

  function syncModeUI(mode) {
    const live = mode === "live";
    if (S.catalog) S.catalog.mode = live ? "live" : "offline";
    const btn = $("#modeBtn"), txt = $("#modeText");
    const suffix = isAdmin() ? "（点击进入设置）" : "";
    const title = live ? `当前模式：在线 API${suffix}` : `当前模式：离线回放${suffix}`;
    if (btn && txt) {
      btn.classList.toggle("live", live);
      btn.classList.toggle("readonly", !isAdmin());
      txt.textContent = live ? "在线 API" : "离线回放";
      btn.title = title;
    }
    const mob = $("#mobileMode");
    if (mob) {
      mob.classList.toggle("live", live);
      mob.innerHTML = `<span class="mode-indicator"></span><span>${live ? "在线 API" : "离线回放"}</span>`;
      mob.title = title;
    }
  }

  function applyNavCollapsed(collapsed) {
    const sh = $("#shell"), tg = $("#navToggle");
    if (!sh) return;
    sh.classList.toggle("collapsed", collapsed);
    if (tg) {
      tg.title = collapsed ? "展开边栏" : "折叠边栏";
      tg.setAttribute("aria-label", tg.title);
      tg.setAttribute("aria-expanded", collapsed ? "false" : "true");
    }
    safeSet("al.navCollapsed", collapsed ? "1" : "0");
    tourLayout();
  }

  const ADAPTER_TYPE_META = {
    http: { label: "HTTP", cls: "type-http" },
    otel: { label: "OTel", cls: "type-otel" },
    builtin: { label: "内置", cls: "type-builtin" },
  };
  const ALL_CAPS = ["plan", "tool_call", "observation", "retrieve", "generate", "guardrail", "memory"];

  async function settingsModal(initialTab = "general") {
    let cfg;
    let agentsData = { agents: [], errors: [] };
    try {
      [cfg, agentsData] = await Promise.all([api("/api/settings"), api("/api/agents")]);
    } catch (e) {
      return toast(`读取设置失败：${e.message}`);
    }
    let mainTab = initialTab === "agents" ? "agents" : "general";
    let mode = cfg.mode === "live" ? "live" : "offline";
    let apiTab = "judge";
    let agents = agentsData.agents || [];
    // 解析失败并被跳过的 agents/*.yaml：只提示，不提供界面删除（坏配置只可能是手工改出来的）
    let agentErrors = agentsData.errors || [];
    const draft = {
      judge: { base_url: cfg.judge.base_url || "", model: cfg.judge.model || "", api_key: "" },
      agent: { base_url: cfg.agent.base_url || "", model: cfg.agent.model || "", api_key: "" },
    };

    const reloadAgents = async () => {
      cache.delete("/api/agents");
      const res = await api("/api/agents");
      agents = res.agents || [];
      agentErrors = res.errors || [];
    };

    function render() {
      const modalEl = $("#modal");
      const brokenBadge = agentErrors.length ? `<span class="badge warn" title="${agentErrors.length} 个配置文件解析失败">!</span>` : "";
      const headTabs = `<div class="seg" id="setMainTab">
        <button type="button" data-maintab="general" class="${mainTab === "general" ? "on" : ""}">运行与 API</button>
        <button type="button" data-maintab="agents" class="${mainTab === "agents" ? "on" : ""}">被测智能体<span class="n">${agents.length}</span>${brokenBadge}</button>
      </div>`;

      if (mainTab === "agents") {
        const broken = agentErrors.length ? `<div class="agent-errors" role="alert">
              <strong>${agentErrors.length} 个配置文件解析失败，已跳过</strong>
              <div class="hint">请手动修复或删除对应文件后重新打开本页；其余智能体不受影响。</div>
              <ul>${agentErrors.map((e) => `<li><code>agents/${esc(e.file)}</code>：${esc(e.message)}</li>`).join("")}</ul>
            </div>` : "";
        const cards = agents.map((a) => {
          const tm = ADAPTER_TYPE_META[a.adapter_type] || { label: a.adapter_type, cls: "type-builtin" };
          const caps = (a.capabilities || []).map((c) => `<span class="chip">${esc(KIND_SHORT[c] || c)}</span>`).join("");
          const scoreStr = a.latest_score != null ? `最新分 <b>${a.latest_score}</b>` : "暂无运行";
          return `<div class="agent-card ${a.enabled ? "" : "disabled"}" data-agent-card="${esc(a.id)}">
            <div class="agent-card-top">
              <div>
                <div class="agent-title">
                  <b>${esc(a.name)}</b>
                  <span class="mono subtle">${esc(a.id)}</span>
                  <span class="badge ${tm.cls}">${esc(tm.label)}</span>
                  <span class="badge ${a.enabled ? "pass" : ""}">${a.enabled ? "已启用" : "已停用"}</span>
                  ${a.protected ? `<span class="badge warn">受保护</span>` : ""}
                  ${a.adapter_type === "http" ? `<span class="badge ${a.has_secret ? "pass" : "warn"}">${a.has_secret ? "已配密钥" : "无密钥"}</span>` : ""}
                </div>
                ${a.description ? `<div class="hint" style="margin-top:3px">${esc(a.description)}</div>` : ""}
              </div>
              <div class="agent-acts">
                <button type="button" class="btn sm" data-ag-toggle="${esc(a.id)}">${a.enabled ? "停用" : "启用"}</button>
                <button type="button" class="btn sm" data-ag-test="${esc(a.id)}">测试</button>
                <button type="button" class="btn sm" data-ag-edit="${esc(a.id)}">编辑</button>
                <button type="button" class="btn sm danger" data-ag-del="${esc(a.id)}" ${a.protected ? `disabled title="受保护的内置智能体禁止删除"` : ""}>删除</button>
              </div>
            </div>
            <div class="agent-meta">
              <span>用例 <b>${a.cases_count ?? 0}</b> 条</span>
              <span>·</span>
              <span>${scoreStr}</span>
              <span>·</span>
              <span>目录 <code>${esc(a.cases_dir)}</code></span>
              <span>·</span>
              <span>裁判 <code>${esc(a.judge_profile || "general")}</code></span>
            </div>
            <div class="agent-caps">${caps || `<span class="subtle">无能力标签</span>`}</div>
            <div class="set-test-msg" data-ag-msg="${esc(a.id)}"></div>
          </div>`;
        }).join("") || `<div class="empty">暂无已注册智能体</div>`;

        openModal(`
          <div class="modal-head"><span>设置</span>${headTabs}</div>
          <div class="modal-body">
            <div class="set-section">
              <div class="set-head">
                <div>
                  <strong>被测智能体管理</strong>
                  <div class="hint">配置存于 <code>agents/&lt;id&gt;.yaml</code>，增删改即时热加载生效，无需重启服务。</div>
                </div>
                <button type="button" class="btn primary sm" id="agAddBtn">+ 新增智能体</button>
              </div>
              ${broken}
              <div class="agent-list">${cards}</div>
            </div>
          </div>
          <div class="modal-foot">
            <span class="hint" style="margin-right:auto">API 密钥隔离存于 .local/agent_secrets.json，绝不回传明文</span>
            <button type="button" class="btn" data-close>关闭</button>
          </div>`, { xl: true });

        $$("#setMainTab button", modalEl).forEach((b) => {
          b.onclick = () => { mainTab = b.dataset.maintab; render(); };
        });
        $("#agAddBtn").onclick = () => agentFormModal(null, () => settingsModal("agents"));
        const byId = Object.fromEntries(agents.map((a) => [a.id, a]));
        $$("[data-ag-toggle]", modalEl).forEach((b) => {
          b.onclick = async () => {
            const ag = byId[b.dataset.agToggle];
            if (!ag) return;
            b.disabled = true;
            try {
              await patch(`/api/agents/${encodeURIComponent(ag.id)}`, { enabled: !ag.enabled });
              await Promise.all([reloadAgents(), refreshCatalogAndUI()]);
              toast(`已${ag.enabled ? "停用" : "启用"} ${ag.name}`);
              render();
            } catch (err) {
              toast(err.message || "切换失败");
              b.disabled = false;
            }
          };
        });
        $$("[data-ag-test]", modalEl).forEach((b) => {
          b.onclick = async () => {
            const id = b.dataset.agTest;
            const msg = $(`[data-ag-msg="${CSS.escape(id)}"]`, modalEl);
            b.disabled = true;
            b.textContent = "测试中…";
            if (msg) { msg.className = "set-test-msg muted"; msg.textContent = "正在检查连通性与用例目录…"; }
            try {
              const res = await post("/api/agents/test", { agent_id: id });
              if (msg) {
                msg.className = `set-test-msg ${res.ok ? "ok" : "bad"}`;
                const lat = res.latency_ms != null ? `（${Math.round(res.latency_ms)}ms）` : "";
                msg.textContent = `${res.ok ? "✓" : "✕"} ${res.detail || (res.ok ? "检测通过" : "检测未通过")}${lat}`;
              }
            } catch (err) {
              if (msg) { msg.className = "set-test-msg bad"; msg.textContent = `✕ ${err.message}`; }
            } finally {
              b.disabled = false;
              b.textContent = "测试";
            }
          };
        });
        $$("[data-ag-edit]", modalEl).forEach((b) => {
          b.onclick = () => {
            const ag = byId[b.dataset.agEdit];
            if (ag) agentFormModal(ag, () => settingsModal("agents"));
          };
        });
        $$("[data-ag-del]", modalEl).forEach((b) => {
          b.onclick = () => {
            const ag = byId[b.dataset.agDel];
            if (ag && !ag.protected) agentDeleteModal(ag, () => settingsModal("agents"));
          };
        });
        return;
      }

      const cur = cfg[apiTab];
      const d = draft[apiTab];
      const isJudge = apiTab === "judge";
      openModal(`
        <div class="modal-head"><span>设置</span>${headTabs}</div>
        <div class="modal-body">
          <div class="set-section">
            <div class="set-head">
              <strong>运行模式</strong>
              <div class="seg" id="setModeSeg">
                <button type="button" data-mode="offline" class="${mode === "offline" ? "on" : ""}">离线回放</button>
                <button type="button" data-mode="live" class="${mode === "live" ? "on" : ""}">在线 API</button>
              </div>
            </div>
            <div class="hint">${mode === "offline"
              ? "离线回放模式：仅使用本地录制与裁判缓存，不会向外部模型发起网络请求，适合离线演示与复现。"
              : "在线 API 模式：发起运行时允许调用下方配置的 OpenAI 兼容接口（LLM 裁判未命中缓存时联网，或实时录制被测智能体）。"}</div>
          </div>
          <div class="set-section">
            <div class="set-head">
              <strong>接入 API</strong>
              <div class="seg" id="setApiSeg">
                <button type="button" data-apitab="judge" class="${isJudge ? "on" : ""}">LLM 裁判</button>
                <button type="button" data-apitab="agent" class="${!isJudge ? "on" : ""}">被测智能体</button>
              </div>
            </div>
            <div class="set-head">
              <span class="hint">${isJudge ? "写入 .env.judge（AGENTLENS_JUDGE_*），用于 LLM 忠实度裁判与改写生成" : "写入 .env.agent（AGENT_LLM_*），用于在线录制被测智能体"}</span>
              <span class="badge ${cur.configured ? "pass" : "warn"}">${cur.configured ? "已配置" : "未配置"}</span>
            </div>
            <label>Base URL<input class="search" id="setBaseUrl" value="${esc(d.base_url)}" placeholder="https://api.openai.com/v1"></label>
            <label>模型名称<input class="search" id="setModel" value="${esc(d.model)}" placeholder="${isJudge ? "如 deepseek-chat / gpt-4o-mini" : "如 deepseek-chat"}"></label>
            <label>API Key
              <div class="set-row">
                <input class="search" id="setKey" type="password" autocomplete="off" value="${esc(d.api_key)}" placeholder="${cur.has_key ? `已保存（${esc(cur.key_hint)}），留空保持不变` : "输入 API Key（仅保存在本地 .env 文件，不回传明文）"}">
                <button type="button" class="btn" id="setTestBtn">测试连接</button>
              </div>
            </label>
            <div class="set-test-msg" id="setTestMsg"></div>
          </div>
        </div>
        <div class="modal-foot">
          <span class="hint" style="margin-right:auto">密钥仅存于本机 .env 文件（已被 .gitignore 忽略）</span>
          <button type="button" class="btn" data-close>取消</button>
          <button type="button" class="btn primary" id="setSaveBtn">保存设置</button>
        </div>`, { xl: true });

      const captureDraft = () => {
        draft[apiTab].base_url = $("#setBaseUrl").value;
        draft[apiTab].model = $("#setModel").value;
        draft[apiTab].api_key = $("#setKey").value;
      };

      $$("#setMainTab button", modalEl).forEach((b) => {
        b.onclick = () => { captureDraft(); mainTab = b.dataset.maintab; render(); tourNotify("modal:settings:tab", { tab: mainTab }); };
      });
      $$("#setModeSeg button", modalEl).forEach((b) => {
        b.onclick = () => { captureDraft(); mode = b.dataset.mode; render(); tourNotify("modal:settings:mode", { mode }); };
      });
      $$("#setApiSeg button", modalEl).forEach((b) => {
        b.onclick = () => { captureDraft(); apiTab = b.dataset.apitab; render(); };
      });
      $("#setTestBtn").onclick = async (e) => {
        captureDraft();
        const btn = e.target, msg = $("#setTestMsg");
        btn.disabled = true;
        btn.textContent = "测试中…";
        msg.className = "set-test-msg muted";
        msg.textContent = "正在连接接口…";
        try {
          const res = await post("/api/settings/test", {
            target: apiTab,
            base_url: draft[apiTab].base_url,
            api_key: draft[apiTab].api_key,
          });
          msg.className = `set-test-msg ${res.ok ? "ok" : "bad"}`;
          msg.textContent = res.message;
        } catch (err) {
          msg.className = "set-test-msg bad";
          msg.textContent = err.message;
        } finally {
          btn.disabled = false;
          btn.textContent = "测试连接";
        }
      };
      $("#setSaveBtn").onclick = async (e) => {
        captureDraft();
        const btn = e.target;
        btn.disabled = true;
        btn.textContent = "保存中…";
        try {
          const updated = await post("/api/settings", {
            mode,
            judge: draft.judge,
            agent: draft.agent,
          });
          S.catalog = await api("/api/catalog");
          syncModeUI(updated.mode);
          closeModal({ confirmed: true });
          toast(updated.mode === "live" ? "已保存设置 · 在线 API 模式" : "已保存设置 · 离线回放模式");
          tourNotify("modal:settings:saved", { mode: updated.mode });
        } catch (err) {
          toast(err.message);
          btn.disabled = false;
          btn.textContent = "保存设置";
        }
      };
    }

    render();
    tourNotify("modal:settings:open", { tab: mainTab });
  }

  function agentFormModal(existing, onBack) {
    const isEdit = Boolean(existing);
    const state = {
      id: existing?.id || "",
      name: existing?.name || "",
      short: existing?.short || "",
      description: existing?.description || "",
      adapter_type: existing?.adapter_type || "http",
      builtin_adapter: existing?.builtin_adapter || "onegzus",
      cases_dir: existing?.cases_dir || "",
      recordings_dir: existing?.recordings_dir || "",
      judge_profile: existing?.judge_profile || "general",
      capabilities: new Set(existing?.capabilities || (isEdit ? [] : ["generate"])),
      http: {
        base_url: existing?.http?.base_url || "https://api.openai.com/v1",
        model: existing?.http?.model || "",
        system_prompt: existing?.http?.system_prompt || "",
        timeout_s: existing?.http?.timeout_s ?? 60,
        temperature: existing?.http?.temperature ?? 0,
        secret_ref: existing?.http?.secret_ref || "",
      },
      api_key: "",
      otel: {
        suite: existing?.otel?.suite || "",
        plan_tool: existing?.otel?.plan_tool || "",
      },
      init_scaffold: !isEdit,
      casesTouched: isEdit,
      recsTouched: isEdit,
    };

    const syncAutoPaths = () => {
      if (isEdit) return;
      const slug = state.id.trim();
      if (!slug) return;
      if (!state.casesTouched) state.cases_dir = `cases/${slug}`;
      if (!state.recsTouched) {
        state.recordings_dir = state.adapter_type === "otel" ? `recordings/otel/${slug}` : `recordings/${slug}`;
      }
    };

    const capture = () => {
      const m = $("#modal");
      if (!$("#afName", m)) return;
      if (!isEdit) state.id = $("#afId", m).value.trim();
      state.name = $("#afName", m).value;
      state.short = $("#afShort", m).value;
      state.description = $("#afDesc", m).value;
      state.cases_dir = $("#afCases", m).value;
      state.judge_profile = $("#afProfile", m).value;
      if ($("#afRecs", m)) state.recordings_dir = $("#afRecs", m).value;
      if ($("#afType", m)) state.adapter_type = $("#afType", m).value;
      if ($("#afBuiltin", m)) state.builtin_adapter = $("#afBuiltin", m).value;
      if ($("#afBaseUrl", m)) {
        state.http.base_url = $("#afBaseUrl", m).value;
        state.http.model = $("#afModel", m).value;
        state.http.secret_ref = $("#afSecretRef", m).value;
        state.http.system_prompt = $("#afSysPrompt", m).value;
        state.http.timeout_s = Number($("#afTimeout", m).value) || 60;
        state.http.temperature = Number($("#afTemp", m).value) || 0;
        state.api_key = $("#afApiKey", m).value;
      }
      if ($("#afOtelSuite", m)) {
        state.otel.suite = $("#afOtelSuite", m).value;
        state.otel.plan_tool = $("#afPlanTool", m).value;
      }
      if ($("#afInitScaffold", m)) state.init_scaffold = $("#afInitScaffold", m).checked;
      state.capabilities = new Set($$(".af-cap:checked", m).map((el) => el.value));
    };

    function render() {
      const isHttp = state.adapter_type === "http";
      const isOtel = state.adapter_type === "otel";
      const isBuiltin = state.adapter_type === "builtin";
      const capsHtml = ALL_CAPS.map((c) => `
        <label class="check"><input type="checkbox" class="af-cap" value="${c}" ${state.capabilities.has(c) ? "checked" : ""}> ${esc(KIND_SHORT[c] || c)} <span class="mono subtle">${c}</span></label>
      `).join("");

      openModal(`
        <div class="modal-head">
          <span>${isEdit ? `编辑智能体 · ${esc(existing.name)}` : "新增被测智能体"}</span>
          <span class="badge ${(ADAPTER_TYPE_META[state.adapter_type] || {}).cls || ""}">${esc((ADAPTER_TYPE_META[state.adapter_type] || {}).label || state.adapter_type)}</span>
        </div>
        <div class="modal-body">
          <div class="form-grid2">
            <label>智能体 ID（唯一标识）<input class="search" id="afId" value="${esc(state.id)}" ${isEdit ? "disabled" : ""} placeholder="如 customer_bot（小写字母/数字/-/_）" maxlength="32"></label>
            <label>显示名称<input class="search" id="afName" value="${esc(state.name)}" placeholder="如 客服智能体"></label>
          </div>
          <div class="form-grid2">
            <label>简称（可选）<input class="search" id="afShort" value="${esc(state.short)}" placeholder="如 客服（用于顶部切换器）"></label>
            <label>接入类型
              <select class="select" id="afType" ${isEdit && existing.protected ? "disabled" : ""}>
                <option value="http" ${isHttp ? "selected" : ""}>HTTP / OpenAI 兼容接口</option>
                <option value="otel" ${isOtel ? "selected" : ""}>OTel 离线回放</option>
                <option value="builtin" ${isBuiltin ? "selected" : ""}>内置适配器</option>
              </select>
            </label>
          </div>
          <label>简介（可选）<input class="search" id="afDesc" value="${esc(state.description)}" placeholder="简述该被测对象的业务场景"></label>
          <div class="form-grid2">
            <label>用例目录<input class="search" id="afCases" value="${esc(state.cases_dir)}" placeholder="cases/my_agent"></label>
            <label>裁判 Profile
              <select class="select" id="afProfile">
                <option value="general" ${state.judge_profile === "general" ? "selected" : ""}>general（通用）</option>
                <option value="campus" ${state.judge_profile === "campus" ? "selected" : ""}>campus（校园场景）</option>
              </select>
            </label>
          </div>

          ${isHttp ? `<div class="set-section">
            <div class="set-head"><strong>HTTP / OpenAI 兼容配置</strong><span class="hint">支持离线录制与回放</span></div>
            <div class="form-grid2">
              <label>Base URL<input class="search" id="afBaseUrl" value="${esc(state.http.base_url)}" placeholder="https://api.openai.com/v1"></label>
              <label>模型名称<input class="search" id="afModel" value="${esc(state.http.model)}" placeholder="如 gpt-4.1-mini / deepseek-chat"></label>
            </div>
            <label>API Key
              <div class="set-row">
                <input class="search" id="afApiKey" type="password" autocomplete="off" value="${esc(state.api_key)}" placeholder="${existing?.has_secret ? "已保存密钥，留空保持不变" : "输入 API Key（写入 .local/agent_secrets.json）"}">
                <button type="button" class="btn" id="afTestBtn">测试连通性</button>
              </div>
            </label>
            <div class="set-test-msg" id="afTestMsg"></div>
            <div class="form-grid2">
              <label>密钥引用（可选，如 env:MY_KEY）<input class="search" id="afSecretRef" value="${esc(state.http.secret_ref)}" placeholder="留空自动使用本地密钥库"></label>
              <label>录制目录<input class="search" id="afRecs" value="${esc(state.recordings_dir)}" placeholder="recordings/my_agent"></label>
            </div>
            <div class="form-grid2">
              <label>超时（秒）<input class="search" id="afTimeout" type="number" min="1" max="600" step="1" value="${esc(state.http.timeout_s)}"></label>
              <label>Temperature<input class="search" id="afTemp" type="number" min="0" max="2" step="0.1" value="${esc(state.http.temperature)}"></label>
            </div>
            <label>System Prompt（可选）<textarea id="afSysPrompt" placeholder="可选系统提示词">${esc(state.http.system_prompt)}</textarea></label>
          </div>` : ""}

          ${isOtel ? `<div class="set-section">
            <div class="set-head"><strong>OTel 离线回放配置</strong><span class="hint">读取 OpenTelemetry / OpenInference 导出录制</span></div>
            <label>录制目录（recordings_dir）<input class="search" id="afRecs" value="${esc(state.recordings_dir)}" placeholder="recordings/otel/my_agent"></label>
            <div class="form-grid2">
              <label>OTel Suite 名称（可选）<input class="search" id="afOtelSuite" value="${esc(state.otel.suite)}" placeholder="默认同智能体 ID"></label>
              <label>Plan 工具名（可选，plan_tool）<input class="search" id="afPlanTool" value="${esc(state.otel.plan_tool)}" placeholder="如 update_plan"></label>
            </div>
          </div>` : ""}

          ${isBuiltin ? `<div class="set-section">
            <div class="set-head"><strong>内置适配器配置</strong></div>
            <div class="form-grid2">
              <label>内置适配器
                <select class="select" id="afBuiltin" ${isEdit && existing.protected ? "disabled" : ""}>
                  ${["onegzus", "library", "dsh", "campus_copilot"].map((b) => `<option value="${b}" ${state.builtin_adapter === b ? "selected" : ""}>${b}</option>`).join("")}
                </select>
              </label>
              <label>录制目录（可选）<input class="search" id="afRecs" value="${esc(state.recordings_dir)}" placeholder="如 recordings/onegzus"></label>
            </div>
          </div>` : ""}

          <div>
            <div style="font-size:12px;color:var(--fg-muted);margin-bottom:4px">上报能力（Capabilities）</div>
            <div class="cap-grid">${capsHtml}</div>
          </div>

          ${!isEdit ? `<label class="check"><input type="checkbox" id="afInitScaffold" ${state.init_scaffold ? "checked" : ""}> 自动初始化示例用例与 <code>tools.yaml</code></label>` : ""}
        </div>
        <div class="modal-foot">
          <button type="button" class="btn" id="afBackBtn">返回</button>
          <button type="button" class="btn primary" id="afSaveBtn">${isEdit ? "保存修改" : "创建智能体"}</button>
        </div>`, { xl: true });

      const modalEl = $("#modal");
      $("#afBackBtn").onclick = () => { if (onBack) onBack(); else closeModal(); };
      $("#afCases").oninput = () => { state.casesTouched = true; };
      if ($("#afRecs")) $("#afRecs").oninput = () => { state.recsTouched = true; };
      if (!isEdit) {
        $("#afId").oninput = () => {
          state.id = $("#afId").value.trim();
          syncAutoPaths();
          if (!state.casesTouched) $("#afCases").value = state.cases_dir;
          if (!state.recsTouched && $("#afRecs")) $("#afRecs").value = state.recordings_dir;
        };
      }
      $("#afType").onchange = () => {
        capture();
        if (!isEdit) {
          state.capabilities = new Set(
            state.adapter_type === "http" ? ["generate"] :
            state.adapter_type === "otel" ? ["tool_call", "observation", "retrieve", "generate"] :
            ALL_CAPS
          );
          syncAutoPaths();
        }
        render();
      };

      if ($("#afTestBtn")) {
        $("#afTestBtn").onclick = async (e) => {
          capture();
          const btn = e.target, msg = $("#afTestMsg");
          if (!state.http.base_url.trim() || !state.http.model.trim()) {
            msg.className = "set-test-msg bad";
            msg.textContent = "请先填写 Base URL 和模型名称";
            return;
          }
          btn.disabled = true;
          btn.textContent = "测试中…";
          msg.className = "set-test-msg muted";
          msg.textContent = "正在连接 HTTP 接口…";
          try {
            const payload = {
              http: {
                base_url: state.http.base_url.trim(),
                model: state.http.model.trim(),
                timeout_s: state.http.timeout_s,
                temperature: state.http.temperature,
                secret_ref: state.http.secret_ref.trim() || null,
              },
              api_key: state.api_key,
            };
            if (isEdit) payload.agent_id = existing.id;
            const res = await post("/api/agents/test", payload);
            msg.className = `set-test-msg ${res.ok ? "ok" : "bad"}`;
            const lat = res.latency_ms != null ? `（${Math.round(res.latency_ms)}ms）` : "";
            msg.textContent = `${res.ok ? "✓" : "✕"} ${res.detail || (res.ok ? "连接成功" : "连接失败")}${lat}`;
          } catch (err) {
            msg.className = "set-test-msg bad";
            msg.textContent = `✕ ${err.message}`;
          } finally {
            btn.disabled = false;
            btn.textContent = "测试连通性";
          }
        };
      }

      $("#afSaveBtn").onclick = async (e) => {
        capture();
        const btn = e.target;
        const id = isEdit ? existing.id : state.id.trim();
        if (!id) return toast("请填写智能体 ID");
        if (!state.name.trim()) return toast("请填写显示名称");
        if (!state.cases_dir.trim()) return toast("请填写用例目录");

        const body = {
          name: state.name.trim(),
          short: state.short.trim(),
          description: state.description.trim(),
          adapter_type: state.adapter_type,
          cases_dir: state.cases_dir.trim(),
          recordings_dir: state.recordings_dir.trim() || null,
          judge_profile: state.judge_profile,
          capabilities: [...state.capabilities],
        };
        if (state.adapter_type === "http") {
          body.http = {
            base_url: state.http.base_url.trim(),
            model: state.http.model.trim(),
            system_prompt: state.http.system_prompt,
            timeout_s: state.http.timeout_s,
            temperature: state.http.temperature,
            secret_ref: state.http.secret_ref.trim() || null,
          };
          body.otel = null;
          body.builtin_adapter = null;
          if (state.api_key.trim()) body.api_key = state.api_key.trim();
        } else if (state.adapter_type === "otel") {
          body.otel = {
            suite: state.otel.suite.trim() || id,
            plan_tool: state.otel.plan_tool.trim() || null,
          };
          body.http = null;
          body.builtin_adapter = null;
        } else {
          body.builtin_adapter = state.builtin_adapter;
          body.http = null;
          body.otel = null;
        }

        btn.disabled = true;
        btn.textContent = "保存中…";
        try {
          if (isEdit) {
            await patch(`/api/agents/${encodeURIComponent(id)}`, body);
            toast(`已更新 ${body.name}`);
          } else {
            body.id = id;
            body.init_scaffold = state.init_scaffold;
            await post("/api/agents", body);
            toast(`已创建智能体 ${body.name}`);
          }
          await refreshCatalogAndUI();
          if (onBack) onBack();
          else closeModal({ confirmed: true });
        } catch (err) {
          toast(err.message || "保存失败");
          btn.disabled = false;
          btn.textContent = isEdit ? "保存修改" : "创建智能体";
        }
      };
    }

    render();
    tourNotify("modal:settings:open", { tab: mainTab });
  }

  function agentDeleteModal(agent, onBack) {
    openModal(`
      <div class="modal-head"><span>删除被测智能体</span><span class="mono subtle">${esc(agent.id)}</span></div>
      <div class="modal-body">
        <div class="del-warn">
          确定删除 <b>${esc(agent.name)}</b>（<code>${esc(agent.id)}</code>）？<br>
          默认仅移除注册配置 <code>agents/${esc(agent.id)}.yaml</code>，不会删除磁盘上的用例、录制与历史运行。
        </div>
        <div class="del-checks">
          <div style="font-size:12px;color:var(--fg-muted);font-weight:500">可选磁盘清理（不可恢复，勾选任一项需输入 ID 二次确认）</div>
          <label class="check"><input type="checkbox" id="delCases"> 同时删除用例目录（<code>${esc(agent.cases_dir)}</code>）</label>
          <label class="check"><input type="checkbox" id="delRecs" ${agent.recordings_dir ? "" : "disabled"}> 同时删除录制目录（<code>${esc(agent.recordings_dir || "无")}</code>）</label>
          <label class="check"><input type="checkbox" id="delResults"> 同时删除历史运行结果（<code>results/</code> 中属于该对象的运行）</label>
        </div>
        <div id="delConfirmWrap" hidden>
          <label>请输入智能体 ID <code>${esc(agent.id)}</code> 以确认清理磁盘文件
            <input class="search" id="delConfirmId" autocomplete="off" placeholder="${esc(agent.id)}">
          </label>
        </div>
      </div>
      <div class="modal-foot">
        <button type="button" class="btn" id="delBackBtn">取消</button>
        <button type="button" class="btn danger" id="delGoBtn">确认删除</button>
      </div>`, { wide: true });

    const syncConfirm = () => {
      const wantDisk = $("#delCases").checked || $("#delRecs").checked || $("#delResults").checked;
      $("#delConfirmWrap").hidden = !wantDisk;
      $("#delGoBtn").disabled = wantDisk && $("#delConfirmId").value.trim() !== agent.id;
    };
    $("#delCases").onchange = syncConfirm;
    $("#delRecs").onchange = syncConfirm;
    $("#delResults").onchange = syncConfirm;
    $("#delConfirmId").oninput = syncConfirm;
    syncConfirm();

    $("#delBackBtn").onclick = () => { if (onBack) onBack(); else closeModal(); };
    $("#delGoBtn").onclick = async (e) => {
      const btn = e.target;
      const delete_cases = $("#delCases").checked;
      const delete_recordings = $("#delRecs").checked;
      const delete_results = $("#delResults").checked;
      const wantDisk = delete_cases || delete_recordings || delete_results;
      const confirm_id = wantDisk ? $("#delConfirmId").value.trim() : null;
      if (wantDisk && confirm_id !== agent.id) {
        return toast(`请输入 ${agent.id} 以确认删除`);
      }
      btn.disabled = true;
      btn.textContent = "删除中…";
      try {
        const res = await del(`/api/agents/${encodeURIComponent(agent.id)}`, {
          confirm_id,
          delete_cases,
          delete_recordings,
          delete_results,
        });
        await refreshCatalogAndUI();
        const extra = res.deleted_paths?.length ? `（已清理 ${res.deleted_paths.length} 处磁盘目录）` : "";
        toast(`已删除 ${agent.name}${extra}`);
        if (onBack) onBack();
        else closeModal({ confirmed: true });
      } catch (err) {
        toast(err.message || "删除失败");
        btn.disabled = false;
        btn.textContent = "确认删除";
      }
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
    const url = `/api/runs/${encodeURIComponent(runId)}/report`;
    const a = document.createElement("a");
    a.href = url;
    a.download = `agentlens-report-${runId}.html`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    toastAction(`<span>正在下载 HTML 报告…</span><button type="button" id="repCliBtn">命令行复现</button><button type="button" class="toast-close" data-toast-close aria-label="关闭通知">✕</button>`, 5000);
    $("#repCliBtn")?.addEventListener("click", () => {
      openModal(`<div class="modal-head">导出 HTML 报告</div><div class="modal-body">
        <div>已提供直接下载，也可在仓库根目录用命令行离线生成：</div>
        <pre class="code">.venv/bin/python -m agentlens report ${esc(runId)}</pre>
        <div class="hint">输出至 results/${esc(runId)}/report.html；加 --baseline &lt;run_id&gt; 附门禁结论。</div></div>
        <div class="modal-foot"><a class="btn" href="${url}" download="agentlens-report-${esc(runId)}.html">重新下载</a><button class="btn" id="cpGo">复制命令</button><button class="btn primary" data-close>关闭</button></div>`);
      $("#cpGo").onclick = () => navigator.clipboard?.writeText(`.venv/bin/python -m agentlens report ${runId}`).then(() => toast("已复制"), () => toast("复制失败，请手动复制"));
    });
  }

  function cmdk() {
    const pages = [["体检概览", "overview"], ["评测记录", "runs"], ["追踪检索", "traces"], ["缺陷定位", "defects"], ["人工复核", "annotate"], ["裁判校准", "evaluators"], ...(isAdmin() ? [["成员", "users"]] : [])];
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

  // 术语表：侧栏不再单设按钮，折叠在引导气泡里（见 tourGo）；? 键仍可整表打开
  const GLOSSARY = [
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

  function glossary() {
    openModal(`<div class="modal-head">术语</div><div class="modal-body"><dl class="gloss">${GLOSSARY.map(([a, b]) => `<dt>${a}</dt><dd>${b}</dd>`).join("")}</dl></div>
      <div class="modal-foot"><span class="hint" style="margin-right:auto">Esc 关闭 · ⌘K 搜索</span><button class="btn" data-close>关闭</button></div>`);
  }

  // ---------------------------------------------------------------- 可交互新手引导（主题选择 + 实操监听 + 非阻塞高亮）
  const T = {
    i: -1,
    mode: "full",
    els: null,
    steps: [],
    glossOpen: false,
    target: null,
    place: null,
    dock: null,
    noDim: false,
    createdRunId: null,
    activeJobId: null,
    closingModal: false,
    autoTimer: null,
    stepGen: 0,
  };

  function tourContext() {
    const target = S.target || validTargets()[0] || "";
    const targetName = S.catalog?.targets?.[target] || target || "当前对象";
    const suites = targetSuites(target, false);
    const primarySuite = suites[0] || primarySuiteOf(target);
    const targetRuns = S.runs.filter((r) => r.source !== "chat" && (!suites.length || suites.includes(r.suite)));
    const created = T.createdRunId ? runById(T.createdRunId) : null;
    const latestRun = created || latestOf(primarySuite) || targetRuns[0] || S.runs.find((r) => r.source !== "chat" && !isEval(r.suite)) || null;
    let comparePair = null;
    const suitePool = latestRun
      ? S.runs.filter((r) => r.source !== "chat" && r.suite === latestRun.suite)
      : targetRuns;
    if (suitePool.length >= 2) {
      comparePair = [suitePool[1].run_id, suitePool[0].run_id];
    } else {
      const bySuite = new Map();
      for (const r of S.runs) {
        if (r.source === "chat" || isEval(r.suite)) continue;
        const arr = bySuite.get(r.suite) || [];
        arr.push(r);
        bySuite.set(r.suite, arr);
        if (arr.length >= 2) { comparePair = [arr[1].run_id, arr[0].run_id]; break; }
      }
    }
    const defects = S.defects || S.catalog?.defects || [];
    const defect = defects.find((d) => d.object === targetName) || defects[0] || null;
    return { target, targetName, primarySuite, latestRun, comparePair, defect };
  }

  async function resolveTourPeek(runId) {
    if (!runId) return null;
    try {
      const d = await api(`/api/runs/${runId}`);
      const pick = d.rows.find((r) => r.trace.layer && conflict(r)) || d.rows.find((r) => r.trace.layer) || d.rows[0];
      return pick ? encodeURIComponent(rowKey(pick)) : null;
    } catch {
      return null;
    }
  }

  async function resolveTourQueue(target, targetName) {
    try {
      const queues = (await api("/api/queues")).queues || [];
      const matches = (x) => (x.items || []).some((it) => targetOfRun(it.run_id) === target) || Boolean(targetName && String(x.name || "").includes(targetName));
      const picked = queues.find((x) => x.blind && x.items?.length && matches(x))
        || queues.find((x) => x.items?.length && matches(x))
        || queues.find((x) => x.blind && x.items?.length)
        || queues.find((x) => x.items?.length);
      return picked ? picked.id : null;
    } catch {
      return null;
    }
  }

  function buildTourSteps(mode = "full") {
    const admin = isAdmin();
    const steps = [];

    const addEnvSteps = () => {
      steps.push({
        id: "target",
        phase: "环境与对象",
        route: "#/overview",
        sel: () => (innerWidth <= 900 ? "#mobileTargetSel" : "#navTargetWrap"),
        place: "right",
        title: "切换被测对象",
        body: "左上角选择当前要体检的智能体，全站概览、评测记录、缺陷定位与人工复核都会<b>随对象自动联动</b>。",
        tryText: "可直接切换下拉框体验数据联动，或点「下一步」继续。",
      });
      if (admin) {
        steps.push({
          id: "mode_entry",
          phase: "环境与对象",
          route: "#/overview",
          sel: () => (innerWidth <= 900 ? "#mobileMode" : "#modeBtn"),
          spotSels: () => (innerWidth <= 900 ? ["#mobileMode"] : ["#settingsBtn", "#modeBtn"]),
          place: "right",
          title: "运行模式与系统设置",
          body: () => `当前处于<b>${S.catalog?.mode === "live" ? "在线 API" : "离线回放"}</b>模式。点击左下角「设置」或模式按钮，可随时切换在线/离线、配置 API 密钥与管理被测智能体。`,
          tryText: "动手试一试：直接点击高亮的「设置」或模式按钮打开设置弹窗。",
          cta: { label: "打开设置弹窗", run: () => settingsModal("general") },
        });
        steps.push({
          id: "settings_modal",
          phase: "环境与对象",
          sel: "#modal .modal",
          dock: "bl",
          noDim: true,
          onEnter: () => { if (!$("#modal").classList.contains("on")) settingsModal("general"); },
          title: "切换在线/离线与 API 配置",
          body: "你可以直接在弹窗里操作：<br>1. 切换<b>离线回放 / 在线 API</b>（离线零费用，在线可联网调裁判与实时录制）<br>2. 在<b>接入 API</b>填写 Base URL / Key 并点「测试连接」<br>3. 切到顶部<b>被测智能体</b> Tab 新增或测试自定义智能体。",
          tryText: "试着切换模式或查看 Tab；点击「保存设置」或「取消」关闭弹窗后自动继续。",
        });
      }
    };

    const addRunSteps = () => {
      if (!admin) return;
      steps.push({
        id: "run_entry",
        phase: "实操体检",
        route: "#/overview",
        sel: '.page-head [data-act="newrun"]',
        place: "bottom",
        title: "亲手发起一次离线体检",
        body: "接下来实际跑一次体检，看完整的提交、进度与结果回写。点击右上角<b>「发起体检」</b>打开配置窗口。",
        tryText: "动手试一试：点击右上角「发起体检」按钮。",
        cta: { label: "打开体检弹窗", run: () => newRunModal() },
      });
      steps.push({
        id: "run_submit",
        phase: "实操体检",
        sel: "#modal .modal",
        dock: "bl",
        noDim: true,
        onEnter: () => { if (!$("#modal").classList.contains("on")) newRunModal(); },
        title: "运行 3 秒快速离线体检",
        body: "默认已选<b>快速离线体检</b>：回放本地录制，约 3 秒完成、零网络与费用开销，作为临时运行也不会覆盖正式命名结论。<br>若需真实联网复测，切到在线 API 后可选「深度在线复测」。",
        tryText: "点击弹窗右下角「开始体检」看真实运行过程，或点「下一步」用已有记录演示。",
      });
      steps.push({
        id: "run_progress",
        phase: "实操体检",
        shouldSkip: () => !T.activeJobId && !S.jobs.some(isJobActive),
        sel: "#jobDock",
        dock: "bl",
        noDim: true,
        title: "异步运行进度与结果回写",
        body: "任务在后台异步执行，不会锁死页面。右下角<b>任务胶囊</b>实时展示进度与当前用例（随时可取消）；完成后新结果会自动刷新到概览与评测记录。",
        tryText: "正在运行中…等待 2–3 秒跑完后将自动更新结果。",
      });
    };

    const addAnalyzeSteps = () => {
      steps.push({
        id: "overview_heat",
        phase: "下钻定位",
        route: "#/overview",
        sel: [".heat", ".kpis"],
        spotWrap: (el) => el.closest(".panel") || el,
        place: "right",
        title: "体检概览与热力图下钻",
        body: "上方是可靠性分、失败数与高频归因层；<b>维度 × 归因层</b>热力图按 L0–L6 聚合失败，色越深问题越集中。",
        tryText: "动手试一试：点击热力图任意带数字的格子直接下钻，或点「下一步」。",
      });
      steps.push({
        id: "runs_compare",
        phase: "下钻定位",
        route: "#/runs",
        sel: ".table-wrap",
        place: "bottom",
        title: "评测记录与版本对比",
        body: "这里汇总全部历史评测（勾选「显示临时运行」可查看刚才跑的体验记录）。<b>勾选同用例集的两条运行</b>，点击右上角「对比所选」即可做回归与门禁检查。",
        tryText: "可勾选两行点击「对比所选」，或点「下一步」直接查看对比结果示例。",
      });
      steps.push({
        id: "compare_result",
        phase: "下钻定位",
        resolveRoute: () => {
          const { comparePair } = tourContext();
          return comparePair ? `#/compare/${comparePair[0]}/${comparePair[1]}` : null;
        },
        sel: ".kpis",
        spotSels: [".page-head", ".kpis"],
        place: "bottom",
        title: "回归对比与门禁结论",
        body: "右上角直接给出<b>门禁放行 / 拦截</b>结论；下方对比分数、失败数、p90 耗时波动与显著性，并按「新增失败 / 已修复 / 换层」分类核对。",
      });
      steps.push({
        id: "trace_summary",
        phase: "下钻定位",
        resolveRoute: async () => {
          const { latestRun } = tourContext();
          if (!latestRun) return null;
          const peek = await resolveTourPeek(latestRun.run_id);
          return peek ? `#/runs/${latestRun.run_id}?verdict=fail&peek=${peek}` : `#/runs/${latestRun.run_id}?verdict=fail`;
        },
        sel: [".drawer.on .dr-summary", "#tabBody .filters"],
        spotSels: [".drawer.on .dr-head", ".drawer.on .dr-mode-tabs", ".drawer.on .dr-summary"],
        place: "left",
        title: "追踪抽屉：诊断摘要",
        body: "点击任意记录会滑出诊断抽屉，默认先给结论：<b>归因层、失败检查项、智能体回答</b>一屏读完，顶部 ≠ 表示规则与 LLM 裁判分歧。",
        tryText: "动手试一试：点击抽屉顶部「执行链路」查看完整调用步骤，或点「下一步」。",
      });
      steps.push({
        id: "trace_chain",
        phase: "下钻定位",
        resolveRoute: async () => {
          const { latestRun } = tourContext();
          if (!latestRun) return null;
          const peek = await resolveTourPeek(latestRun.run_id);
          return peek ? `#/runs/${latestRun.run_id}?verdict=fail&peek=${peek}` : null;
        },
        drMode: "trace",
        sel: ".drawer.on .tree",
        place: "right",
        title: "执行链路与证据定位",
        body: "按步骤还原规划、工具调用、观测、生成等 span；左侧<b>琥珀色竖条</b>标出判定依据的证据 span，右侧对照回答与标红违规词（支持 J / K 切换上下条）。",
      });
      steps.push({
        id: "defects_loop",
        phase: "下钻定位",
        resolveRoute: () => {
          const { defect } = tourContext();
          return defect ? `#/defects/${encodeURIComponent(defect.id)}` : "#/defects";
        },
        sel: [".tl", ".table-wrap"],
        place: "top",
        title: "缺陷定位：6 步修复闭环",
        body: "主线第 3 步将高频失败沉淀为缺陷工单，串联<b>复现 → 归因 → 补丁 → 验证 → 裁决 → 审批</b> 6 个阶段，并附三组对照验证补丁真实有效。",
        tryText: "可点击任意阶段的「展开」查看原始证据，或点「下一步」。",
      });
      steps.push({
        id: "annotate_focus",
        phase: "人工复核",
        resolveRoute: async () => {
          const { target, targetName } = tourContext();
          const qid = await resolveTourQueue(target, targetName);
          return qid ? `#/annotate/${encodeURIComponent(qid)}` : "#/annotate";
        },
        sel: [".focus", ".table-wrap"],
        dock: "br",
        title: "人工复核与盲评校准",
        body: "主线第 4 步用于复核分歧与校准裁判。<b>盲评队列</b>先隐藏机器结论，人工提交后揭晓并计入人机一致性 κ。<br><span class=\"subtle\">提示：此处仅作界面演示，可试选体验交互，无需提交以免影响真实 κ 统计。</span>",
        tryText: "小技巧：随时按 ⌘K 全局搜索、? 打开术语表，或从左下角「引导」分主题重开。",
      });
    };

    if (mode === "settings") {
      addEnvSteps();
    } else if (mode === "analyze") {
      addAnalyzeSteps();
    } else {
      addEnvSteps();
      addRunSteps();
      addAnalyzeSteps();
    }
    return steps;
  }

  function tourMenu() {
    tourEnd(false);
    closeModal();
    const admin = isAdmin();
    const root = document.createElement("div");
    root.innerHTML = `<div class="tour-menu-scrim" data-t="close"></div>
      <div class="tour-welcome" role="dialog" aria-modal="true" aria-label="选择新手引导主题">
        <h3>AgentLens 实操引导</h3>
        <p>引导期间不锁死页面，你可以直接点击控件、切换在线/离线、发起体检并查看真实结果。</p>
        <div class="tour-topics">
          <button type="button" class="tour-topic" data-topic="full">
            <div class="tour-topic-head"><span>完整实操闭环</span><span class="badge pass">推荐</span></div>
            <div class="tour-topic-desc">${admin
              ? "切换对象 → 在线/离线与 API 设置 → 亲手跑一次 3 秒离线体检 → 热力图下钻、版本对比、执行链路、缺陷闭环与人工复核。"
              : "切换对象 → 热力图下钻 → 版本对比与门禁 → 追踪抽屉执行链路 → 缺陷闭环与人工复核。"}</div>
          </button>
          ${admin ? `<button type="button" class="tour-topic" data-topic="settings">
            <div class="tour-topic-head"><span>在线/离线切换与 API / 智能体设置</span><span class="badge">约 1 分钟</span></div>
            <div class="tour-topic-desc">直接进入设置弹窗，演示离线回放与在线 API 切换、LLM 裁判 / 被测智能体接口测试，以及自定义智能体接入。</div>
          </button>` : ""}
          <button type="button" class="tour-topic" data-topic="analyze">
            <div class="tour-topic-head"><span>定位失败、对比回归与人工复核</span><span class="badge">约 1 分钟</span></div>
            <div class="tour-topic-desc">跳过环境配置与运行，直接演练热力图下钻、门禁对比、追踪抽屉执行链路、缺陷 6 步闭环与盲评复核。</div>
          </button>
        </div>
        <div class="foot">
          <span class="hint">快捷键：⌘K 搜索 · ? 术语表</span>
          <button type="button" class="btn ghost sm" data-t="close">暂不需要</button>
        </div>
      </div>`;
    document.body.appendChild(root);
    T.els = { root, menu: true };
    root.onclick = (e) => {
      const topic = e.target.closest("[data-topic]")?.dataset.topic;
      if (topic) { root.remove(); T.els = null; tourStart(topic); return; }
      if (e.target.closest("[data-t='close']")) tourEnd(false);
    };
  }

  async function tourStart(mode = "full") {
    tourEnd(false);
    closeModal();
    T.mode = mode;
    T.createdRunId = null;
    T.activeJobId = null;
    T.steps = buildTourSteps(mode);
    if (!T.steps.length) return toast("当前没有可演示的引导步骤");
    const root = document.createElement("div");
    root.innerHTML = `<div class="tour-spot"></div><div class="tour-pop" role="dialog" aria-label="新手引导"></div>`;
    document.body.appendChild(root);
    T.els = { root, spot: $(".tour-spot", root), pop: $(".tour-pop", root) };
    root.addEventListener("toggle", (e) => { T.glossOpen = e.target.open; tourLayout(); }, true);
    root.addEventListener("click", (e) => {
      const a = e.target.closest("[data-t]")?.dataset.t;
      if (a === "next") tourAdvance(1);
      else if (a === "prev") tourAdvance(-1);
      else if (a === "skip") tourEnd(true);
      else if (a === "cta") {
        const step = T.steps[T.i];
        step?.cta?.run?.();
      }
    });
    tourGo(0);
  }

  function tourAdvance(delta) {
    clearTimeout(T.autoTimer);
    T.autoTimer = null;
    const cur = T.steps[T.i];
    if ((cur?.id === "settings_modal" || cur?.id === "run_submit") && $("#modal").classList.contains("on")) {
      T.closingModal = true;
      closeModal();
      T.closingModal = false;
    }
    tourGo(T.i + delta);
  }

  function tourNotify(event, payload = {}) {
    if (!T.els?.pop || T.i < 0) return;
    const step = T.steps[T.i];
    if (!step) return;

    if (event === "modal:settings:open" && step.id === "mode_entry") {
      tourGo(T.i + 1);
      return;
    }
    if ((event === "modal:settings:mode" || event === "modal:settings:tab") && step.id === "settings_modal") {
      const tryEl = $(".tour-try", T.els.pop);
      if (tryEl) {
        tryEl.classList.add("done");
        const txt = $(".tour-try-text", tryEl);
        if (txt) txt.textContent = event === "modal:settings:mode"
          ? `已切换为「${payload.mode === "live" ? "在线 API" : "离线回放"}」预览！点击「保存设置」生效或「取消」不保存，关闭弹窗后自动继续。`
          : `已切换到「${payload.tab === "agents" ? "被测智能体" : "运行与 API"}」标签！关闭弹窗后自动继续。`;
      }
      setTimeout(() => tourLayout(), 60);
      return;
    }
    if (event === "modal:close" && step.id === "settings_modal" && !T.closingModal) {
      tourGo(T.i + 1);
      return;
    }
    if (event === "modal:newrun:open" && step.id === "run_entry") {
      tourGo(T.i + 1);
      return;
    }
    if (event === "job:started" && step.id === "run_submit") {
      T.activeJobId = payload.job?.job_id || null;
      tourGo(T.i + 1);
      return;
    }
    if (event === "job:finished") {
      if (payload.job?.run_id) T.createdRunId = payload.job.run_id;
      if (step.id === "run_progress") {
        const tryEl = $(".tour-try", T.els.pop);
        if (tryEl) {
          tryEl.classList.add("done");
          const txt = $(".tour-try-text", tryEl);
          if (txt) txt.textContent = `体检已完成（${payload.job?.pass ?? 0} 通过 / ${payload.job?.fail ?? 0} 失败）！正在带你查看最新结果…`;
        }
        clearTimeout(T.autoTimer);
        T.autoTimer = setTimeout(() => {
          if (T.els?.pop && T.steps[T.i]?.id === "run_progress") tourGo(T.i + 1);
        }, 1200);
      }
      return;
    }
    if (event === "job:ended" && step.id === "run_progress") {
      const tryEl = $(".tour-try", T.els.pop);
      if (tryEl) {
        const txt = $(".tour-try-text", tryEl);
        if (txt) txt.textContent = "任务已结束，点击「下一步」使用已有记录继续演示。";
      }
      return;
    }
    if (event === "target:changed" && step.id === "target") {
      const tryEl = $(".tour-try", T.els.pop);
      if (tryEl) {
        tryEl.classList.add("done");
        const txt = $(".tour-try-text", tryEl);
        if (txt) txt.textContent = `已切换为「${S.catalog?.targets?.[payload.target] || payload.target}」，后续步骤将跟随此对象。`;
      }
      setTimeout(() => tourLayout(), 80);
    }
  }

  async function tourGo(i) {
    clearTimeout(T.autoTimer);
    T.autoTimer = null;
    if (i >= T.steps.length) return tourEnd(true, true);
    if (i < 0 || !T.els?.pop) return;
    const gen = ++T.stepGen;
    T.i = i;
    const step = T.steps[i];
    if (typeof step.shouldSkip === "function" && step.shouldSkip()) return tourGo(i + 1);

    const { pop, spot } = T.els;
    pop.style.opacity = "0";

    const targetRoute = typeof step.resolveRoute === "function" ? await step.resolveRoute() : step.route;
    if (gen !== T.stepGen || !T.els?.pop) return;
    if (typeof step.resolveRoute === "function" && !targetRoute) return tourGo(i + 1);

    if (targetRoute && location.hash !== targetRoute) {
      location.hash = targetRoute;
      await new Promise((r) => setTimeout(r, 80));
      if (gen !== T.stepGen || !T.els?.pop) return;
    }

    if (typeof step.onEnter === "function") {
      step.onEnter();
      await new Promise((r) => setTimeout(r, 80));
      if (gen !== T.stepGen || !T.els?.pop) return;
    }

    if (step.drMode || step.drTab) {
      if (!(await waitFor(".drawer.on .dr-mode-tabs"))) return tourGo(i + 1);
      if (gen !== T.stepGen || !T.els?.pop) return;
      if (step.drMode) $(`.drawer.on .dr-mode-tabs [data-dr-mode="${step.drMode}"]`)?.click();
      if (step.drTab) $(`.drawer.on .detail .tabs [data-tab="${step.drTab}"]`)?.click();
    }

    const sel = typeof step.sel === "function" ? step.sel() : step.sel;
    const el = sel ? await waitFor(sel, step.id === "run_progress" ? 2500 : 5000) : null;
    if (gen !== T.stepGen || !T.els?.pop) return;
    if (sel && !el) return tourGo(i + 1);

    if (el && !step.dock) el.scrollIntoView({ block: "nearest" });
    const bodyHtml = typeof step.body === "function" ? step.body() : step.body;
    const tryHtml = step.tryText
      ? `<div class="tour-try"><span class="tour-try-dot"></span><div><div class="tour-try-text">${step.tryText}</div>${step.cta ? `<div class="tour-try-acts"><button type="button" class="btn sm" data-t="cta">${esc(step.cta.label)}</button></div>` : ""}</div></div>`
      : "";
    pop.innerHTML = `
      <div class="step">
        <span class="step-meta">${step.phase ? `<span class="phase-tag">${esc(step.phase)}</span>` : ""}<span>${i + 1} / ${T.steps.length}</span></span>
        <button type="button" data-t="skip" title="Esc">退出引导 ✕</button>
      </div>
      <h3>${step.title}</h3>
      <p>${bodyHtml}</p>
      ${tryHtml}
      <details class="tour-gloss" ${T.glossOpen ? "open" : ""}><summary>术语速查</summary><dl class="gloss">${GLOSSARY.map(([a, b]) => `<dt>${a}</dt><dd>${b}</dd>`).join("")}</dl></details>
      <div class="dots">${T.steps.map((_, k) => `<i class="${k === i ? "on" : ""}"></i>`).join("")}</div>
      <div class="foot"><span class="hint">可直接操作页面</span>
        ${i ? `<button type="button" class="btn sm" data-t="prev">上一步</button>` : ""}
        <button type="button" class="btn sm primary" data-t="next">${i === T.steps.length - 1 ? "完成" : "下一步"}</button></div>`;
    const primaryEl = el && typeof step.spotWrap === "function" ? step.spotWrap(el) : el;
    const rawSpotSels = typeof step.spotSels === "function" ? step.spotSels() : step.spotSels;
    const spotTargets = Array.isArray(rawSpotSels)
      ? rawSpotSels.map((s) => $(s)).filter((x) => x && x.getBoundingClientRect().width)
      : [];
    T.target = primaryEl;
    T.targets = spotTargets.length ? spotTargets : (primaryEl ? [primaryEl] : []);
    T.place = step.place || null;
    T.dock = step.dock || null;
    T.noDim = Boolean(step.noDim);
    spot.classList.toggle("nodim", T.noDim);
    tourLayout();
    pop.style.opacity = "1";
  }

  function tourLayout() {
    if (!T.els?.pop) return;
    const { spot, pop } = T.els;
    const W = innerWidth, H = innerHeight, pad = 6, gap = 12;
    const pw = pop.offsetWidth, ph = pop.offsetHeight;
    let box = null;
    const rects = (T.targets || (T.target ? [T.target] : []))
      .filter((el) => el && el.isConnected)
      .map((el) => el.getBoundingClientRect())
      .filter((r) => r.width && r.height);
    if (rects.length) {
      const l = Math.min(...rects.map((r) => r.left));
      const t = Math.min(...rects.map((r) => r.top));
      const r = Math.max(...rects.map((r) => r.right));
      const b = Math.max(...rects.map((r) => r.bottom));
      box = { l: Math.max(4, l - pad), t: Math.max(4, t - pad), r: Math.min(W - 4, r + pad), b: Math.min(H - 4, b + pad) };
      spot.style.opacity = "1";
      Object.assign(spot.style, { left: `${box.l}px`, top: `${box.t}px`, width: `${box.r - box.l}px`, height: `${box.b - box.t}px` });
    }
    if (!box) spot.style.opacity = "0";

    if (T.dock === "br") {
      pop.style.left = `${Math.max(12, W - pw - 18)}px`;
      pop.style.top = `${Math.max(12, H - ph - 18)}px`;
      return;
    }
    if (T.dock === "bl") {
      pop.style.left = `18px`;
      pop.style.top = `${Math.max(12, H - ph - 18)}px`;
      return;
    }
    if (!box) {
      pop.style.left = `${Math.max(12, W - pw - 18)}px`;
      pop.style.top = `${Math.max(12, H - ph - 18)}px`;
      return;
    }
    const fits = { bottom: H - box.b >= ph + gap, top: box.t >= ph + gap, right: W - box.r >= pw + gap, left: box.l >= pw + gap };
    const side = [T.place, "bottom", "top", "right", "left"].filter(Boolean).find((s) => fits[s]) || "br";
    let x, y;
    if (side === "bottom") { x = box.l; y = box.b + gap; }
    else if (side === "top") { x = box.l; y = box.t - ph - gap; }
    else if (side === "right") { x = box.r + gap; y = box.t; }
    else if (side === "left") { x = box.l - pw - gap; y = box.t; }
    else { x = W - pw - 18; y = H - ph - 18; }
    pop.style.left = `${Math.max(12, Math.min(W - pw - 12, x))}px`;
    pop.style.top = `${Math.max(12, Math.min(H - ph - 12, y))}px`;
  }

  function waitFor(sel, timeout = 5000) {
    const sels = Array.isArray(sel) ? sel : [sel];
    const hasDrawer = sels.some((s) => s.includes("drawer"));
    return new Promise((resolve) => {
      const t0 = Date.now();
      (function poll() {
        if (!$(".loading")) {
          for (const s of sels) {
            const el = $(s);
            if (el && el.getBoundingClientRect().width) {
              return setTimeout(() => resolve(el), hasDrawer ? 240 : 60);
            }
          }
        }
        if (Date.now() - t0 > timeout) return resolve(null);
        setTimeout(poll, 80);
      })();
    });
  }

  function tourEnd(done, finished = false) {
    clearTimeout(T.autoTimer);
    T.autoTimer = null;
    T.stepGen += 1;
    T.els?.root.remove();
    T.els = null;
    T.i = -1;
    T.target = null;
    T.targets = [];
    T.place = null;
    T.dock = null;
    T.noDim = false;
    T.glossOpen = false;
    if (done) {
      safeSet("al.tourDone", "1");
      if (finished) {
        toast("引导完成，可随时从左下角「引导」分主题重开");
        if (parseHash().parts[0] === "overview" || !parseHash().parts.length) rerender();
      }
    }
  }

  addEventListener("resize", () => tourLayout());
  document.addEventListener("scroll", () => tourLayout(), true);
  // 监听实操动作，自动衔接下一步
  addEventListener("hashchange", () => {
    if (!T.els?.pop || T.i < 0) return;
    const step = T.steps[T.i];
    if (!step) return;
    const { parts } = parseHash();
    if (step.id === "overview_heat" && parts[0] === "runs" && parts[1]) {
      tourGo(T.i + 1);
    } else if (step.id === "runs_compare" && parts[0] === "compare") {
      tourGo(T.i + 1);
    }
  });
  document.addEventListener("click", (e) => {
    if (!T.els?.pop || T.i < 0) return;
    const step = T.steps[T.i];
    if (step?.id === "trace_summary" && e.target.closest('.drawer.on [data-dr-mode="trace"]')) {
      setTimeout(() => { if (T.els?.pop && T.steps[T.i]?.id === "trace_summary") tourGo(T.i + 1); }, 120);
    }
  }, true);
  // 引导期间仅在非输入/非弹窗状态响应快捷键，不阻挡正常交互
  document.addEventListener("keydown", (e) => {
    if (!T.els) return;
    if (T.els.menu) {
      if (e.key === "Escape") { e.preventDefault(); e.stopImmediatePropagation(); tourEnd(false); }
      return;
    }
    if (!T.els.pop) return;
    if ($("#modal")?.classList.contains("on")) return;
    const tag = e.target instanceof Element ? e.target.tagName : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (e.target instanceof Element && e.target.closest(".tour-gloss > summary")) return;
    if (e.key === "ArrowRight") { e.preventDefault(); tourAdvance(1); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); tourAdvance(-1); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopImmediatePropagation(); tourEnd(true); }
  }, true);

  // ---------------------------------------------------------------- 账号、门禁与成员管理
  function syncUsersBadge(n) {
    S.pendingCount = n || 0;
    const b = $("#usersBadge");
    if (!b) return;
    b.textContent = S.pendingCount;
    b.hidden = !isAdmin() || !S.pendingCount;
  }

  function syncAuthUI() {
    const admin = isAdmin();
    const navUsers = $("#navUsers");
    if (navUsers) navUsers.hidden = !admin;
    syncUsersBadge(S.pendingCount);
    const settingsBtn = $("#settingsBtn");
    if (settingsBtn) settingsBtn.hidden = !admin;
    syncModeUI(S.catalog?.mode || "offline");
    const box = $("#navUser");
    if (!box) return;
    box.hidden = !S.user;
    if (!S.user) return;
    const nameEl = $("#navUserName");
    const roleEl = $("#navUserRole");
    const infoEl = $("#navUserInfo");
    const display = S.user.display_name || S.user.username;
    if (nameEl) nameEl.textContent = display;
    if (roleEl) {
      roleEl.className = `badge nav-text role-${S.user.role}`;
      roleEl.textContent = ROLE_LABEL[S.user.role] || S.user.role;
    }
    if (infoEl) infoEl.title = `${display} (@${S.user.username}) · ${ROLE_LABEL[S.user.role] || S.user.role}`;
  }

  function setMobileNav(open) {
    const sh = $("#shell"), btn = $("#mobileNavBtn");
    if (!sh) return;
    sh.classList.toggle("nav-open", Boolean(open));
    if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false");
  }

  function handleUnauthorized(msg = "登录已失效，请重新登录") {
    S.user = null;
    S.pendingCount = 0;
    S.focus = null;
    S.jobs = [];
    S.jobStates = {};
    S.cancelling.clear();
    clearTimeout(S.jobPollTimer);
    S.jobPollTimer = null;
    cache.clear();
    syncRunsBadge();
    renderJobDock();
    setMobileNav(false);
    const dr = $("#drawer");
    dr.classList.remove("on", "full");
    dr.setAttribute("aria-hidden", "true");
    $("#scrim").classList.remove("on");
    closeModal();
    tourEnd(false);
    showAuthGate({ mode: "login", needsSetup: false });
    if (msg) toast(msg);
  }

  function showAuthGate({ mode, needsSetup = S.needsSetup, pendingMsg = "" } = {}) {
    $("#shell").hidden = true;
    const gate = $("#authGate");
    gate.hidden = false;
    let tab = mode || (needsSetup ? "register" : "login");
    let errMsg = "";
    let noticeMsg = pendingMsg;

    const render = () => {
      const isReg = tab === "register";
      gate.innerHTML = `<div class="auth-card">
        <div class="auth-brand"><span class="logo-mark"></span><strong>AgentLens</strong><span>审计台</span></div>
        <div class="seg auth-tabs">
          <button type="button" data-auth-tab="login" class="${!isReg ? "on" : ""}">登录</button>
          <button type="button" data-auth-tab="register" class="${isReg ? "on" : ""}">${needsSetup ? "初始化管理员" : "注册"}</button>
        </div>
        ${needsSetup ? `<div class="auth-notice"><strong>首次使用 · 初始化管理员</strong>尚无账号，首个注册将成为管理员并直接登录。</div>` : ""}
        ${noticeMsg ? `<div class="auth-notice pending"><strong>注册申请已提交</strong>${esc(noticeMsg)}</div>` : ""}
        ${errMsg ? `<div class="auth-err" id="authErr">${esc(errMsg)}</div>` : ""}
        <form class="auth-form" id="authForm">
          <label>登录名<input class="search" name="username" autocomplete="username" required maxlength="32" placeholder="${isReg ? "2–32 位字母、数字、. _ -" : "输入登录名"}"></label>
          ${isReg ? `<label>姓名<input class="search" name="display_name" autocomplete="name" required maxlength="40" placeholder="用于标注与审批展示"></label>` : ""}
          <label>密码<input class="search" name="password" type="password" autocomplete="${isReg ? "new-password" : "current-password"}" required minlength="${isReg ? 8 : 1}" placeholder="${isReg ? "至少 8 位" : "输入密码"}"></label>
          ${isReg ? `<label>确认密码<input class="search" name="password2" type="password" autocomplete="new-password" required minlength="8" placeholder="再次输入密码"></label>` : ""}
          <button type="submit" class="btn primary" id="authSubmit">${isReg ? (needsSetup ? "创建管理员并登录" : "提交注册申请") : "登录"}</button>
        </form>
        <div class="hint" style="text-align:center">${isReg ? (needsSetup ? "注册后即可管理成员与查看全部审计数据" : "注册后需由管理员审核通过并分配角色") : "仅已审核成员可访问审计台数据"}</div>
      </div>`;

      $$("[data-auth-tab]", gate).forEach((b) => {
        b.onclick = () => {
          tab = b.dataset.authTab;
          errMsg = "";
          if (tab === "register") noticeMsg = "";
          render();
        };
      });

      const form = $("#authForm", gate);
      $("input[name=username]", form)?.focus();
      form.onsubmit = async (ev) => {
        ev.preventDefault();
        const fd = new FormData(form);
        const username = String(fd.get("username") || "").trim();
        const password = String(fd.get("password") || "");
        if (!username || !password) { errMsg = "请填写登录名和密码"; render(); return; }
        const btn = $("#authSubmit", form);
        btn.disabled = true;
        btn.textContent = isReg ? "提交中…" : "登录中…";
        try {
          if (isReg) {
            const display_name = String(fd.get("display_name") || "").trim();
            const password2 = String(fd.get("password2") || "");
            if (!display_name) { errMsg = "请填写姓名"; render(); return; }
            if (password.length < 8) { errMsg = "密码至少需要 8 位"; render(); return; }
            if (password !== password2) { errMsg = "两次输入的密码不一致"; render(); return; }
            const res = await post("/api/auth/register", { username, display_name, password });
            if (res.authenticated && res.user) {
              S.user = res.user;
              S.needsSetup = false;
              toast("管理员账号已创建");
              await bootApp();
              return;
            }
            S.needsSetup = false;
            needsSetup = false;
            tab = "login";
            errMsg = "";
            noticeMsg = res.message || "注册已提交，请等待管理员审核通过后登录。";
            render();
          } else {
            const res = await post("/api/auth/login", { username, password });
            if (res.authenticated && res.user) {
              S.user = res.user;
              S.needsSetup = false;
              await bootApp();
              return;
            }
            errMsg = "登录失败";
            render();
          }
        } catch (err) {
          errMsg = err.message || "操作失败";
          render();
        }
      };
    };
    render();
    tourNotify("modal:settings:open", { tab: mainTab });
  }

  async function logout() {
    try { await post("/api/auth/logout", {}); } catch { /* 忽略网络错误，直接清理本地状态 */ }
    handleUnauthorized("已退出登录");
  }

  function changePasswordModal(forced = false) {
    openModal(`<div class="modal-head">修改密码</div><div class="modal-body">
      ${forced ? `<div class="note-line" style="margin:0">管理员已重置你的密码，请立即设置新密码。</div>` : ""}
      <label>原密码<input class="search" id="cpOld" type="password" autocomplete="current-password" placeholder="输入当前密码"></label>
      <label>新密码<input class="search" id="cpNew" type="password" autocomplete="new-password" placeholder="至少 8 位"></label>
      <label>确认新密码<input class="search" id="cpNew2" type="password" autocomplete="new-password" placeholder="再次输入新密码"></label>
    </div><div class="modal-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="cpGo">保存密码</button></div>`);
    $("#cpGo").onclick = async (e) => {
      const old_password = $("#cpOld").value;
      const new_password = $("#cpNew").value;
      const new_password2 = $("#cpNew2").value;
      if (!old_password || !new_password) return toast("请填写完整密码");
      if (new_password.length < 8) return toast("新密码至少需要 8 位");
      if (new_password !== new_password2) return toast("两次输入的新密码不一致");
      e.target.disabled = true;
      e.target.textContent = "保存中…";
      try {
        const res = await post("/api/auth/password", { old_password, new_password });
        if (res.user) S.user = res.user;
        closeModal();
        toast("密码已修改");
      } catch (err) {
        toast(err.message || "修改失败");
        e.target.disabled = false;
        e.target.textContent = "保存密码";
      }
    };
  }

  function resetPasswordModal(u, onDone) {
    openModal(`<div class="modal-head">重置密码</div><div class="modal-body">
      <div class="readonly-field"><span>${esc(u.display_name)}</span><span class="mono subtle">@${esc(u.username)}</span></div>
      <label>新临时密码<input class="search" id="rpNew" type="password" autocomplete="new-password" placeholder="至少 8 位"></label>
      <div class="hint">重置后该成员现有会话将立即失效，下次登录将提示修改密码。</div>
    </div><div class="modal-foot"><button class="btn" data-close>取消</button><button class="btn primary" id="rpGo">确认重置</button></div>`);
    $("#rpGo").onclick = async (e) => {
      const new_password = $("#rpNew").value;
      if (new_password.length < 8) return toast("新密码至少需要 8 位");
      e.target.disabled = true;
      e.target.textContent = "重置中…";
      try {
        await post(`/api/users/${u.id}/reset-password`, { new_password });
        closeModal();
        toast(`已重置 ${u.display_name} 的密码`);
        if (onDone) onDone();
      } catch (err) {
        toast(err.message || "重置失败");
        e.target.disabled = false;
        e.target.textContent = "确认重置";
      }
    };
  }

  async function pUsers(view, _p, q) {
    if (!isAdmin()) {
      view.innerHTML = `<div class="page"><div class="empty">仅管理员可访问成员管理 · <a href="#/overview" style="color:var(--accent)">返回概览</a></div></div>`;
      return;
    }
    const d = await api("/api/users");
    const users = d.users || [];
    syncUsersBadge(d.pending_count ?? users.filter((u) => u.status === "pending").length);
    const pending = users.filter((u) => u.status === "pending");
    const allMembers = users.filter((u) => u.status !== "pending");
    const st = q.get("status") || "";
    const members = allMembers.filter((u) => !st || u.status === st);
    const activeCnt = allMembers.filter((u) => u.status === "active").length;
    const disabledCnt = allMembers.filter((u) => u.status === "disabled").length;
    const roleOpts = (cur) => ["viewer", "reviewer", "admin"].map((r) => `<option value="${r}" ${r === cur ? "selected" : ""}>${ROLE_LABEL[r]} (${r})</option>`).join("");

    view.innerHTML = `<div class="page">
      <div class="page-head"><div><h1>成员</h1><div class="meta"><span>审核自助注册申请，管理角色、状态与密码重置</span></div></div></div>

      <div class="users-sec">
        <div class="panel-head"><h2>待审核申请 ${pending.length ? `<span class="badge warn">${pending.length}</span>` : ""}</h2></div>
        <div class="table-wrap"><table class="t"><thead><tr><th>姓名</th><th>登录名</th><th>申请时间</th><th>分配角色</th><th class="r">操作</th></tr></thead><tbody>
        ${pending.map((u) => `<tr style="cursor:default">
          <td><b>${esc(u.display_name)}</b></td>
          <td class="mono muted">${esc(u.username)}</td>
          <td class="muted num">${time(u.created_at)}</td>
          <td><select class="select user-role-sel" data-approve-role="${u.id}">${roleOpts("viewer")}</select></td>
          <td class="r"><div class="user-acts">
            <button class="btn primary sm" data-approve="${u.id}">通过</button>
            <button class="btn sm" data-reject="${u.id}">拒绝</button>
          </div></td></tr>`).join("") || `<tr><td colspan="5" class="empty" style="padding:20px">暂无待审核申请</td></tr>`}
        </tbody></table></div>
      </div>

      <div class="users-sec">
        <div class="panel-head"><h2>全部成员</h2>
          <div class="seg">${[["", "全部", allMembers.length], ["active", "已启用", activeCnt], ["disabled", "已禁用", disabledCnt]].map(([k, t, n]) =>
            `<button data-ust="${k}" class="${k === st ? "on" : ""}">${t}<span class="n">${n}</span></button>`).join("")}</div>
        </div>
        <div class="table-wrap"><table class="t"><thead><tr><th>姓名</th><th>登录名</th><th>角色</th><th>状态</th><th>创建时间</th><th class="r">操作</th></tr></thead><tbody>
        ${members.map((u) => `<tr style="cursor:default">
          <td><b>${esc(u.display_name)}</b>${u.id === S.user?.id ? ` <span class="badge">我</span>` : ""}</td>
          <td class="mono muted">${esc(u.username)}</td>
          <td><select class="select user-role-sel" data-user-role="${u.id}" data-prev="${esc(u.role)}">${roleOpts(u.role)}</select></td>
          <td>${u.status === "active" ? `<span class="badge pass">已启用</span>` : `<span class="badge fail">已禁用</span>`}${u.must_change_password ? ` <span class="badge warn">待改密</span>` : ""}</td>
          <td class="muted num">${time(u.created_at)}</td>
          <td class="r"><div class="user-acts">
            <button class="btn sm" data-toggle-status="${u.id}" data-next="${u.status === "active" ? "disabled" : "active"}">${u.status === "active" ? "禁用" : "启用"}</button>
            <button class="btn sm" data-reset-pwd="${u.id}">重置密码</button>
          </div></td></tr>`).join("") || `<tr><td colspan="6" class="empty">暂无成员</td></tr>`}
        </tbody></table><div class="t-foot">共 ${members.length} 位成员 · 角色与禁用状态即时生效</div></div>
      </div>
    </div>`;

    const byId = Object.fromEntries(users.map((u) => [String(u.id), u]));
    $$("[data-ust]", view).forEach((b) => (b.onclick = () => setQuery({ status: b.dataset.ust || null })));
    $$("[data-approve]", view).forEach((b) => (b.onclick = async () => {
      const uid = b.dataset.approve;
      const role = $(`[data-approve-role="${uid}"]`, view)?.value || "viewer";
      b.disabled = true;
      try {
        await post(`/api/users/${uid}/approve`, { role });
        toast(`已通过 ${byId[uid]?.display_name || ""}（${ROLE_LABEL[role] || role}）`);
        rerender();
      } catch (e) { toast(e.message); b.disabled = false; }
    }));
    $$("[data-reject]", view).forEach((b) => (b.onclick = () => {
      const uid = b.dataset.reject;
      const u = byId[uid];
      confirmModal({
        title: "拒绝注册申请",
        body: `确定拒绝 ${u?.display_name || ""}（@${u?.username || ""}）的注册申请？拒绝后该申请将被移除，需重新注册。`,
        confirmText: "确认拒绝",
        onConfirm: async () => {
          b.disabled = true;
          try {
            await post(`/api/users/${uid}/reject`, {});
            toast(`已拒绝 ${u?.display_name || ""} 的申请`);
            rerender();
          } catch (e) { toast(e.message); b.disabled = false; }
        },
      });
    }));
    $$("[data-user-role]", view).forEach((sel) => (sel.onchange = () => {
      const uid = sel.dataset.userRole;
      const prev = sel.dataset.prev;
      const role = sel.value;
      const u = byId[uid];
      const doChange = async () => {
        sel.disabled = true;
        try {
          const res = await post(`/api/users/${uid}/role`, { role });
          if (res.user && res.user.id === S.user?.id) {
            S.user = res.user;
            syncAuthUI();
          }
          toast(`已将 ${u?.display_name || ""} 角色调整为 ${ROLE_LABEL[role] || role}`);
          rerender();
        } catch (e) {
          toast(e.message);
          sel.value = prev;
          sel.disabled = false;
        }
      };
      if (prev === "admin" || role === "admin") {
        confirmModal({
          title: "确认调整管理员角色",
          body: prev === "admin"
            ? `确定将管理员 ${u?.display_name || ""}（@${u?.username || ""}）的角色降级为「${ROLE_LABEL[role] || role}」？变更后立即生效。`
            : `确定将 ${u?.display_name || ""}（@${u?.username || ""}）提升为「管理员」？管理员拥有运行评测、修改设置与管理成员的权限。`,
          confirmText: "确认调整",
          onConfirm: doChange,
          onCancel: () => { sel.value = prev; },
        });
      } else {
        doChange();
      }
    }));
    $$("[data-toggle-status]", view).forEach((b) => (b.onclick = () => {
      const uid = b.dataset.toggleStatus;
      const next = b.dataset.next;
      const u = byId[uid];
      const doToggle = async () => {
        b.disabled = true;
        try {
          await post(`/api/users/${uid}/status`, { status: next });
          toast(`已${next === "active" ? "启用" : "禁用"} ${u?.display_name || ""}`);
          rerender();
        } catch (e) { toast(e.message); b.disabled = false; }
      };
      if (next === "disabled") {
        confirmModal({
          title: "禁用成员账号",
          body: `确定禁用 ${u?.display_name || ""}（@${u?.username || ""}）？禁用后该成员现有会话将立即失效且无法登录。`,
          confirmText: "确认禁用",
          onConfirm: doToggle,
        });
      } else {
        doToggle();
      }
    }));
    $$("[data-reset-pwd]", view).forEach((b) => (b.onclick = () => {
      const u = byId[b.dataset.resetPwd];
      if (u) resetPasswordModal(u, rerender);
    }));
  }

  async function bootApp() {
    cache.clear();
    $("#authGate").hidden = true;
    $("#authGate").innerHTML = "";
    $("#shell").hidden = false;
    syncAuthUI();
    try {
      [S.catalog] = await Promise.all([api("/api/catalog"), reloadRuns()]);
    } catch (e) {
      if (!S.user) return;
      $("#view").innerHTML = `<div class="page"><div class="empty">无法连接本地服务（${esc(e.message)}）<br>请运行 .venv/bin/python web_demo/server.py</div></div>`;
      return;
    }
    S.suiteMeta = Object.fromEntries(S.catalog.suites.map((s) => [s.id, s]));
    S.defects = S.catalog.defects || [];
    const initTarget = parseHash().q.get("target") || safeGet("al.target") || validTargets()[0];
    setTarget(initTarget, { rerenderPage: false });
    api("/api/defects").then((d) => { if (Array.isArray(d.defects)) S.defects = d.defects; }).catch(() => {});
    syncModeUI(S.catalog.mode || "offline");
    syncAuthUI();
    api("/api/queues").then((d) => syncAnnotateBadge(d.queues)).catch(() => {});
    if (isAdmin()) {
      api("/api/users").then((d) => syncUsersBadge(d.pending_count)).catch(() => {});
    }
    if (!location.hash) history.replaceState(null, "", "#/overview");
    onRoute.lastKey = null;
    await onRoute();
    pollJobs();
    if (S.user?.must_change_password) {
      toast("密码已被重置，请及时修改密码");
      changePasswordModal(true);
    } else if (parseHash().q.get("tour") === "1") {
      tourMenu();
    }
  }

  // ---------------------------------------------------------------- 全局事件
  document.addEventListener("click", (e) => {
    const cancelBtn = e.target.closest("[data-cancel-job]");
    if (cancelBtn) {
      e.preventDefault();
      if (isAdmin()) cancelJob(cancelBtn.dataset.cancelJob, cancelBtn);
      return;
    }
    const dockToggle = e.target.closest("[data-dock-toggle]");
    if (dockToggle) {
      e.preventDefault();
      S.jobDockCollapsed = !S.jobDockCollapsed;
      renderJobDock();
      return;
    }
    const act = e.target.closest("[data-act]");
    if (act) {
      e.preventDefault();
      const a = act.dataset.act;
      if (a === "newrun") { if (isAdmin()) newRunModal(); }
      else if (a === "agents") { if (isAdmin()) settingsModal("agents"); }
      else if (a === "tour") tourMenu();
      else if (a === "tourFull") tourStart("full");
      else if (a === "dismissTourBanner") { safeSet("al.tourBannerDismissed", "1"); rerender(); }
      else if (a === "rename") { if (isAdmin()) renameModal(act.dataset.run); }
      else if (a === "report") reportModal(act.dataset.run);
      else if (a === "newqueue") { if (canReview()) sampleModal(); }
      return;
    }
    if (e.target.closest(".nav nav a, .nav-foot a[data-nav]")) setMobileNav(false);
    if (e.target.closest("a,button,input,select,label,textarea")) return;
    const tr = e.target.closest("[data-peek]");
    if (tr) return setQuery({ peek: tr.dataset.peek });
    const link = e.target.closest("[data-href]");
    if (link) location.hash = link.dataset.href;
  });
  $("#scrim").onclick = () => setQuery({ peek: null });
  $("#mobileNavBtn")?.addEventListener("click", () => setMobileNav(!$("#shell").classList.contains("nav-open")));
  $("#navScrim")?.addEventListener("click", () => setMobileNav(false));
  $("#mobileMode")?.addEventListener("click", () => { if (isAdmin()) settingsModal(); });
  $("#targetSel")?.addEventListener("change", (e) => setTarget(e.target.value, { fromUser: true }));
  $("#mobileTargetSel")?.addEventListener("change", (e) => setTarget(e.target.value, { fromUser: true }));
  $("#targetMiniBtn")?.addEventListener("click", () => {
    applyNavCollapsed(false);
    setTimeout(() => $("#targetSel")?.focus(), 40);
  });
  $("#cmdkBtn").onclick = cmdk;
  $("#tourBtn").onclick = () => tourMenu();
  $("#settingsBtn").onclick = () => { if (isAdmin()) settingsModal(); };
  $("#modeBtn").onclick = () => { if (isAdmin()) settingsModal(); };
  $("#pwdBtn").onclick = () => changePasswordModal(false);
  $("#logoutBtn").onclick = () => logout();
  $("#navToggle").onclick = () => applyNavCollapsed(!$("#shell").classList.contains("collapsed"));
  applyNavCollapsed(safeGet("al.navCollapsed") === "1");
  document.addEventListener("keydown", (e) => {
    if (!S.user) return;
    // 真实按键事件的目标永远是元素（获得焦点的元素或 body）；只挡得住脚本直接派发到 document 上的合成事件
    if (!(e.target instanceof Element)) return;
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); return cmdk(); }
    const modal = $("#modal");
    if (modal.classList.contains("on")) {
      if (e.key === "Escape") { e.preventDefault(); closeModal(); return; }
      if (e.key === "Tab") {
        const focusables = $$(FOCUSABLE_SEL, modal).filter(canFocus);
        if (!focusables.length) { e.preventDefault(); return; }
        const first = focusables[0], last = focusables[focusables.length - 1];
        if (e.shiftKey) {
          if (document.activeElement === first || !modal.contains(document.activeElement)) { e.preventDefault(); last.focus(); }
        } else if (document.activeElement === last || !modal.contains(document.activeElement)) {
          e.preventDefault();
          first.focus();
        }
      }
      return;
    }
    if (e.key === "Escape" && $("#shell").classList.contains("nav-open")) {
      e.preventDefault();
      setMobileNav(false);
      return;
    }
    if ((e.key === "Enter" || e.key === " ") && !e.target.matches("input,textarea,select,button,a")) {
      if (e.target.matches("[data-href]")) { e.preventDefault(); location.hash = e.target.dataset.href; return; }
      if (e.target.matches("[data-peek]")) { e.preventDefault(); setQuery({ peek: e.target.dataset.peek }); return; }
      if (e.target.matches("[data-span], [data-tab]")) { e.preventDefault(); e.target.click(); return; }
    }
    if (e.target.matches("input,textarea,select")) return;
    if (S.focus) {   // 专注标注模式
      const k = e.key.toLowerCase();
      if (!S.focus.readonly && (k === "p" || k === "f")) S.focus.set("verdict", k === "p" ? "pass" : "fail");
      else if (!S.focus.readonly && /^[0-7]$/.test(k)) S.focus.set("layer", k === "0" ? "none" : `L${+k - 1}`);
      else if (!S.focus.readonly && k === "enter") S.focus.save();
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
      const me = await api("/api/auth/me");
      S.needsSetup = !!me.needs_setup;
      if (!me.authenticated) {
        showAuthGate({ needsSetup: S.needsSetup });
        return;
      }
      S.user = me.user;
      S.pendingCount = me.pending_count || 0;
      await bootApp();
    } catch (e) {
      $("#authGate").hidden = true;
      $("#shell").hidden = false;
      $("#view").innerHTML = `<div class="page"><div class="empty">无法连接本地服务（${esc(e.message)}）<br>请运行 .venv/bin/python web_demo/server.py</div></div>`;
    }
  })();
})();
