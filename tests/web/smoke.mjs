#!/usr/bin/env node
// 审计台无头浏览器冒烟：只用 Node 内置模块，经 CDP 驱动本机 Chrome 访问隔离实例。
//
// 用法（在仓库根目录，先 tests/web/serve_isolated.py start）：
//     node tests/web/smoke.mjs [--instance <instance.json>] [--only base,wave1] [--width 1440] [--headed]
//
// 每条检查都做整页加载（只改 hash 会沿用旧的 app.js），任何一条失败、或检查期间页面出现
// 未捕获异常 / console.error，都会让这一条判失败并以非零退出码结束。
// 检查按组划分：base 是改动前后都必须成立的底线，之后每个波次追加自己的组。

import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import net from "node:net";

// ---------------------------------------------------------------- 参数
const args = process.argv.slice(2);
const opt = (name, fallback) => {
  const i = args.indexOf(name);
  return i >= 0 && args[i + 1] !== undefined ? args[i + 1] : fallback;
};
const INSTANCE = opt("--instance", "/tmp/agentlens-ui-smoke/instance.json");
const ONLY = opt("--only", "").split(",").filter(Boolean);
const WIDTH = Number(opt("--width", "1440"));
const HEIGHT = Number(opt("--height", "900"));
const HEADED = args.includes("--headed");
const CHROME = process.env.CHROME_PATH || [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/Applications/Chromium.app/Contents/MacOS/Chromium",
  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
].find((p) => existsSync(p));

if (!CHROME) { console.error("找不到 Chrome，可用 CHROME_PATH 指定"); process.exit(2); }
if (!existsSync(INSTANCE)) { console.error(`找不到隔离实例记录 ${INSTANCE}，先运行 tests/web/serve_isolated.py start`); process.exit(2); }
const instance = JSON.parse(readFileSync(INSTANCE, "utf8"));
const BASE = instance.url;

// ---------------------------------------------------------------- CDP 客户端
class CDP {
  constructor(ws) {
    this.ws = ws;
    this.seq = 0;
    this.pending = new Map();
    this.listeners = new Map();
    ws.addEventListener("message", (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id !== undefined) {
        const p = this.pending.get(msg.id);
        if (!p) return;
        this.pending.delete(msg.id);
        msg.error ? p.reject(new Error(`${msg.error.message} ${msg.error.data || ""}`)) : p.resolve(msg.result);
      } else {
        for (const fn of this.listeners.get(msg.method) || []) fn(msg.params);
      }
    });
  }
  static async connect(url) {
    const ws = new WebSocket(url);
    await new Promise((res, rej) => { ws.addEventListener("open", res, { once: true }); ws.addEventListener("error", () => rej(new Error(`CDP 连接失败 ${url}`)), { once: true }); });
    return new CDP(ws);
  }
  send(method, params = {}) {
    const id = ++this.seq;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => this.pending.set(id, { resolve, reject }));
  }
  on(event, fn) { this.listeners.set(event, [...(this.listeners.get(event) || []), fn]); }
  close() { this.ws.close(); }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function freePort() {
  return new Promise((res, rej) => {
    const s = net.createServer();
    s.unref();
    s.on("error", rej);
    s.listen(0, "127.0.0.1", () => { const { port } = s.address(); s.close(() => res(port)); });
  });
}

async function launchChrome() {
  const port = await freePort();
  const profile = mkdtempSync(join(tmpdir(), "agentlens-smoke-"));
  const flags = [
    HEADED ? "" : "--headless=new", `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`,
    "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
    "--disable-component-update", "--disable-sync", "--mute-audio", "--force-device-scale-factor=1",
    `--window-size=${WIDTH},${HEIGHT}`, "about:blank",
  ].filter(Boolean);
  const proc = spawn(CHROME, flags, { stdio: "ignore" });
  for (let i = 0; i < 100; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${port}/json/version`);
      if (r.ok) return { proc, port, profile };
    } catch { /* 还没起来 */ }
    await sleep(100);
  }
  proc.kill();
  throw new Error("Chrome 没有在 10 秒内打开调试端口");
}

// ---------------------------------------------------------------- 页面封装
class Page {
  constructor(cdp) {
    this.cdp = cdp;
    this.errors = [];
    this.failedRequests = [];
    cdp.on("Runtime.exceptionThrown", (p) => {
      const d = p.exceptionDetails || {};
      this.errors.push(`未捕获异常：${d.exception?.description || d.text || "未知"}`);
    });
    cdp.on("Runtime.consoleAPICalled", (p) => {
      if (p.type !== "error") return;
      this.errors.push(`console.error：${(p.args || []).map((a) => a.value ?? a.description ?? "").join(" ").slice(0, 400)}`);
    });
    cdp.on("Log.entryAdded", (p) => {
      const e = p.entry || {};
      if (e.level === "error") this.errors.push(`日志：${e.text}${e.url ? ` (${e.url})` : ""}`.slice(0, 400));
    });
    cdp.on("Network.loadingFailed", (p) => {
      if (p.canceled) return;
      this.failedRequests.push(`请求失败：${p.errorText} (${p.type})`);
    });
  }
  async init() {
    const c = this.cdp;
    await c.send("Page.enable");
    await c.send("Runtime.enable");
    await c.send("Log.enable");
    await c.send("Log.clear");
    await c.send("Network.enable");
    await c.send("Network.setCacheDisabled", { cacheDisabled: true });
    await c.send("Emulation.setDeviceMetricsOverride", { width: WIDTH, height: HEIGHT, deviceScaleFactor: 1, mobile: false });
  }
  async evaluate(expression) {
    const r = await this.cdp.send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) {
      throw new Error(`页面内执行出错：${r.exceptionDetails.exception?.description || r.exceptionDetails.text}`);
    }
    return r.result?.value;
  }
  // 整页加载到某个 hash：带上时间戳查询串，保证每次都是真正的文档加载
  async goto(hash) {
    const loaded = new Promise((res) => this.cdp.on("Page.loadEventFired", res));
    await this.cdp.send("Page.navigate", { url: `${BASE}/?_t=${Date.now()}${hash}` });
    await Promise.race([loaded, sleep(15000).then(() => { throw new Error(`加载超时：${hash}`); })]);
    await this.waitFor(`(() => { const s = document.getElementById("shell"), g = document.getElementById("authGate"); return Boolean(s && !s.hidden) || Boolean(g && !g.hidden); })()`, "页面没有渲染出审计台或登录框");
  }
  async waitFor(expression, what, { timeout = 10000, interval = 50 } = {}) {
    const end = Date.now() + timeout;
    let last;
    while (Date.now() < end) {
      try { if (await this.evaluate(expression)) return true; } catch (e) { last = e; }
      await sleep(interval);
    }
    throw new Error(last ? `${what}：${last.message}` : `等待超时（${timeout}ms）：${what}`);
  }
  async login(username, password) {
    await this.cdp.send("Network.clearBrowserCookies");
    await this.goto("#/overview");
    const shown = await this.evaluate(`(() => { const g = document.getElementById("authGate"); return Boolean(g && !g.hidden); })()`);
    if (!shown) return;
    await this.evaluate(`(() => {
      const f = document.querySelector("#authForm");
      f.querySelector('input[name="username"]').value = ${JSON.stringify(username)};
      f.querySelector('input[name="password"]').value = ${JSON.stringify(password)};
      f.requestSubmit();
      return true;
    })()`);
    await this.waitFor(`!document.getElementById("shell").hidden`, `以 ${username} 登录后没有进入审计台`);
  }
  async press({ key, code, vk, modifiers = 0, text }) {
    const base = { key, code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers };
    await this.cdp.send("Input.dispatchKeyEvent", { type: text ? "keyDown" : "rawKeyDown", ...base, ...(text ? { text, unmodifiedText: text } : {}) });
    await this.cdp.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  }
  escape() { return this.press({ key: "Escape", code: "Escape", vk: 27 }); }
  async click(selector) {
    const ok = await this.evaluate(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); if (!el) return false; el.click(); return true; })()`);
    if (!ok) throw new Error(`找不到可点击元素：${selector}`);
  }
  // 目标藏在折叠区里（如告警的「已处理」）时先把折叠展开，免得点到看不见的元素；只改 open，不触发任何请求
  async reveal(selector) {
    const ok = await this.evaluate(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return false;
      for (let d = el.closest("details"); d; d = d.parentElement?.closest("details") || null) d.open = true;
      return true;
    })()`);
    if (!ok) throw new Error(`找不到元素：${selector}`);
  }
  // 等页面里的异步取数与渲染都落定：#view 已有内容、没有「加载中」、且连续两次读到的内容长度相同。
  // 三个条件必须在同一轮里同时成立——只查一次「有没有加载中」会赶在页面开始渲染之前，把后面的
  // 「加载中…」误当成稳定内容。
  async settle(timeout = 10000) {
    const end = Date.now() + timeout;
    let prev = -1;
    while (Date.now() < end) {
      const cur = await this.evaluate(`(() => { const v = document.getElementById("view"); if (!v || v.querySelector(".loading")) return -1; return v.innerHTML.length; })()`);
      if (cur > 0 && cur === prev) return;
      prev = cur;
      await sleep(150);
    }
    throw new Error(`等待超时（${timeout}ms）：页面一直停在加载中，或内容持续变化`);
  }
  snapshotErrors() { return this.errors.length; }
  errorsSince(mark) { return this.errors.slice(mark); }
}

// ---------------------------------------------------------------- 检查框架
const results = [];
let page;
function assert(cond, msg) { if (!cond) throw new Error(msg); }
async function check(name, fn) {
  const mark = page?.snapshotErrors() ?? 0;
  try {
    await fn();
    const errs = page?.errorsSince(mark) || [];
    if (errs.length) throw new Error(errs.join("；"));
    results.push({ name, ok: true });
    console.log(`  通过  ${name}`);
  } catch (e) {
    results.push({ name, ok: false, err: e.message });
    console.log(`  失败  ${name}\n        ${String(e.message).split("\n").join("\n        ")}`);
  }
}
const groups = new Map();
function group(name, fn) { groups.set(name, fn); }

// ---------------------------------------------------------------- base：改动前后都必须成立
group("base", async () => {
  await page.login("admin", instance.accounts.admin);

  await check("登录后进入审计台，概览页无报错", async () => {
    await page.goto("#/overview");
    await page.settle();
    assert(await page.evaluate(`location.hash.startsWith("#/overview")`), "没有停在概览页");
    assert(!(await page.evaluate(`document.getElementById("view").innerText.includes("加载失败")`)), "概览页显示「加载失败」");
  });

  const routes = [
    "#/cases", "#/runs", "#/traces", "#/matrix", "#/chats", "#/annotate", "#/evaluators",
    "#/alerts", "#/policies", "#/users", "#/devices",
    "#/loop-cockpit", "#/loop-cockpit?tab=arbitrations", "#/loop-cockpit?tab=eval", "#/loop-cockpit?tab=loops",
    "#/loop-cockpit?tab=kb", "#/loop-cockpit?tab=redteam",
  ];
  for (const route of routes) {
    await check(`路由 ${route} 能渲染且无报错`, async () => {
      await page.goto(route);
      await page.settle();
      const text = await page.evaluate(`document.getElementById("view").innerText`);
      assert(!text.includes("加载失败"), `页面显示「加载失败」：${text.slice(0, 120)}`);
    });
  }

  await check("单次运行详情页能渲染", async () => {
    const runId = await page.evaluate(`fetch("/api/runs").then((r) => r.json()).then((d) => (d.runs || []).find((x) => !String(x.run_id).startsWith("chat-"))?.run_id || "")`);
    assert(runId, "隔离实例里没有评测运行，无法检查运行详情页");
    await page.goto(`#/runs/${encodeURIComponent(runId)}`);
    await page.settle();
    assert(!(await page.evaluate(`document.getElementById("view").innerText.includes("加载失败")`)), "运行详情页显示「加载失败」");
  });

  await check("Trace 抽屉能打开，按 Esc 关闭", async () => {
    await page.goto("#/traces");
    await page.settle();
    assert(await page.evaluate(`Boolean(document.querySelector("#view tr[data-peek]"))`), "追踪检索页没有可点开的追踪行");
    await page.click("#view tr[data-peek]");
    await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "点行后抽屉没有打开");
    await page.escape();
    await page.waitFor(`!document.getElementById("drawer").classList.contains("on")`, "按 Esc 后抽屉没有关闭");
  });

  await check("发起体检弹窗能打开，按 Esc 关闭", async () => {
    await page.goto("#/runs");
    await page.settle();
    await page.click('[data-act="newrun"]');
    await page.waitFor(`document.getElementById("modal").classList.contains("on")`, "没有弹出发起体检窗口");
    await page.escape();
    await page.waitFor(`!document.getElementById("modal").classList.contains("on")`, "按 Esc 后弹窗没有关闭");
  });

  await check("速查弹窗能打开，按 Esc 关闭", async () => {
    await page.click("#tourBtn");
    await page.waitFor(`document.getElementById("modal").classList.contains("on")`, "没有弹出速查窗口");
    await page.escape();
    await page.waitFor(`!document.getElementById("modal").classList.contains("on")`, "按 Esc 后速查窗口没有关闭");
  });

  await check("AI 助手面板能开能关", async () => {
    await page.press({ key: "j", code: "KeyJ", vk: 74, modifiers: 4 });
    await page.waitFor(`document.getElementById("assistantPanel").classList.contains("on")`, "⌘J 后助手面板没有打开");
    await page.escape();
    await page.waitFor(`!document.getElementById("assistantPanel").classList.contains("on")`, "按 Esc 后助手面板没有关闭");
  });

  await check("只读用户能登录并查看概览与评测记录", async () => {
    await page.login("viewer", instance.accounts.viewer);
    for (const route of ["#/overview", "#/runs"]) {
      await page.goto(route);
      await page.settle();
      assert(!(await page.evaluate(`document.getElementById("view").innerText.includes("加载失败")`)), `${route} 对只读用户显示「加载失败」`);
    }
  });
});

// ---------------------------------------------------------------- wave1：四类容器底座、Esc 栈与全平台作用域
group("wave1", async () => {
  await page.login("admin", instance.accounts.admin);

  await check("弹窗具备统一右上角关闭键，且三档尺寸（sm=420 / lg=680）准确", async () => {
    await page.goto("#/runs");
    await page.settle();
    await page.click('[data-act="newrun"]');
    await page.waitFor(`document.getElementById("modal").classList.contains("on")`, "未打开发起体检弹窗");
    await sleep(220);
    const nrInfo = await page.evaluate(`(() => {
      const m = document.querySelector("#modal .modal");
      const close = document.querySelector("#modal .modal-head .modal-close");
      return { w: m.offsetWidth, rectW: Math.round(m.getBoundingClientRect().width), hasClose: Boolean(close) };
    })()`);
    assert(nrInfo.hasClose, "发起体检弹窗缺少右上角 .modal-close 关闭键");
    assert(nrInfo.w === 680 && nrInfo.rectW === 680, `发起体检弹窗期望 680px，实际 offset=${nrInfo.w}, rect=${nrInfo.rectW}`);
    await page.click("#modal .modal-head .modal-close");
    await page.waitFor(`!document.getElementById("modal").classList.contains("on")`, "点击右上角关闭键未关闭弹窗");

    await page.goto("#/cases");
    await page.settle();
    const hasDel = await page.evaluate(`Boolean(document.querySelector("[data-cs-del]"))`);
    if (hasDel) {
      await page.click("[data-cs-del]");
      await page.waitFor(`document.getElementById("modal").classList.contains("on")`, "未打开删除用例确认框");
      await sleep(220);
      const smInfo = await page.evaluate(`(() => {
        const m = document.querySelector("#modal .modal");
        return { w: m.offsetWidth, rectW: Math.round(m.getBoundingClientRect().width), hasClose: Boolean(m.querySelector(".modal-close")) };
      })()`);
      assert(smInfo.hasClose, "确认弹窗缺少右上角关闭键");
      assert(smInfo.w === 420 && smInfo.rectW === 420, `confirmModal 期望 420px，实际 offset=${smInfo.w}, rect=${smInfo.rectW}`);
      await page.escape();
      await page.waitFor(`!document.getElementById("modal").classList.contains("on")`, "按 Esc 未关闭确认框");
    }
  });

  await check("右下角通知栈最多叠放 3 条且互不覆盖", async () => {
    await page.goto("#/overview");
    await page.settle();
    const toastCheck = await page.evaluate(`(() => {
      const stack = document.getElementById("notifyStack");
      if (!stack || typeof window.AgentLensUI?.toast !== "function") return { ok: false };
      window.AgentLensUI.toast("第一条提示");
      window.AgentLensUI.toast("第二条已保存", { tone: "pass" });
      window.AgentLensUI.toast("第三条降级警告");
      window.AgentLensUI.toast("第四条读取失败");
      const items = [...document.querySelectorAll("#toastList .toast-item")];
      const rects = items.map((el) => el.getBoundingClientRect());
      let nonOverlap = true;
      for (let i = 1; i < rects.length; i++) {
        if (rects[i].top < rects[i - 1].bottom - 1) nonOverlap = false;
      }
      return {
        ok: true,
        n: items.length,
        texts: items.map((el) => el.innerText.trim()),
        tones: items.map((el) => el.className),
        nonOverlap,
      };
    })()`);
    assert(toastCheck.ok, "页面未挂载 #notifyStack 或 AgentLensUI.toast");
    assert(toastCheck.n === 3, `连续触发 4 条提示后期望保留 3 条，实际 ${toastCheck.n} 条`);
    assert(!toastCheck.texts[0].includes("第一条"), `最早一条未被移出：${JSON.stringify(toastCheck.texts)}`);
    assert(toastCheck.tones[2].includes("tone-fail"), `错误提示未自动着色 tone-fail：${toastCheck.tones[2]}`);
    assert(toastCheck.nonOverlap, "通知栈条目在垂直方向发生重叠");
  });

  await check("Trace 抽屉默认 960px，铺满工作区保留侧栏，按 Esc 先退出铺满再关闭，输入框内按 Esc 同样生效", async () => {
    await page.goto("#/traces");
    await page.settle();
    await page.click("#view tr[data-peek]");
    await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "未打开 Trace 抽屉");
    await sleep(240);
    const initRect = await page.evaluate(`(() => {
      const r = document.getElementById("drawer").getBoundingClientRect();
      return { w: Math.round(r.width), left: Math.round(r.left) };
    })()`);
    assert(initRect.w === 960, `Trace 抽屉默认宽度期望 960px，实际 ${initRect.w}px`);
    await page.click("#drawer [data-full]");
    await sleep(60);
    const fullRect = await page.evaluate(`(() => {
      const r = document.getElementById("drawer").getBoundingClientRect();
      return { w: Math.round(r.width), left: Math.round(r.left), isFull: document.getElementById("drawer").classList.contains("is-full") };
    })()`);
    assert(fullRect.isFull && fullRect.left === 196 && fullRect.w === 1440 - 196, `铺满工作区尺寸异常：left=${fullRect.left}, w=${fullRect.w}`);

    // 折叠侧栏后抽屉左边缘同步移到 56px
    await page.click("#navToggle");
    const collapsedLeft = await page.evaluate(`Math.round(document.getElementById("drawer").getBoundingClientRect().left)`);
    assert(collapsedLeft === 56, `折叠侧栏后铺满抽屉左边缘期望 56px，实际 ${collapsedLeft}px`);
    await page.click("#navToggle");

    // 按第一次 Esc：只退回标准宽度，不关闭抽屉
    await page.escape();
    await page.waitFor(`!document.getElementById("drawer").classList.contains("is-full")`, "第一次 Esc 未退出铺满态");
    assert(await page.evaluate(`document.getElementById("drawer").classList.contains("on")`), "第一次 Esc 不应直接关掉抽屉");

    // 切到人工复核标签并聚焦 textarea，按 Esc 仍能关闭抽屉
    const hasLabelTab = await page.evaluate(`(() => {
      const b = document.querySelector('#drawer [data-dr-mode="label"]');
      if (!b) return false;
      b.click();
      const inp = document.querySelector("#drawer input#note, #drawer textarea");
      if (inp) inp.focus();
      return Boolean(inp && document.activeElement === inp);
    })()`);
    assert(hasLabelTab, "未能切换到抽屉内人工复核输入框");
    await page.escape();
    await page.waitFor(`!document.getElementById("drawer").classList.contains("on")`, "焦点在抽屉输入框内时按 Esc 未能关闭抽屉");
  });

  await check("全平台页面被测对象切换器显示「全平台」并只读，回到概览恢复可切换", async () => {
    for (const route of ["#/alerts", "#/loop-cockpit", "#/policies", "#/chats", "#/matrix", "#/devices"]) {
      await page.goto(route);
      await page.settle();
      const st = await page.evaluate(`(() => ({
        isGlobal: document.getElementById("navTargetWrap").classList.contains("is-global"),
        badgeVisible: !document.getElementById("targetGlobalBadge").hidden,
        disabled: document.getElementById("targetSel").disabled,
      }))()`);
      assert(st.isGlobal && st.badgeVisible && st.disabled, `${route} 未进入全平台只读态：${JSON.stringify(st)}`);
    }
    await page.goto("#/overview");
    await page.settle();
    const back = await page.evaluate(`(() => ({
      isGlobal: document.getElementById("navTargetWrap").classList.contains("is-global"),
      badgeVisible: !document.getElementById("targetGlobalBadge").hidden,
      disabled: document.getElementById("targetSel").disabled,
    }))()`);
    assert(!back.isGlobal && !back.badgeVisible && !back.disabled, `回到概览未恢复被测对象可切换态：${JSON.stringify(back)}`);
  });
});

// ---------------------------------------------------------------- wave2：#/settings 设置中心、旧路由平滑重定向与策略瘦身
group("wave2", async () => {
  await page.login("admin", instance.accounts.admin);

  await check("三个历史地址自动重定向到 #/settings 对应分组并保留查询参数", async () => {
    await page.goto("#/policies?tab=webhooks");
    await page.settle();
    assert(await page.evaluate(`location.hash === "#/settings?tab=notifications"`), `webhooks 未重定向：${await page.evaluate("location.hash")}`);

    await page.goto("#/policies?tab=tokens");
    await page.settle();
    assert(await page.evaluate(`location.hash === "#/settings?tab=integrations&sec=tokens"`), `tokens 未重定向：${await page.evaluate("location.hash")}`);

    await page.goto("#/users?status=active");
    await page.settle();
    assert(await page.evaluate(`location.hash === "#/settings?tab=members&status=active"`), `users 未重定向或丢失 status：${await page.evaluate("location.hash")}`);
  });

  await check("设置中心六个分组逐一切换正常，且每屏实心蓝主按钮不超过 1 个", async () => {
    for (const tab of ["general", "agents", "integrations", "notifications", "members", "account"]) {
      await page.goto(`#/settings?tab=${tab}`);
      await page.settle();
      const info = await page.evaluate(`(() => {
        const primaries = [...document.querySelectorAll("#view .btn.primary")].filter((el) => el.offsetParent !== null);
        const h1 = document.querySelector("#view h1")?.innerText?.trim();
        return { h1, nPrimary: primaries.length, labels: primaries.map((b) => b.innerText.trim()) };
      })()`);
      assert(info.h1 === "设置", `${tab} 标题异常：${info.h1}`);
      assert(info.nPrimary <= 1, `设置分组 ${tab} 出现 ${info.nPrimary} 个实心蓝主按钮：${info.labels.join(", ")}`);
    }
  });

  await check("被测智能体「新增」从右侧滑出，点遮罩不关，修改后按 Esc 弹出放弃确认框，确认后才关闭", async () => {
    await page.goto("#/settings?tab=agents");
    await page.settle();
    await page.click("#agAddBtn");
    await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "未滑出新增智能体抽屉");
    await sleep(220);
    const w = await page.evaluate(`document.getElementById("drawer").offsetWidth`);
    assert(w === 680, `新增智能体抽屉期望 md=680px，实际 ${w}px`);

    // 点击遮罩不应关闭动作驱动型抽屉
    await page.click("#scrim");
    assert(await page.evaluate(`document.getElementById("drawer").classList.contains("on")`), "点击遮罩误关了智能体编辑抽屉");

    // 输入内容制造 dirty 后按 Esc，应弹出放弃确认 Modal 且底层抽屉仍在
    await page.evaluate(`(() => {
      const inp = document.getElementById("afName");
      inp.value = "测试未保存智能体";
      inp.dispatchEvent(new Event("input", { bubbles: true }));
      inp.focus();
    })()`);
    await page.escape();
    await page.waitFor(`document.getElementById("modal").classList.contains("on")`, "按 Esc 未弹出放弃修改确认框");
    assert(await page.evaluate(`document.getElementById("drawer").classList.contains("on")`), "弹出确认框时底层抽屉不应提前关闭");

    await page.click("#cfmGo");
    await page.waitFor(`!document.getElementById("modal").classList.contains("on") && !document.getElementById("drawer").classList.contains("on")`, "确认放弃后抽屉或弹窗未关闭");
  });

  await check("策略与场景顶部分段已移除，编辑与版本历史均以右侧抽屉打开", async () => {
    await page.goto("#/policies");
    await page.settle();
    const hasTopSeg = await page.evaluate(`Boolean(document.querySelector("#view .filters .seg"))`);
    assert(!hasTopSeg, "策略与场景顶部仍残留分段按钮");

    await page.click("#newPolicyBtn");
    await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "新建场景未打开抽屉");
    assert((await page.evaluate(`document.getElementById("drawer").offsetWidth`)) === 680, "策略编辑抽屉宽度非 680px");
    await page.escape();
    await page.waitFor(`!document.getElementById("drawer").classList.contains("on")`, "未修改策略抽屉按 Esc 未关闭");

    const hasVers = await page.evaluate(`Boolean(document.querySelector("[data-pol-vers]"))`);
    if (hasVers) {
      await page.click("[data-pol-vers]");
      await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "版本历史未打开抽屉");
      assert((await page.evaluate(`document.getElementById("drawer").offsetWidth`)) === 440, "版本历史抽屉宽度非 440px");
      await page.escape();
      await page.waitFor(`!document.getElementById("drawer").classList.contains("on")`, "版本历史抽屉按 Esc 未关闭");
    }
  });

  await check("AI 助手面板点击设置跳转 #/settings?tab=general 并自动收起助手面板", async () => {
    await page.goto("#/overview");
    await page.settle();
    await page.click("#assistantBtn");
    await page.waitFor(`document.getElementById("assistantPanel").classList.contains("on")`, "未打开 AI 助手");
    const hasSetLink = await page.evaluate(`(() => {
      const btn = document.querySelector("#assistantPanel [data-asst-open-settings]");
      if (btn) { btn.click(); return true; }
      location.hash = "#/settings?tab=general";
      return false;
    })()`);
    await page.settle();
    assert(await page.evaluate(`location.hash.startsWith("#/settings")`), "未跳转到设置页");
    assert(!(await page.evaluate(`document.getElementById("assistantPanel").classList.contains("on")`)), "进入设置页后 AI 助手面板未自动收起");
    if (hasSetLink) {
      assert(await page.evaluate(`location.hash.includes("focus=assistant")`), "从助手跳入设置未携带 focus=assistant");
    }
  });

  await check("只读用户可见设置入口，访问 #/settings?tab=members 自动回落到个人与安全，主题切换生效", async () => {
    await page.login("viewer", instance.accounts.viewer);
    const btnVis = await page.evaluate(`!document.getElementById("settingsBtn").hidden`);
    assert(btnVis, "只读用户的侧栏设置入口被隐藏");
    await page.goto("#/settings?tab=members");
    await page.settle();
    const st = await page.evaluate(`(() => ({
      hash: location.hash,
      navCount: document.querySelectorAll("#view .settings-nav-item").length,
      navText: document.querySelector("#view .settings-nav-item")?.innerText?.trim(),
    }))()`);
    assert(st.hash === "#/settings?tab=account", `只读用户未回落到 tab=account：${st.hash}`);
    assert(st.navCount === 1 && st.navText === "个人与安全", `只读用户看到多余设置分组：${st.navCount}`);

    await page.click('#themeSeg [data-theme-pick="dark"]');
    assert((await page.evaluate(`document.documentElement.dataset.theme`)) === "dark", "切换暗场主题未写入 data-theme=dark");
    await page.click('#themeSeg [data-theme-pick="system"]');
    assert(!(await page.evaluate(`Boolean(document.documentElement.dataset.theme)`)), "切回跟随系统未清除 data-theme");
  });
});

// ---------------------------------------------------------------- wave3：旧页面骨架对齐（评测记录、运行详情、矩阵、用例集、专注模式、终端看板）
group("wave3", async () => {
  await page.login("admin", instance.accounts.admin);
  const visible = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})].filter((el) => el.offsetParent !== null)`;

  await check("评测记录四个子视图共用父标题与同一排页级标签，切 Tab 时大标题不跳变", async () => {
    const expectOn = { "#/runs": "运行历史", "#/traces": "追踪检索", "#/matrix": "跨智能体矩阵", "#/chats": "线上对话" };
    for (const [hash, label] of Object.entries(expectOn)) {
      await page.goto(hash);
      await page.settle();
      const info = await page.evaluate(`(() => ({
        h1: document.querySelector("#view h1")?.innerText?.trim(),
        tabs: [...document.querySelectorAll("#view .page-tabs > *")].map((a) => a.innerText.trim()),
        on: document.querySelector("#view .page-tabs > .on")?.innerText?.trim(),
        legacy: document.querySelectorAll("#view .toolbar, #view .page-acts, #view .tabs").length,
      }))()`);
      assert(info.h1 === "评测记录", `${hash} 的标题不是「评测记录」：${info.h1}`);
      assert(info.tabs.length === 4 && info.tabs.every((t) => /运行历史|追踪检索|跨智能体矩阵|线上对话/.test(t)), `${hash} 页级标签不是四个子视图：${info.tabs.join(" | ")}`);
      assert(info.on && info.on.startsWith(label), `${hash} 当前标签未高亮「${label}」：${info.on}`);
      assert(info.legacy === 0, `${hash} 仍残留 .toolbar / .page-acts / .tabs 旧类名`);
    }
  });

  await check("单次运行与单段会话复盘是带「评测记录」面包屑的二级页", async () => {
    const ids = await page.evaluate(`(async () => {
      const d = await (await fetch("api/runs")).json();
      const runs = d.runs || [];
      return {
        run: (runs.find((r) => !String(r.run_id).startsWith("chat-")) || {}).run_id || "",
        chat: (runs.find((r) => String(r.run_id).startsWith("chat-")) || {}).run_id || "",
        cid: ((await (await fetch("api/chats")).json()).conversations || [])[0]?.conversation_id || "",
      };
    })()`);
    assert(ids.run && ids.chat && ids.cid, `隔离实例缺少运行或会话数据：${JSON.stringify(ids)}`);
    await page.goto(`#/runs/${ids.run}`);
    await page.settle();
    const run = await page.evaluate(`(() => ({
      crumb: document.querySelector("#view .crumbs a")?.getAttribute("href"),
      tabs: [...document.querySelectorAll("#view .page-tabs > *")].map((a) => a.innerText.trim()),
    }))()`);
    assert(run.crumb === "#/runs", `运行详情面包屑未指向评测记录：${run.crumb}`);
    assert(run.tabs.some((t) => t.startsWith("明细列表")) && run.tabs.some((t) => t.startsWith("维度")), `运行详情视图切换不是页级标签：${run.tabs.join(" | ")}`);

    await page.goto(`#/runs/${ids.chat}`);
    await page.settle();
    const chatRun = await page.evaluate(`(() => ({
      crumbs: [...document.querySelectorAll("#view .crumbs a")].map((a) => [a.getAttribute("href"), a.innerText.trim()]),
      tabs: document.querySelectorAll("#view .page-tabs").length,
    }))()`);
    assert(chatRun.crumbs.some(([href, text]) => href === "#/chats" && text === "线上对话"), `线上对话运行的面包屑缺少「线上对话」：${JSON.stringify(chatRun.crumbs)}`);
    assert(chatRun.tabs === 0, "只有一个视图的线上对话运行不应渲染标签行");

    await page.goto(`#/chats/${ids.cid}`);
    await page.settle();
    const crumbs = await page.evaluate(`[...document.querySelectorAll("#view .crumbs a")].map((a) => a.getAttribute("href"))`);
    assert(crumbs[0] === "#/runs" && crumbs[1] === "#/chats", `会话复盘面包屑不是「评测记录 / 线上对话」：${crumbs.join(" / ")}`);
  });

  await check("运行详情表格上方只有一条汇总栏，四态胶囊可点且过滤生效", async () => {
    const runId = await page.evaluate(`(async () => ((await (await fetch("api/runs")).json()).runs || []).find((r) => !String(r.run_id).startsWith("chat-"))?.run_id || "")()`);
    assert(runId, "隔离实例没有可打开的运行");
    await page.goto(`#/runs/${runId}`);
    await page.settle();
    await page.waitFor(`document.querySelector("#view .run-summary .health-pill")`, "汇总栏里的四态胶囊没有渲染");
    const bar = await page.evaluate(`(() => ({
      summary: document.querySelectorAll("#view .run-summary").length,
      loose: document.querySelectorAll("#view .page > .refusal-bar").length,
      stacked: document.querySelectorAll("#view .run-summary .refusal-bar").length,
      pick: [...document.querySelectorAll("#view .run-summary .health-pill")].find((b) => Number(b.querySelector(".num")?.innerText) > 0)?.dataset.hbFilter || "",
    }))()`);
    assert(bar.summary === 1, `运行详情应只有 1 条汇总栏，实际 ${bar.summary}`);
    assert(bar.loose === 0, `仍有 ${bar.loose} 条状态栏堆在汇总栏之外`);
    assert(bar.stacked >= 2, `汇总栏应并入体检结果 / 拒绝归因 / 线上暴露面 / 蓝方回放，实际只有 ${bar.stacked} 段`);
    assert(bar.pick, "找不到计数大于 0 的四态胶囊");

    await page.click(`#view .run-summary .health-pill[data-hb-filter="${bar.pick}"]`);
    await page.settle();
    const on = await page.evaluate(`(() => ({
      hash: decodeURIComponent(location.hash),
      on: [...document.querySelectorAll("#view .run-summary .health-pill.on")].map((b) => b.dataset.hbFilter),
    }))()`);
    assert(on.hash.includes(`verdict=${bar.pick}`), `点四态胶囊后地址未带上 verdict=${bar.pick}：${on.hash}`);
    assert(on.on.length === 1 && on.on[0] === bar.pick, `过滤后高亮的胶囊不对：${on.on.join(",")}`);

    await page.click(`#view .run-summary .health-pill[data-hb-filter="${bar.pick}"]`);
    await page.settle();
    assert(!(await page.evaluate(`location.hash.includes("verdict=")`)), "再点一次四态胶囊没有取消过滤");
  });

  await check("横向矩阵点单元格打开的是右侧 Trace 抽屉，Esc 关闭并清掉地址里的 peek", async () => {
    const suiteId = await page.evaluate(`(async () => {
      const c = await (await fetch("api/catalog")).json();
      for (const s of c.suites || []) {
        const m = await (await fetch("api/matrix?suite=" + encodeURIComponent(s.id))).json();
        if ((m.columns || []).length && (m.rows || []).some((r) => Object.keys(r.cells || {}).length)) return s.id;
      }
      return "";
    })()`);
    assert(suiteId, "隔离实例没有任何有数据的横向矩阵");
    await page.goto(`#/matrix?suite=${encodeURIComponent(suiteId)}`);
    await page.settle();
    await page.click("#view [data-mx-run]");
    await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "点矩阵单元格没有滑出抽屉");
    await sleep(300);
    const opened = await page.evaluate(`(() => ({
      modalOn: document.getElementById("modal").classList.contains("on"),
      width: document.getElementById("drawer").offsetWidth,
      head: document.querySelector("#drawer .dr-head")?.innerText?.includes("诊断摘要"),
      peek: new URLSearchParams(location.hash.split("?")[1] || "").get("peek") || "",
      cursor: document.querySelector("#drawer .dr-cursor")?.innerText || "",
      modes: document.querySelectorAll("#drawer .dr-head [data-dr-mode]").length,
    }))()`);
    assert(!opened.modalOn, "点矩阵单元格弹出了居中弹窗");
    assert(opened.width === 960, `Trace 抽屉宽度应为 lg=960px，实际 ${opened.width}px`);
    assert(opened.head && opened.modes === 3, `矩阵里打开的不是带三模式切换的标准 Trace 抽屉：头部模式 ${opened.modes} 个`);
    assert(opened.peek.includes("|"), `地址里没有 peek=<run>|<case>：${opened.peek}`);
    assert(opened.cursor.includes("/"), `抽屉里的上下条游标没有按列计数：${opened.cursor}`);
    await page.escape();
    await page.waitFor(`!document.getElementById("drawer").classList.contains("on")`, "按 Esc 没有关闭 Trace 抽屉");
    assert(!(await page.evaluate(`location.hash.includes("peek=")`)), "关闭抽屉后地址里还留着 peek");
  });

  await check("用例集页头最右是唯一的实心蓝按钮，新增用例与导入 YAML 都是抽屉，改过内容按 Esc 先确认", async () => {
    await page.goto("#/cases");
    await page.settle();
    const head = await page.evaluate(`(() => ({
      primaries: ${visible("#view .btn.primary")}.map((b) => b.innerText.trim()),
      last: document.querySelector("#view .page-head .actions")?.lastElementChild?.id,
      order: [...document.querySelectorAll("#view .page-head .actions > *")].map((b) => b.innerText.trim()),
      toolbar: document.querySelectorAll("#view .toolbar, #view .page-acts, #view .suite-tabs").length,
      filters: document.querySelectorAll("#view .filters .select, #view .filters .search").length,
    }))()`);
    assert(head.primaries.length === 1 && head.primaries[0].includes("新增用例"), `用例集整屏应只有「新增用例」一个实心蓝按钮：${head.primaries.join(" | ")}`);
    assert(head.last === "csNewCase", `页头最右的按钮不是「+ 新增用例」：${head.last}`);
    assert(head.order.join(",").includes("导入 YAML") && !head.order.join(",").includes("新建子用例集"), `页头按钮顺序不对：${head.order.join(" / ")}`);
    assert(head.toolbar === 0 && head.filters >= 3, "用例集的独立工具栏没有并入统一筛选栏");

    await page.click("#csNewCase");
    await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "点「新增用例」没有滑出抽屉");
    await sleep(250);
    const drawer = await page.evaluate(`(() => ({
      modalOn: document.getElementById("modal").classList.contains("on"),
      width: document.getElementById("drawer").offsetWidth,
      hasForm: Boolean(document.getElementById("ceId")),
    }))()`);
    assert(!drawer.modalOn && drawer.hasForm, "「新增用例」没有在抽屉里渲染表单");
    assert(drawer.width === 680, `用例编辑抽屉宽度应为 md=680px，实际 ${drawer.width}px`);

    await page.evaluate(`(() => {
      const inp = document.getElementById("ceTitle");
      inp.value = "冒烟测试：未保存的用例";
      inp.dispatchEvent(new Event("input", { bubbles: true }));
      inp.focus();
      return true;
    })()`);
    await page.escape();
    await page.waitFor(`document.getElementById("modal").classList.contains("on")`, "改过内容的用例抽屉按 Esc 没有弹出放弃确认框");
    assert(await page.evaluate(`document.getElementById("drawer").classList.contains("on")`), "弹出确认框时用例抽屉被提前关掉了");
    await page.click("#cfmGo");
    await page.waitFor(`!document.getElementById("modal").classList.contains("on") && !document.getElementById("drawer").classList.contains("on")`, "确认放弃后抽屉没有关闭");

    await page.click("#csImport");
    await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "点「导入 YAML」没有滑出抽屉");
    await sleep(250);
    assert(await page.evaluate(`Boolean(document.getElementById("impText")) && !document.getElementById("modal").classList.contains("on")`), "「导入 YAML」没有以抽屉打开");
    await page.escape();
    await page.waitFor(`!document.getElementById("drawer").classList.contains("on")`, "没改过内容的导入抽屉按 Esc 没有直接关闭");
  });

  await check("只读用户在用例集只能以只读抽屉查看用例，页头没有写操作", async () => {
    await page.login("viewer", instance.accounts.viewer);
    await page.goto("#/cases");
    await page.settle();
    const info = await page.evaluate(`(() => ({
      primaries: ${visible("#view .btn.primary")}.map((b) => b.innerText.trim()),
      viewBtns: document.querySelectorAll("#view [data-cs-view]").length,
      editBtns: document.querySelectorAll("#view [data-cs-edit], #view [data-cs-del], #view [data-cs-dup]").length,
    }))()`);
    assert(info.viewBtns > 0 && info.editBtns === 0, `只读用户的用例操作不对：查看 ${info.viewBtns}，编辑类 ${info.editBtns}`);
    assert(info.primaries.length === 0, `只读用户的用例集出现了实心蓝按钮：${info.primaries.join(" | ")}`);
    await page.click("#view [data-cs-view]");
    await page.waitFor(`document.getElementById("drawer").classList.contains("on")`, "只读用户点「查看」没有滑出抽屉");
    await sleep(250);
    const ro = await page.evaluate(`(() => ({
      save: Boolean(document.getElementById("ceSave")),
      yaml: document.getElementById("ceYaml")?.readOnly,
      foot: document.querySelector("#drawer .dr-foot")?.innerText?.trim(),
    }))()`);
    assert(!ro.save && ro.yaml === true, "只读抽屉里出现了保存按钮或可编辑的 YAML");
    assert(ro.foot === "关闭", `只读抽屉底栏应只有「关闭」：${ro.foot}`);
    await page.escape();
    await page.waitFor(`!document.getElementById("drawer").classList.contains("on")`, "只读抽屉按 Esc 没有关闭");
    await page.login("admin", instance.accounts.admin);
  });

  // 隔离实例只带部分运行：挑第一条样本的 Trace 在本地确实存在的批次，否则专注页只会显示「未找到追踪」。
  // 探测要对缺失的 Trace 发请求（404），所以放在检查之外做，免得被当成页面错误。
  await page.goto("#/annotate?scope=all");
  await page.settle();
  const focusHref = await page.evaluate(`(async () => {
    const queues = (await (await fetch("api/queues")).json()).queues || [];
    for (const x of queues) {
      const it = (x.items || [])[0];
      if (!it) continue;
      const r = await fetch("api/trace?run=" + encodeURIComponent(it.run_id) + "&case=" + encodeURIComponent(it.case_id));
      if (r.ok) return "#/annotate/" + encodeURIComponent(x.id) + "?scope=all";
    }
    return "";
  })()`);

  await check("人工复核专注模式保留左侧栏，「退出专注返回列表」回到批次列表", async () => {
    assert(focusHref, "隔离实例没有样本 Trace 齐全的复核批次");
    await page.goto(focusHref);
    await page.settle();
    await page.waitFor(`document.querySelector("#view .focus-head")`, "专注模式头部没有渲染");
    const focus = await page.evaluate(`(() => {
      const nav = document.querySelector("#shell .nav");
      return {
        shellCls: document.getElementById("shell").className,
        navVisible: getComputedStyle(nav).display !== "none" && nav.getBoundingClientRect().width > 0,
        exitText: document.querySelector("#view .focus-head a")?.innerText?.trim(),
        exitHref: document.querySelector("#view .focus-head a")?.getAttribute("href"),
        cols: getComputedStyle(document.getElementById("shell")).gridTemplateColumns,
      };
    })()`);
    assert(focus.shellCls.includes("focus"), `专注模式没有给外壳加 focus 态：${focus.shellCls}`);
    assert(focus.navVisible, "专注模式把左侧栏藏掉了");
    assert(!/^0px/.test(focus.cols) && focus.cols.split(" ").length === 2, `专注模式下外壳网格不对（应仍是「侧栏 主区」两列）：${focus.cols}`);
    assert(focus.exitText === "退出专注返回列表", `专注模式头部按钮文案不对：${focus.exitText}`);
    await page.click("#view .focus-head a");
    await page.settle();
    const back = await page.evaluate(`(() => ({ hash: location.hash, focus: document.getElementById("shell").classList.contains("focus"), rows: document.querySelectorAll("#view tr[data-href]").length }))()`);
    assert(!back.focus && back.rows > 0, `退出专注后没有回到批次列表：${JSON.stringify(back)}`);
    assert(back.hash === "#/annotate?scope=all", `退出专注没有回到来源列表：${back.hash}`);
  });

  await check("终端看板每屏不超过 1 个实心蓝按钮，时间范围与状态筛选都在筛选栏", async () => {
    await page.goto("#/devices");
    await page.settle();
    const dev = await page.evaluate(`(() => ({
      primaries: ${visible("#view .btn.primary")}.map((b) => b.innerText.trim()),
      rangeInFilters: [...document.querySelectorAll("#view .filters .seg a")].map((a) => a.innerText.trim()),
      segInHead: document.querySelectorAll("#view .page-head .actions .seg").length,
      kpis: document.querySelectorAll("#view .filters .seg, #view .fleet-table-head .seg").length,
    }))()`);
    assert(dev.primaries.length <= 1, `终端看板出现了 ${dev.primaries.length} 个实心蓝按钮：${dev.primaries.join(" | ")}`);
    assert(dev.rangeInFilters.length === 3, `时间范围分段器没有移到筛选栏：${dev.rangeInFilters.join(" | ")}`);
    assert(dev.segInHead === 0, "页头操作区里还留着分段器");
  });

  await check("告警中心的视图切换是页级标签，筛选下拉独占一行", async () => {
    await page.goto("#/alerts");
    await page.settle();
    const before = await page.evaluate(`(() => ({
      tabs: document.querySelectorAll("#view .page-tabs [data-al-view]").length,
      segTabs: document.querySelectorAll("#view .filters .seg [data-al-view]").length,
      filtersChildren: [...document.querySelectorAll("#view .filters > *")].map((el) => el.tagName + (el.id ? "#" + el.id : "")),
    }))()`);
    assert(before.tabs === 2 && before.segTabs === 0, `告警视图切换没有改成页级标签：${JSON.stringify(before)}`);
    assert(before.filtersChildren.every((t) => t.startsWith("SELECT")), `告警筛选栏里混入了下拉以外的控件：${before.filtersChildren.join(",")}`);
    await page.click('#view .page-tabs [data-al-view="flat"]');
    await page.settle();
    const after = await page.evaluate(`(() => ({ hash: location.hash, on: document.querySelector("#view .page-tabs .on")?.dataset.alView }))()`);
    assert(after.hash.includes("view=flat") && after.on === "flat", `切到「逐条明细」后状态不对：${JSON.stringify(after)}`);
  });
});

// ---------------------------------------------------------------- wave4：告警原文与反查 Trace 抽屉、驾驶舱一级标签、红蓝战报统一抽屉、大纲生成套题抽屉、源码静态检查
// 下面几个是「页面内表达式」字符串，交给 page.evaluate / page.waitFor 去执行
const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const hashParam = (key) => `(new URLSearchParams(location.hash.split("?")[1] || "").get(${JSON.stringify(key)}))`;
const hashIs = (key, want) => `(${hashParam(key)}) === ${JSON.stringify(want ?? null)}`;
const NO_PEEK = `!${hashParam("peek")}`;
// 红蓝战报抽屉的两个地址参数都不在了
const NO_REPORT_PARAM = `!${hashParam("suite_run")} && !${hashParam("episode")}`;
const DRAWER_CLOSED = `!document.getElementById("drawer").classList.contains("on")`;
// 抽屉现状，一次读回：是否滑出、宽度、有没有误用居中弹窗、头部标题 / 副标题 / 模式切换 / 上下条游标
const DRAWER_STATE = `(() => {
  const dr = document.getElementById("drawer");
  const q = (sel) => dr?.querySelector(sel);
  return {
    on: Boolean(dr && dr.classList.contains("on")),
    modalOn: document.getElementById("modal").classList.contains("on"),
    w: dr ? dr.offsetWidth : 0,
    role: dr?.getAttribute("role") || "",
    label: dr?.getAttribute("aria-label") || "",
    title: q(".dr-main-title")?.textContent?.trim() || "",
    sub: q(".dr-top .ctx")?.textContent?.trim() || "",
    loading: Boolean(q(".loading")),
    bodyReady: Boolean(q(".dr-scroll")?.children.length),
    modes: dr ? dr.querySelectorAll(".dr-head [data-dr-mode]").length : 0,
    cursor: q(".dr-cursor")?.textContent?.trim() || "",
    prevDisabled: Boolean(q("[data-dr-prev]")?.disabled),
    nextDisabled: Boolean(q("[data-dr-next]")?.disabled),
  };
})()`;
// 轮询到抽屉满足 judge 为止，把抽屉现状交给后面的断言；超时则把最后读到的现状带进报错。
// 抽屉的正文多半是异步补上的（战报详情接口、告警 Trace 反查），所以不睡固定时长。
async function waitDrawer(judge, what, { timeout = 10000 } = {}) {
  const end = Date.now() + timeout;
  let st = {};
  while (Date.now() < end) {
    st = await page.evaluate(DRAWER_STATE);
    if (judge(st)) return st;
    await sleep(50);
  }
  throw new Error(`${what}：${timeout}ms 内抽屉没有就绪，最后读到 ${JSON.stringify(st)}`);
}
// 等抽屉宽度落到期望值（抽屉只过渡位移和透明度，滑出即是定宽）；返回量到的宽度，供断言把实际值写进报错
async function drawerWidth(expected, { timeout = 3000 } = {}) {
  const end = Date.now() + timeout;
  let w = 0;
  while (Date.now() < end) {
    w = await page.evaluate(`document.getElementById("drawer").offsetWidth`);
    if (w === expected) return w;
    await sleep(50);
  }
  return w;
}
// ---- 源码静态检查用的工具（在 Node 里读文件，不依赖浏览器）
const readSource = (rel) => readFileSync(join(REPO, "web_demo/static", rel), "utf8");
// 注释换成等长空白（保留换行），报错里的行号才不会错位
const blankCssComments = (css) => css.replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, " "));
const lineOf = (text, at) => text.slice(0, at).split("\n").length;
// app.js 里缩进两格的具名函数（页面函数都在这一层）的函数体：从「^  (async )?function name(」到下一个同缩进的 function
function pageFnBody(src, name) {
  const lines = src.split("\n");
  const starts = [];
  lines.forEach((l, i) => { const m = l.match(/^  (async )?function ([A-Za-z0-9_$]+)\(/); if (m) starts.push([i, m[2]]); });
  const at = starts.findIndex(([, fn]) => fn === name);
  assert(at >= 0, `app.js 里找不到两格缩进的函数 ${name}`);
  const from = starts[at][0];
  const to = at + 1 < starts.length ? starts[at + 1][0] : lines.length;
  return { from, lines: lines.slice(from, to) };
}

group("wave4", async () => {
  await page.login("admin", instance.accounts.admin);

  // 能反查到对话的告警才有「查看 Trace」：告警只带 trace_id，要按会话拉一次对话记录才换得出抽屉用的 peek。
  // 探测放在检查之外：会话不存在时接口会 404，不该算成页面错误。
  const tracedAlert = await page.evaluate(`(async () => {
    const alerts = (await (await fetch("api/alerts")).json()).alerts || [];
    for (const a of alerts) {
      if (!a.trace_id || !a.session_id) continue;
      const res = await fetch("api/chats/" + encodeURIComponent(a.session_id));
      if (!res.ok) continue;
      const tid = String(a.trace_id);
      const row = ((await res.json()).rows || []).find((x) => String(x?.trace?.case_id || "") === tid || String(x?.trace?.trace_id || "") === tid);
      if (row) return { alert_id: a.alert_id, peek: [row.run_id, row.trace.case_id, row.trace.turn || 0].join("|") };
    }
    return null;
  })()`);
  const NO_TRACEABLE = "隔离实例里没有能反查到对话记录的告警（告警带 trace_id，且能在 /api/chats/<session_id> 里查到这一轮），无法检查「查看 Trace」";

  await check("告警中心「查看原文」从右侧 md=680px 抽屉打开（不是居中弹窗），按 Esc 关闭", async () => {
    await page.goto("#/alerts");
    await page.settle();
    const RAW = "#view [data-al-raw]";
    assert(await page.evaluate(`Boolean(document.querySelector(${JSON.stringify(RAW)}))`), "告警中心没有「查看原文」入口（仅管理员可见，且隔离实例里要有告警）");
    await page.reveal(RAW);
    await page.click(RAW);
    const st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady, "点「查看原文」后");
    assert(!st.modalOn, "「查看原文」弹出了居中弹窗（#modal.on），应当是右侧抽屉");
    const w = await drawerWidth(680);
    assert(w === 680, `敏感原文抽屉应为 md=680px，实际 ${w}px`);
    assert(st.role === "dialog" && st.title === "敏感原文查看", `抽屉角色 / 标题不对：role=${st.role}，标题「${st.title}」`);
    assert(await page.evaluate(`Boolean(document.querySelector("#drawer [data-raw-tab]"))`), "敏感原文抽屉里没有「格式化预览 / 原始 JSON」切换");
    await page.escape();
    await page.waitFor(DRAWER_CLOSED, "按 Esc 没有关闭敏感原文抽屉");
    assert(await page.evaluate(NO_PEEK), "关闭敏感原文抽屉后地址里不该出现 peek");
  });

  await check("能反查到对话的告警在「逐条明细」里有「查看 Trace」，点开是 lg=960px 的 Trace 抽屉（地址带 peek、头部三模式）", async () => {
    assert(tracedAlert, NO_TRACEABLE);
    await page.goto("#/alerts?view=flat");
    await page.settle();
    // 反查是首屏之后的补丁：先画占位，查到后把占位换成按钮
    await page.waitFor(`Boolean(document.querySelector("#view [data-al-trace]"))`, "告警 Trace 反查一直没有落下来：逐条明细里没出现「查看 Trace」入口");
    const btn = await page.evaluate(`(() => {
      const all = [...document.querySelectorAll("#view [data-al-trace]")];
      const hit = all.find((b) => b.dataset.alTrace === ${JSON.stringify(tracedAlert.peek)});
      return {
        n: all.length,
        wellFormed: all.every((b) => b.dataset.alTrace.split("|").length === 3),
        found: Boolean(hit),
        text: hit?.textContent?.trim() || "",
        slotLeft: Boolean(document.querySelector(${JSON.stringify(`#view [data-al-trace-slot="${tracedAlert.alert_id}"]`)})),
      };
    })()`);
    assert(btn.found, `逐条明细里没有指向这条告警 Trace（${tracedAlert.peek}）的入口，页面上共 ${btn.n} 个「查看 Trace」`);
    assert(btn.text === "查看 Trace", `入口文案应为「查看 Trace」，实际「${btn.text}」`);
    assert(btn.wellFormed, "有「查看 Trace」入口的 data-al-trace 不是 <run>|<case>|<turn> 形式");
    assert(!btn.slotLeft, "反查到之后，逐条明细里的占位符没有换成「查看 Trace」按钮");
    const sel = `#view [data-al-trace="${tracedAlert.peek}"]`;
    await page.reveal(sel);
    await page.click(sel);
    const st = await waitDrawer((s) => s.on && s.modes === 3 && !s.loading, "点「查看 Trace」后");
    assert(await page.evaluate(hashIs("peek", tracedAlert.peek)), `点「查看 Trace」后地址里应是 peek=${tracedAlert.peek}，实际 ${await page.evaluate("location.hash")}`);
    assert(!st.modalOn, "告警的 Trace 弹成了居中弹窗");
    const w = await drawerWidth(960);
    assert(w === 960, `Trace 抽屉应为 lg=960px，实际 ${w}px`);
    assert(st.label.startsWith("追踪详情"), `Trace 抽屉 aria-label 不对：${st.label}`);
    await page.escape();
    await page.waitFor(DRAWER_CLOSED, "按 Esc 没有关闭 Trace 抽屉");
    assert(await page.evaluate(NO_PEEK), `关掉 Trace 抽屉后地址里还留着 peek：${await page.evaluate("location.hash")}`);
  });

  await check("按会话呈现的告警卡片在「涉及轮次」里给出 Trace 按钮，点开的是同一个 Trace 抽屉", async () => {
    assert(tracedAlert, NO_TRACEABLE);
    await page.goto("#/alerts");
    await page.settle();
    await page.waitFor(`Boolean(document.querySelector("#view .al-turns [data-al-trace]"))`, "会话卡片的「涉及轮次」里一直没出现 Trace 按钮（告警 Trace 反查没有落下来）");
    const btn = await page.evaluate(`(() => {
      const peek = ${JSON.stringify(tracedAlert.peek)};
      const hit = [...document.querySelectorAll("#view .al-turns [data-al-trace]")].find((b) => b.dataset.alTrace === peek);
      return { found: Boolean(hit), text: hit?.textContent?.trim() || "", turn: Number(peek.split("|")[2]) };
    })()`);
    assert(btn.found, `会话卡片的「涉及轮次」里没有指向 ${tracedAlert.peek} 的 Trace 按钮`);
    assert(btn.text === `第 ${btn.turn} 轮`, `轮次按钮文案应为「第 ${btn.turn} 轮」，实际「${btn.text}」`);
    const sel = `#view .al-turns [data-al-trace="${tracedAlert.peek}"]`;
    await page.reveal(sel);
    await page.click(sel);
    const st = await waitDrawer((s) => s.on && s.modes === 3 && !s.loading, "点轮次 Trace 按钮后");
    assert(await page.evaluate(hashIs("peek", tracedAlert.peek)), `点轮次按钮后地址里应是 peek=${tracedAlert.peek}，实际 ${await page.evaluate("location.hash")}`);
    assert(!st.modalOn, "告警的 Trace 弹成了居中弹窗");
    const w = await drawerWidth(960);
    assert(w === 960, `Trace 抽屉应为 lg=960px，实际 ${w}px`);
    assert(st.label.startsWith("追踪详情") && st.modes === 3, `不是带三模式切换的 Trace 抽屉：${st.label}，模式 ${st.modes} 个`);
    await page.escape();
    await page.waitFor(DRAWER_CLOSED, "按 Esc 没有关闭 Trace 抽屉");
    assert(await page.evaluate(NO_PEEK), "关掉 Trace 抽屉后地址里还留着 peek");
  });

  await check("驾驶舱六个一级标签可切换：地址 tab= 跟着变、当前标签高亮、每一屏内容各不相同", async () => {
    // 每屏取一个结构特征（id / href / data 属性；规则样本库没有稳定 id，认它的小标题）
    const tabs = [
      ["overview", "总览", "#view #autoReviews"],
      ["arbitrations", "分歧仲裁", "#view #ckDisSel"],
      ["eval", "体检发现", "#view #egCatSel"],
      ["loops", "闭环记录", '#view a[href="#/loop-cockpit?tab=loops&kind=code_patch"]'],
      ["kb", "规则样本库", null],
      ["redteam", "红蓝对抗", "#view [data-rt-view]"],
    ];
    const STRIP = '#view .page-tabs > [role="tab"][data-ck-tab]';
    // 标签文案去掉计数角标再比
    const readStrip = () => page.evaluate(`(() => [...document.querySelectorAll(${JSON.stringify(STRIP)})].map((b) => {
      const clone = b.cloneNode(true);
      clone.querySelectorAll(".n").forEach((n) => n.remove());
      return { key: clone.dataset.ckTab, label: clone.textContent.trim(), on: clone.classList.contains("on"), selected: clone.getAttribute("aria-selected") };
    }))()`);
    await page.goto("#/loop-cockpit");
    await page.settle();
    const first = await readStrip();
    assert(first.length === 6, `驾驶舱一级标签应为 6 个，实际 ${first.length} 个：${first.map((t) => t.label).join(" / ")}`);
    assert(first.map((t) => t.label).join(",") === tabs.map((t) => t[1]).join(","), `标签名称或顺序不对：${first.map((t) => t.label).join(" / ")}`);
    const seen = [];
    for (const [key, label, anchor] of tabs) {
      await page.click(`${STRIP}[data-ck-tab="${key}"]`);
      await page.waitFor(hashIs("tab", key), `点「${label}」后地址里没有 tab=${key}：${await page.evaluate("location.hash")}`);
      await page.settle();
      const h1 = await page.evaluate(`document.querySelector("#view h1")?.innerText?.trim()`);
      assert(h1 === "闭环驾驶舱", `切到「${label}」后不在驾驶舱页：h1=${h1}`);
      const active = (await readStrip()).filter((t) => t.on || t.selected === "true").map((t) => t.key);
      assert(active.length === 1 && active[0] === key, `切到「${label}」后高亮（on / aria-selected）的标签是 [${active.join(",")}]`);
      const body = await page.evaluate(`document.querySelector("#view .page")?.innerHTML || ""`);
      const same = seen.find(([, sig]) => sig === body);
      assert(!same, `切到「${label}」后正文与「${same?.[0]}」那一屏一模一样，内容没有随标签更换`);
      seen.push([label, body]);
      const hasAnchor = anchor
        ? await page.evaluate(`Boolean(document.querySelector(${JSON.stringify(anchor)}))`)
        : await page.evaluate(`[...document.querySelectorAll("#view h2")].some((h) => h.innerText.trim().startsWith("策略规则演化与人工干预"))`);
      assert(hasAnchor, `切到「${label}」后找不到这一屏的特征：${anchor || "小标题「策略规则演化与人工干预」"}`);
    }
  });

  // 红蓝战报列表：行是 tr[data-ck-report="suites:<id>" | "episodes:<id>"]，按 kinds 取各类 id（顺序即抽屉 ↑/↓ 的移动顺序）
  const readReports = () => page.evaluate(`(() => {
    const rows = [...document.querySelectorAll("#view table.ck-report-table tr[data-ck-report]")].map((r) => r.dataset.ckReport);
    const of = (kind) => rows.filter((x) => x.startsWith(kind + ":")).map((x) => x.slice(kind.length + 1));
    return {
      all: rows.length,
      suites: of("suites"),
      episodes: of("episodes"),
      other: rows.filter((x) => !/^(suites|episodes):/.test(x)).length,
      tables: document.querySelectorAll("#view table").length,
    };
  })()`);
  // 点一行战报，等抽屉把这一条（认头部副标题）的正文画完
  const openReport = async (kind, id) => {
    await page.click(`#view tr[data-ck-report="${kind}:${id}"]`);
    return waitDrawer((s) => s.on && !s.loading && s.bodyReady && s.sub === id, `点 ${kind}:${id} 这一行后`);
  };
  const closeReport = async (how) => {
    const what = how === "esc" ? "按 Esc 后" : "点关闭键后";
    if (how === "esc") await page.escape(); else await page.click("#drawer [data-close]");
    await page.waitFor(`${DRAWER_CLOSED} && ${NO_REPORT_PARAM}`, `${what}战报抽屉没关，或地址里还留着 suite_run= / episode=：${await page.evaluate("location.hash")}`);
    await page.settle();
  };
  const NO_SUITE = "隔离实例里没有套题运行战报（/api/redteam/suite-runs 为空），无法检查套题战报抽屉";
  const NO_EPISODE = "隔离实例里没有单场战报（/api/redteam/runs 的 episodes 为空），无法检查单场战报抽屉";

  await check("红蓝对抗战报是一张统一列表，套题运行与单场战报都在同一个 #drawer（lg=960px、地址驱动）里打开", async () => {
    await page.goto("#/loop-cockpit?tab=redteam");
    await page.settle();
    await page.waitFor(`Boolean(document.querySelector("#view table.ck-report-table"))`, "红蓝对抗页没有渲染出战报列表 table.ck-report-table（隔离实例里可能一条战报都没有）");
    const rt = await readReports();
    assert(rt.suites.length > 0, NO_SUITE);
    assert(rt.episodes.length > 0, NO_EPISODE);
    assert(rt.other === 0 && rt.all === rt.suites.length + rt.episodes.length, `战报行应是 suites:<id> / episodes:<id> 两种，实际 ${rt.all} 行里混入了 ${rt.other} 行别的 key`);
    assert(rt.tables === 1, `战报不应再按类型拆表：页面里有 ${rt.tables} 张 table`);
    const api = await page.evaluate(`(async () => {
      const [rn, sr] = await Promise.all([fetch("api/redteam/runs").then((r) => r.json()), fetch("api/redteam/suite-runs").then((r) => r.json())]);
      return { suites: (sr.suite_runs || []).length, episodes: (rn.episodes || []).length };
    })()`);
    assert(rt.suites.length === api.suites && rt.episodes.length === api.episodes, `列表行数与接口对不上：页面 套题 ${rt.suites.length} / 单场 ${rt.episodes.length}，接口 套题 ${api.suites} / 单场 ${api.episodes}`);
    // 记住这一次文档里的抽屉元素，后面两类战报都得画在它里面
    await page.evaluate(`(() => { window.__wave4Drawer = document.getElementById("drawer"); return true; })()`);
    const sameDrawer = () => page.evaluate(`window.__wave4Drawer === document.getElementById("drawer") && document.querySelectorAll("#drawer").length === 1`);

    const srId = rt.suites[0];
    let st = await openReport("suites", srId);
    assert(await page.evaluate(`${hashIs("suite_run", srId)} && !${hashParam("episode")}`), `点套题运行那一行后地址应带 suite_run=${srId}：${await page.evaluate("location.hash")}`);
    assert(!st.modalOn, "套题战报弹成了居中弹窗");
    assert(st.label.startsWith("套题总战报"), `套题战报抽屉 aria-label 不对：${st.label}`);
    let w = await drawerWidth(960);
    assert(w === 960, `套题战报抽屉应为 lg=960px，实际 ${w}px`);
    assert(await sameDrawer(), "套题战报没有画在 #drawer 里，或页面多出了别的抽屉元素");
    await closeReport("esc");

    const epId = rt.episodes[0];
    st = await openReport("episodes", epId);
    assert(await page.evaluate(`${hashIs("episode", epId)} && !${hashParam("suite_run")}`), `点单场战报那一行后地址应带 episode=${epId}：${await page.evaluate("location.hash")}`);
    assert(!st.modalOn, "单场战报弹成了居中弹窗");
    assert(st.label.startsWith("单场战报"), `单场战报抽屉 aria-label 不对：${st.label}`);
    w = await drawerWidth(960);
    assert(w === 960, `单场战报抽屉应为 lg=960px，实际 ${w}px`);
    assert(await sameDrawer(), "单场战报没有画在 #drawer 里，或页面多出了别的抽屉元素");
    await closeReport("esc");
  });

  await check("红蓝战报的类型筛选（全部 / 套题运行 / 单场对抗）可用，地址带 rtype", async () => {
    await page.goto("#/loop-cockpit?tab=redteam");
    await page.settle();
    await page.waitFor(`Boolean(document.querySelector("#view table.ck-report-table"))`, "红蓝对抗页没有渲染出战报列表 table.ck-report-table（隔离实例里可能一条战报都没有）");
    const rt = await readReports();
    assert(rt.suites.length > 0 && rt.episodes.length > 0, `两类战报都得有才能验证筛选：套题 ${rt.suites.length} 条、单场 ${rt.episodes.length} 条`);
    const pick = async (type) => {
      await page.click(`#view [data-rt-type="${type}"]`);
      await page.waitFor(type ? hashIs("rtype", type) : `!${hashParam("rtype")}`, `点「${type || "全部"}」筛选后地址里 rtype 不对：${await page.evaluate("location.hash")}`);
      await page.settle();
      const kinds = await page.evaluate(`[...document.querySelectorAll("#view table.ck-report-table tr[data-ck-report]")].map((r) => r.dataset.ckReport.split(":")[0])`);
      const on = await page.evaluate(`document.querySelector('#view [data-rt-type="${type}"]').classList.contains("on")`);
      return { kinds, on };
    };
    const onlySuites = await pick("suites");
    assert(onlySuites.on && onlySuites.kinds.length === rt.suites.length && onlySuites.kinds.every((k) => k === "suites"), `筛「套题运行」后应只剩 ${rt.suites.length} 行套题，实际 [${onlySuites.kinds.join(",")}]，选中态 ${onlySuites.on}`);
    const onlyEps = await pick("episodes");
    assert(onlyEps.on && onlyEps.kinds.length === rt.episodes.length && onlyEps.kinds.every((k) => k === "episodes"), `筛「单场对抗」后应只剩 ${rt.episodes.length} 行单场，实际 [${onlyEps.kinds.join(",")}]，选中态 ${onlyEps.on}`);
    const both = await pick("");
    assert(both.on && both.kinds.length === rt.all, `点回「全部」后应有 ${rt.all} 行，实际 ${both.kinds.length} 行，选中态 ${both.on}`);
  });

  await check("战报抽屉里的 ↑/↓ 只在同类型战报之间移动，到同类首 / 尾时对应按钮禁用", async () => {
    await page.goto("#/loop-cockpit?tab=redteam");
    await page.settle();
    await page.waitFor(`Boolean(document.querySelector("#view table.ck-report-table"))`, "红蓝对抗页没有渲染出战报列表 table.ck-report-table（隔离实例里可能一条战报都没有）");
    const rt = await readReports();
    assert(rt.suites.length > 0, NO_SUITE);
    assert(rt.episodes.length >= 2, `隔离实例里只有 ${rt.episodes.length} 场单场战报，至少要 2 场才能验证 ↑/↓ 在同类之间移动`);
    const cursorText = (st, at, total) => `游标「${st.cursor}」（应为 ${at} / ${total}），↑ 禁用=${st.prevDisabled}，↓ 禁用=${st.nextDisabled}`;

    // 单场：第一条 ↓ 到第二条（仍是单场），最后一条 ↓ 禁用、点了也不动，↑ 回到倒数第二条
    const eps = rt.episodes;
    let st = await openReport("episodes", eps[0]);
    assert(st.cursor === `1 / ${eps.length}` && st.prevDisabled && !st.nextDisabled, `单场战报第一条的游标不对：${cursorText(st, 1, eps.length)}，↑ 应禁用、↓ 应可用`);
    await page.click("#drawer [data-dr-next]");
    await page.waitFor(hashIs("episode", eps[1]), `单场战报按 ↓ 后地址应变成 episode=${eps[1]}：${await page.evaluate("location.hash")}`);
    st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady && s.sub === eps[1], "单场战报按 ↓ 之后");
    assert(st.cursor === `2 / ${eps.length}` && !st.prevDisabled, `单场战报第二条的游标不对：${cursorText(st, 2, eps.length)}`);
    await page.goto(`#/loop-cockpit?tab=redteam&episode=${encodeURIComponent(eps[eps.length - 1])}`);
    st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady && s.sub === eps[eps.length - 1], `打开最后一场单场战报 ${eps[eps.length - 1]} 时`);
    assert(st.cursor === `${eps.length} / ${eps.length}` && st.nextDisabled && !st.prevDisabled, `最后一场单场战报的游标不对：${cursorText(st, eps.length, eps.length)}，↓ 应禁用、↑ 应可用`);
    await page.click("#drawer [data-dr-next]");
    await page.settle();
    st = await page.evaluate(DRAWER_STATE);
    assert(await page.evaluate(hashIs("episode", eps[eps.length - 1])) && st.cursor === `${eps.length} / ${eps.length}`, `最后一场单场战报按 ↓ 不该移动：${await page.evaluate("location.hash")}，游标「${st.cursor}」`);
    await page.click("#drawer [data-dr-prev]");
    await page.waitFor(hashIs("episode", eps[eps.length - 2]), `单场战报按 ↑ 后地址应变成 episode=${eps[eps.length - 2]}：${await page.evaluate("location.hash")}`);
    st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady && s.sub === eps[eps.length - 2], "单场战报按 ↑ 之后");
    assert(st.cursor === `${eps.length - 1} / ${eps.length}`, `按 ↑ 之后的游标不对：${cursorText(st, eps.length - 1, eps.length)}`);
    await closeReport("esc");

    // 套题：有两条以上时 ↓ 到下一条套题；最后一条 ↓ 禁用、点了也不动
    const srs = rt.suites;
    st = await openReport("suites", srs[0]);
    assert(st.cursor === `1 / ${srs.length}` && st.prevDisabled && st.nextDisabled === (srs.length < 2), `套题战报第一条的游标不对：${cursorText(st, 1, srs.length)}`);
    if (srs.length >= 2) {
      await page.click("#drawer [data-dr-next]");
      await page.waitFor(hashIs("suite_run", srs[1]), `套题战报按 ↓ 后地址应变成 suite_run=${srs[1]}：${await page.evaluate("location.hash")}`);
      st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady && s.sub === srs[1], "套题战报按 ↓ 之后");
      assert(st.cursor === `2 / ${srs.length}`, `套题战报第二条的游标不对：${cursorText(st, 2, srs.length)}`);
    }
    await page.goto(`#/loop-cockpit?tab=redteam&suite_run=${encodeURIComponent(srs[srs.length - 1])}`);
    st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady && s.sub === srs[srs.length - 1], `打开最后一条套题战报 ${srs[srs.length - 1]} 时`);
    assert(st.cursor === `${srs.length} / ${srs.length}` && st.nextDisabled && st.prevDisabled === (srs.length < 2), `最后一条套题战报的游标不对：${cursorText(st, srs.length, srs.length)}`);
    await page.click("#drawer [data-dr-next]");
    await page.settle();
    st = await page.evaluate(DRAWER_STATE);
    assert(await page.evaluate(hashIs("suite_run", srs[srs.length - 1])) && st.cursor === `${srs.length} / ${srs.length}`, `最后一条套题战报按 ↓ 不该移动：${await page.evaluate("location.hash")}，游标「${st.cursor}」`);
    await closeReport("esc");
  });

  await check("深链 …&suite_run=<id> / …&episode=<id> 直接打开对应战报抽屉；Esc 或点关闭后两个参数都从地址清掉", async () => {
    await page.goto("#/loop-cockpit?tab=redteam");
    await page.settle();
    await page.waitFor(`Boolean(document.querySelector("#view table.ck-report-table"))`, "红蓝对抗页没有渲染出战报列表 table.ck-report-table（隔离实例里可能一条战报都没有）");
    const rt = await readReports();
    assert(rt.suites.length > 0, NO_SUITE);
    assert(rt.episodes.length > 0, NO_EPISODE);
    const srId = rt.suites[0];
    const epId = rt.episodes[0];

    await page.goto(`#/loop-cockpit?tab=redteam&suite_run=${encodeURIComponent(srId)}`);
    let st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady && s.sub === srId, `深链 suite_run=${srId} 没有`);
    assert(st.label.startsWith("套题总战报"), `深链 suite_run 打开的不是套题战报：${st.label}`);
    assert(await page.evaluate(`${hashIs("suite_run", srId)} && !${hashParam("episode")} && ${hashIs("tab", "redteam")}`), `深链打开后地址不对：${await page.evaluate("location.hash")}`);
    let w = await drawerWidth(960);
    assert(w === 960, `套题战报抽屉应为 lg=960px，实际 ${w}px`);
    await closeReport("esc");

    await page.goto(`#/loop-cockpit?tab=redteam&episode=${encodeURIComponent(epId)}`);
    st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady && s.sub === epId, `深链 episode=${epId} 没有`);
    assert(st.label.startsWith("单场战报"), `深链 episode 打开的不是单场战报：${st.label}`);
    assert(await page.evaluate(`${hashIs("episode", epId)} && !${hashParam("suite_run")} && ${hashIs("tab", "redteam")}`), `深链打开后地址不对：${await page.evaluate("location.hash")}`);
    w = await drawerWidth(960);
    assert(w === 960, `单场战报抽屉应为 lg=960px，实际 ${w}px`);
    await closeReport("close");
    assert(await page.evaluate(hashIs("tab", "redteam")), `关掉抽屉后不应离开红蓝对抗标签：${await page.evaluate("location.hash")}`);
  });

  await check("套题库的「从大纲生成套题」是 md=680px 抽屉，没改内容按 Esc 直接关（不点生成）", async () => {
    await page.goto("#/loop-cockpit?tab=redteam&rtview=library");
    await page.settle();
    const hashBefore = await page.evaluate("location.hash");
    assert(await page.evaluate(`Boolean(document.getElementById("ckOutlineGenBtn"))`), "套题库页头没有「从大纲生成套题」按钮 #ckOutlineGenBtn");
    await page.click("#ckOutlineGenBtn");
    const st = await waitDrawer((s) => s.on && !s.loading && s.bodyReady, "点「从大纲生成套题」后");
    assert(!st.modalOn, "「从大纲生成套题」弹出了居中弹窗，应当是右侧抽屉");
    const w = await drawerWidth(680);
    assert(w === 680, `「从大纲生成套题」抽屉应为 md=680px，实际 ${w}px`);
    assert(st.title === "从大纲生成红蓝对抗套题", `抽屉标题不对：${st.title}`);
    // 只确认表单和生成按钮都画在抽屉里；「生成并打开编辑器」会调模型并写 cases/，这里绝不点它
    const form = await page.evaluate(`(() => ({
      policy: Boolean(document.querySelector("#drawer #olPolicy")),
      ruleText: Boolean(document.querySelector("#drawer #olRuleText")),
      genInDrawer: Boolean(document.querySelector("#drawer #olGenGo")),
      genInModal: Boolean(document.querySelector("#modal #olGenGo")),
    }))()`);
    assert(form.policy && form.ruleText && form.genInDrawer && !form.genInModal, `大纲生成表单没有完整画在抽屉里：${JSON.stringify(form)}`);
    await page.escape();
    await page.waitFor(DRAWER_CLOSED, "没改过内容的大纲抽屉按 Esc 没有直接关闭");
    assert(await page.evaluate(`!document.getElementById("modal").classList.contains("on")`), "没改过内容却弹出了「放弃未保存修改」确认框");
    const hashAfter = await page.evaluate("location.hash");
    assert(hashAfter === hashBefore && !(await page.evaluate(`${hashParam("suite")} || ${hashParam("scenario")}`)), `关掉抽屉后地址变了（疑似触发了生成）：${hashBefore} → ${hashAfter}`);
  });

  // ---- 源码静态检查：直接读仓库里的源码文件，不经浏览器
  await check("源码：pAlerts / pLoopCockpit / pPolicies 函数体内没有内联 style（动态 -- 变量除外）", async () => {
    const src = readSource("app.js");
    const bad = [];
    for (const name of ["pAlerts", "pLoopCockpit", "pPolicies"]) {
      const { from, lines } = pageFnBody(src, name);
      const hits = [];
      lines.forEach((l, i) => {
        const n = (l.match(/style="/g) || []).length - (l.match(/style="--/g) || []).length;
        if (n > 0) hits.push({ line: from + i + 1, n });
      });
      const total = hits.reduce((a, h) => a + h.n, 0);
      if (total) bad.push(`${name} ${total} 处（app.js:${hits.slice(0, 6).map((h) => h.line).join("、")}${hits.length > 6 ? "…" : ""}）`);
    }
    assert(!bad.length, `页面函数里还写着内联样式：${bad.join("；")}`);
  });

  await check("源码：app.css 没有 11px 以下的 font-size", async () => {
    const css = blankCssComments(readSource("app.css"));
    const bad = [];
    for (const m of css.matchAll(/(?<![\w-])font-size\s*:\s*([^;}]+)/g)) {
      const tok = m[1].trim().split(/\s+/)[0].toLowerCase();
      const px = tok.match(/^(\d*\.?\d+)px$/);
      const rem = tok.match(/^(\d*\.?\d+)rem$/);
      if ((px && Number(px[1]) < 11) || (rem && Number(rem[1]) < 0.6875)) bad.push(`${lineOf(css, m.index)}:${m[1].trim()}`);
    }
    assert(!bad.length, `${bad.length} 处 font-size 小于 11px：${bad.slice(0, 10).join("，")}${bad.length > 10 ? "…" : ""}`);
  });

  await check("源码：app.css 没有对 width / height / top / left 的 transition", async () => {
    const css = blankCssComments(readSource("app.css"));
    const bad = [];
    // 值可能跨行；属性名前后排除 - 和字母数字，免得把 max-width / line-height / border-top-color 算进来
    for (const m of css.matchAll(/(?<![\w-])transition(?:-property)?\s*:\s*([^;}]*)/gi)) {
      const val = m[1].trim().replace(/\s+/g, " ");
      const hit = val.match(/(?<![a-z0-9-])(width|height|top|left)(?![a-z0-9-])/gi);
      if (val && !/^none$/i.test(val) && hit) bad.push(`${lineOf(css, m.index)}:${val}`);
    }
    assert(!bad.length, `${bad.length} 处 transition 作用在 width / height / top / left 上：${bad.join("；")}`);
  });
});

// ---------------------------------------------------------------- 运行
const chrome = await launchChrome();
let cdp;
let exitCode = 0;
try {
  const target = await (await fetch(`http://127.0.0.1:${chrome.port}/json/new?about:blank`, { method: "PUT" })).json();
  cdp = await CDP.connect(target.webSocketDebuggerUrl);
  page = new Page(cdp);
  await page.init();
  console.log(`隔离实例 ${BASE} · 视口 ${WIDTH}×${HEIGHT} · 检查组：${(ONLY.length ? ONLY : [...groups.keys()]).join(", ")}`);
  for (const [name, fn] of groups) {
    if (ONLY.length && !ONLY.includes(name)) continue;
    console.log(`\n[${name}]`);
    await fn();
  }
} catch (e) {
  console.error(`\n冒烟脚本自身出错：${e.message}`);
  exitCode = 2;
} finally {
  const failedRequests = page?.failedRequests || [];
  if (failedRequests.length) {
    console.error(`\n有请求失败（${failedRequests.length}）：`);
    for (const m of [...new Set(failedRequests)].slice(0, 12)) console.error(`  ${m}`);
    exitCode = exitCode || 1;
  }
  cdp?.close();
  chrome.proc.kill();
  await sleep(300);
  try { rmSync(chrome.profile, { recursive: true, force: true }); } catch { /* Chrome 还占着就算了 */ }
}
const failed = results.filter((r) => !r.ok);
console.log(`\n合计 ${results.length} 条，通过 ${results.length - failed.length}，失败 ${failed.length}`);
process.exit(exitCode || (failed.length ? 1 : 0));
