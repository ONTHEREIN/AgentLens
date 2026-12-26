# AgentLens 审计台全站界面统一与四类容器底座实施计划

关联设计文档：`docs/superpowers/specs/2026-12-26-ui-unification-and-overlay-system-design.md`（2026-12-26 已批准）  
日期：2026-12-26

## 实施总览

按「Wave 0 开工准备 → Wave 1 容器底座 → Wave 2 设置中心 → Wave 3 旧页面对齐 → Wave 4 告警与驾驶舱降噪、全站终检」推进。每个波次独立验收，全程**零新增依赖、零构建步骤、不改后端**（`web_demo/server.py` 与 `agentlens/` 一行不动）。

| 波次 | 目标 | 核心改动 | 独立可验证产物 |
|---|---|---|---|
| **Wave 0** | 验证脚手架与基线 | 新增 `tests/web/`（隔离实例、无头浏览器冒烟、Node 单测） | 冒烟脚本在未改动的界面上跑通；记下基线数字 |
| **Wave 1** | 图标、开关、动效变量与四类容器底座 | 新增 `web_demo/static/ui-core.js`；改 `index.html`、`app.js` 的全局原语、`app.css` | 弹窗三档且都有关闭键；右下角通知栈可叠放；Trace 抽屉可铺满、Esc 逐层退出；全平台页面的被测对象切换器显示「全平台」 |
| **Wave 2** | `#/settings` 设置中心与 `策略与场景` 瘦身 | 新增 `pSettings`；迁走 `settingsModal`、`pUsers`、通知渠道与探测器 Token；策略编辑/历史进抽屉 | 六个分组可用；三个旧地址自动跳转；设置弹窗代码删除 |
| **Wave 3** | 旧页面骨架对齐 | `pCases`、`pRuns` 系列、`pRunDetail`、`pMatrix`、`pFocus`、`pDevices` | 评测记录四个子视图共用父标题；矩阵单元格直开 Trace 抽屉；运行详情顶部只剩一条汇总栏 |
| **Wave 4** | 告警中心、闭环驾驶舱降噪与终检 | `pAlerts`、`pLoopCockpit` 及其弹窗；两套标尺清单 | 新三页无彩虹色、无 11px 以下小字、无静态内联样式；全站回归通过 |

文中的行号会随其他会话的改动漂移，**一律以函数名为准**。设计文档里已经写清楚的规则这里不重复，只写落到哪个函数、怎么验。

---

## 开工前必须成立

1. **共享的三个前端文件已安静下来。** 另一个 ZCode 会话在做「终端看板」（`pDevices`、`fleetTrendSvg`、`probeInstallGuideModal`、`probeQuarantineModal`，样式在 `app.css` 末尾「fleet / devices dashboard」一节）。它已经把页面写进 `app.js`；每次动 `index.html`、`app.js`、`app.css` 之前，先确认这三个文件的修改时间已稳定几分钟。它的成果一律保留，只做样式对齐。
2. **改共享文件之前留基线。** 把当时的 `index.html`、`app.css`、`app.js` 复制到仓库外的 `/tmp/agentlens-ui-baseline/<时间>/`，之后每个波次的差异都对着这份基线看，出问题能整段还原。
3. **只用 Edit 做定点替换，不整文件重写。** 这三个文件上混着其他会话未提交的改动（`app.js` 三十多处、`app.css` 数处、`server.py` 数百行），整文件重写会把它们冲掉。
4. **测试与手工验证都不碰真实数据。** 浏览器验证一律连 `tests/web/serve_isolated.py` 起的隔离实例：数据目录在 `/tmp`，裁判配置置空，非本机连接一律拦截；不连 8765 上那个旧服务，不提交任何会写 `agents/`、`policies/`、`reviews/` 的表单。
5. **提交要用户点头。** 仓库规则是「一次提交 = 一件事」，信息用 `type(scope): 中文描述`。但三个共享文件上混着别人的改动，按文件提交会把它们一并带入，所以每个波次末尾只列出建议提交点，等用户决定。

---

## Wave 0：开工准备（不改产品代码）

### 新增文件
- `tests/web/serve_isolated.py`：隔离实例启动器。导入仓库的 `web_demo.server`，在调用 `main()` 之前把 `RESULTS_DIR`、`LABELS_FILE`、`QUEUES_FILE`、`CHAT_DIR`、`LOOPS_DIR`、`runner.CACHE_DIR`、`judge_llm.JudgeConfig.load`（置为返回 `None`）、`audit`/`judge.base` 的缓存目录都指到一个 `mktemp -d` 根下，`AgentRegistry` 也指向该根；给 `socket.socket.connect` / `getaddrinfo` 加非本机即拒绝的拦截；用 `--port 0` 之外的空闲端口启动，打印地址与进程号；`--seed` 时通过 `/api/auth/register` 建第一个管理员、再用不联网的离线回放跑一轮种子用例，让页面有数据可看。静态文件仍从仓库的 `web_demo/static` 读取（服务端带 `Cache-Control: no-store`），所以改完刷新即见。
- `tests/web/smoke.mjs`：无头 Chrome 冒烟。用 Node 内置的 `WebSocket` 连 CDP，不装 puppeteer。参数：地址、账号、密码、要跑的检查组。每次先整页加载（只改 hash 会沿用旧的 `app.js`），登录用 `#authForm.requestSubmit()`，键盘用 `Input.dispatchKeyEvent`；任何一条检查失败或页面控制台出现未捕获异常即退出码非 0。
- `tests/web/unit/*.test.mjs`：Node 内置 `node --test` 跑的纯逻辑单测。
- `tests/web/run.sh`：依次跑 `node --check`、`node --test`、冒烟，任一步失败即停。

### 基线
```bash
tests/web/run.sh                       # 改动前先跑通，记下检查条数
node --check web_demo/static/app.js
```
Python 套件从隔离副本跑一遍并记数（本工作不改后端，此后只在 Wave 4 末尾再跑一次作回归）：
```bash
dst=$(mktemp -d) && { git ls-files -z; git ls-files --others --exclude-standard -z; } \
  | rsync -0 -a --files-from=- --exclude=.git --exclude=.venv --exclude=results --exclude=recordings ./ "$dst/" \
  && cd "$dst" && /Volumes/Exter/Coding_Project/AgentLens/.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```
已知的基线噪音：`tests/test_assistant_core.py` 是 pytest 风格、仓库没有 pytest，表现为一个导入错误；`tests/test_eval_probe_isolation.py` 依赖真实运行数据。两者都与本工作无关。

### 会绊倒实施者的几处现状
- `onRoute()` 每次都调 `syncPeek()`，URL 里没有 `peek` 时它会把 `#drawer` 清空；任务完成后的 `rerender()` 也走这条路。
- `--nav-w` 的折叠态（`56px`）只定义在 `.shell.collapsed` 上，而 `#drawer`、`#assistantPanel` 是 `body` 的直接子元素，只能拿到 `:root` 的 `196px`。
- `openModal()` 在弹窗已打开时是原地替换内容；`settingsModal → agentFormModal`、`recoveryCodeModal → showRecoveryCodeModal` 靠这一点做「弹窗里换页」。
- `api()` 自己不弹提示，全站 200 多处 `toast(...)` 分散在调用方。
- 全局键盘处理里，焦点在 `input / textarea / select` 时会在处理抽屉和助手的 Esc 之前直接返回。
- 设置入口今天只对管理员显示（`settingsBtn.hidden = !admin`，三个点击处理都带 `isAdmin()`）。
- 没有任何脚本设置 `data-theme`，主题现在只跟随系统；`app.css` 已支持 `[data-theme="dark" | "light"]`。
- `.shell.focus`（人工复核专注模式）自己把 `--nav-w` 置 0 并隐藏侧栏。
- 抽屉的实际过渡曲线是 `cubic-bezier(.22, 1, .36, 1)`，`docs/DESIGN_SYSTEM.md` 写的是 `.16, 1, .3, 1`；动效变量取实际值，终检时把文档改正。
- `_serve_static` 托管整个 `web_demo/static` 目录，桌面壳也是从这个本地服务加载审计台，所以新增静态脚本不需要改打包。

---

## Wave 1：容器底座

### 改动文件
- 新增 `web_demo/static/ui-core.js`：浏览器和 Node 都能加载的纯逻辑模块，浏览器里挂到 `window.AgentLensUI`。导出：
  - `ICONS` 与 `icon(name, { size = 16, cls = "" })`：Lucide 的 24 网格路径字典，`x`、`maximize-2`、`minimize-2`、`chevron-up/down/left/right`、`plus`、`refresh-cw`、`search`、`sliders-horizontal`、`settings`、`sparkles`、`check-circle-2`、`alert-triangle`、`x-circle`、`info`、`external-link`、`copy`、`trash-2`、`history`；
  - `NotifyQueue`：通知栈的队列逻辑（最多 3 条可见、先进先出、悬停暂停、每条自己的停留时长），不碰 DOM，由调用方喂定时器；
  - `toastTone(message)`：按文案判定 `fail` / `warn` / `info`（含「失败、错误、无法、未找到、异常」判 `fail`；含「警告、稍后、降级」判 `warn`），调用方显式传 `tone` 时以调用方为准；
  - `nextEscape(state)`：输入各层是否打开，返回本轮 Esc 该关的那一层（账号菜单或标题栏菜单 → 弹窗 → 移动端导航 → 抽屉的铺满态 → 抽屉或助手 → 专注模式 → 无）；
  - `redirectLegacy(parts, q)`：`policies?tab=webhooks` → `settings?tab=notifications`，`policies?tab=tokens` → `settings?tab=integrations&sec=tokens`，`users` → `settings?tab=members`（保留其余参数）；Wave 2 接入 `onRoute()`，与已有的 `redirectLegacyDefects()` 并列；
  - `DrawerState`：抽屉状态机（`mode: url | action`、`size: sm | md | lg`、`isFull`、`dirty`），`canClose()` 在 `dirty` 时返回 `false` 并标记「待确认」。
- 修改 `web_demo/static/index.html`：
  - `app.js` 之前引入 `ui-core.js`；
  - `#toast` 与 `#jobDock` 换成一个 `<div class="notify-stack" id="notifyStack" aria-live="polite">`，内部保留 `#jobDock`（任务胶囊）与新的 `#toastList` 两个子容器，`renderJobDock()` 继续用 `#jobDock`；
  - `<head>` 里加一段极短的内联脚本，读取 `localStorage` 的 `al.theme` 并设 `data-theme`（Wave 2 的主题开关用，提前放好避免首屏闪色）。
- 修改 `web_demo/static/app.css`：
  - `:root` 增加动效变量：`--ease-out: cubic-bezier(.22, 1, .36, 1)`、`--dur-fast: 120ms`、`--dur-base: 160ms`、`--dur-drawer: 180ms`；现有规则里的同值写法逐步改用变量；
  - 新增 `.icon-btn`、`.switch`（从 `.notif-switch` 提炼，后者改为别名）、`.page-tabs`；
  - `.modal` 增加三档：`.modal.sm { width: 420px }`、`.modal.md { width: 540px }`、`.modal.lg { width: 680px }`，`.wide` / `.xl` 作为别名保留一版；
  - `.drawer` 增加三档 `.drawer.sm / .md / .lg`（`440 / 680 / 960px`，都带 `max-width: calc(100vw - var(--nav-w, 196px))`）、`.drawer.is-full { width: calc(100vw - var(--nav-w, 196px)) }`；宽度切换不做过渡（设计系统禁止对 `width` 做动画），用一次 160ms 的透明度过渡代替；
  - `.dr-head` 的动作区固定顺序 `[↑ ↓ 计数] [铺满 / 还原] [关闭]`，统一用 `.icon-btn`；
  - 新增 `.notify-stack`（右下角，`z-index: var(--z-toast)`）、`.toast-item` 及四种 `tone`；旧的 `.toast` 规则删除；
  - `.nav-target.is-global`（只读柔和态 + 「全平台」胶囊）。
- 修改 `web_demo/static/app.js`：
  - `toast(message, opts)`：改走 `AgentLensUI.NotifyQueue`，字符串调用方全部不用改；`toastAction(html, duration)` 变成栈里一条带操作区的通知，6 处调用不用改；
  - `openModal(html, { size, wide, xl, onCancel })`：`xl → lg`、`wide → md`、默认 `md`；渲染后若存在 `.modal-head` 且没有 `data-no-close`，自动在右上角补一个 `x` 关闭键（`cmdk` 没有头，天然跳过）；`confirmModal()`、`agentDeleteModal()`、`probeQuarantineModal()` 与 `pCases` 里删子集的确认框这 4 处改传 `size: "sm"`；`newRunModal()`、`quickGuideModal()`、`cmdk()`、`probeInstallGuideModal()` 这 4 处改传 `size: "lg"`；
  - 新增抽屉控制器 `Drawer`（包住现有的 `#drawer`）：`open({ mode, size, title, subtitle, badges, body, foot, dirtyCheck, onClose, cursor })`、`close({ force })`、`toggleFull()`、`isOpen()`、`mode()`。`syncPeek()` 改为：有 `peek` 时以 `mode: "url"` 打开并渲染 Trace；没有 `peek` 时**只在当前是 URL 驱动时才关**，动作驱动型抽屉原样保留。`#scrim` 的点击同样只关 URL 驱动的抽屉；
  - `renderTrace()` 的头部动作区改成统一顺序，`↑ ↓` 保留原有 `data-nav` 行为，新增「铺满 / 还原」按钮与图标化的关闭键；`renderTrace` 被 `pCompare`、专注复核内嵌使用时的 `embedded` 分支不变；
  - `applyNavCollapsed()` 里把 `--nav-w` 同步写到 `document.documentElement`，让固定定位的抽屉和助手面板跟着折叠；移动端断点同样同步为 `0px`；
  - 全局键盘处理改用 `AgentLensUI.nextEscape(...)`：Esc 先过栈再考虑输入框焦点；抽屉处于铺满态时第一次 Esc 只退回普通宽度；动作驱动型抽屉 `canClose()` 为假时弹 `confirmModal`「放弃未保存修改？」；
  - `Assistant.open()` 与 `Drawer.open()` 互斥：互相打开前先关对方，对方有未保存修改时先确认；
  - `onRoute()`：`isPlatformPage` 补上 `matrix`、`devices`，对 `#navTargetWrap` 切换 `.is-global` 并把提示文案设为「当前页面展示全平台数据」。

### 测试
`tests/web/unit/`：
- `icons.test.mjs`：每个用到的图标名都存在；输出是带 `viewBox="0 0 24 24"`、`stroke="currentColor"` 的 SVG 字符串；`cls` 会被转义。
- `notify-queue.test.mjs`：第 4 条进来时最早一条被移出；每条按自己的时长过期；悬停期间不推进；关闭键只移除自己。
- `toast-tone.test.mjs`：「读取设置失败：…」判 `fail`，「已复制到剪贴板」判 `info`，显式 `tone` 优先。
- `escape-stack.test.mjs`：六层的先后顺序；同时开着弹窗和抽屉时只关弹窗；铺满态先退回；输入框内同样返回动作。
- `legacy-redirects.test.mjs`：三条映射及其余参数保留；非目标路径返回 `null`。
- `drawer-state.test.mjs`：`dirty` 时 `canClose()` 为假；`force` 可关；`toggleFull` 往返。

`tests/web/smoke.mjs` Wave 1 检查组：
- 每个弹窗右上角都有关闭键；`confirmModal` 宽 420、`newRunModal` 宽 680；
- 连续触发 4 条提示，栈里始终最多 3 条，且互不覆盖；
- 打开一条 Trace：按一次 Esc 抽屉还在、只是退出铺满（先点铺满），再按一次关闭；
- 在抽屉内的输入框里按 Esc 能关闭抽屉；
- 切到 `#/alerts`、`#/loop-cockpit`、`#/policies`、`#/chats`、`#/matrix`、`#/devices`，被测对象切换器显示「全平台」且不可改；回到 `#/overview` 恢复可改；
- 折叠侧栏后抽屉左边缘跟着移动；
- 全程控制台无未捕获异常。

### 阶段验证
```bash
node --check web_demo/static/ui-core.js && node --check web_demo/static/app.js && tests/web/run.sh
```
手工验收（隔离实例，管理员与只读用户各登录一次）：1440 与 1280 两个宽度下弹窗、抽屉、通知栈不互相遮挡；`prefers-reduced-motion` 下没有位移动画；桌面端标题栏（`body.is-desktop`）下所有弹层顶边让出 34px。

建议提交点：`test(web): 新增前端隔离实例、无头浏览器冒烟与 Node 单测脚手架`、`feat(web): 新增四类容器底座的纯逻辑模块与单测`、`feat(web): 弹窗三档、右下角通知栈、抽屉铺满与全局 Esc 栈`。

---

## Wave 2：设置中心与策略瘦身

### 改动文件
- 修改 `web_demo/static/app.js`：
  - 新增 `pSettings(view, parts, q, isStale)`：标准 `.page-head`（`<h1>设置</h1>`）+ 左侧 200px 分组导航 + 右侧内容区；非管理员只给 `account`，访问别的分组时 `replaceState` 回落。六个分组各一个渲染函数，数据加载沿用现有接口：
    - `settingsGeneral()`：承接 `settingsModal()` 的 `general` 分支（`renderModelSection`、`bindModelSection`、`captureDraft`、`/api/settings` 保存）。运行模式独立为首张即时生效卡片；「复用裁判模型」开关按设计文档 5.3 的规则实现：状态由 `/api/settings` 返回的助手配置是否完整推导，已单独配置时拨到「复用」先确认，保存时用现有 `clear_key` 清空；
    - `settingsAgents()`：承接 `agents` 分支的列表卡片；「新增 / 编辑」改为 `Drawer.open({ mode: "action", size: "md", dirtyCheck })`，`agentFormModal()` 的表单代码搬进抽屉正文；「删除」保留 `agentDeleteModal()`；
    - `settingsIntegrations()`：承接 `mcp` 分支（实时采集 + MCP）与 `pPolicies()` 的 `tokens` 分支（`probeTokenCreateModal()`、`probeTokenSecretModal()` 原样保留）；`sec=tokens` 时滚动到探测器区块；顶部留「查看终端设备看板」入口；
    - `settingsNotifications()`：承接 `pPolicies()` 的 `webhooks` 分支（`webhookModal()` 与 `.notif-switch`）；
    - `settingsMembers()`：承接 `pUsers()` 全部内容（待审核申请、重置密码申请、角色下拉、启停），`resetPasswordModal()` 原样保留；
    - `settingsAccount()`：身份信息、主题三选一（写 `data-theme` 与 `al.theme`）、修改密码表单卡片（承接 `changePasswordModal()` 的字段，`mustChange` 场景仍弹窗）、恢复码卡片（承接 `recoveryCodeModal()` 与 `showRecoveryCodeModal()`，改成同一张卡片里「确认重新生成 → 展示一次性密钥」两步，不再原地替换弹窗）；
  - 新增 `openSettings(tab = "general", { focus, from } = {})` 替代 `settingsModal()`：先 `closeModal()`，若助手面板开着就记下返回位置并收起，再切 hash；`settingsGeneral()` 保存成功后若有返回位置且来自助手，回到原页面并重新打开助手。全部 15 处 `settingsModal(` 调用改址；删除 `settingsModal()` 与 `agentFormModal()`；
  - `onRoute()`：接入 `AgentLensUI.redirectLegacy()`；`render` 映射加 `settings`；`navKey` 把 `users` 并到 `settings`；
  - `pPolicies()`：只留 `policies` 分支，删除顶部三个分段按钮与 `webhooks` / `tokens` 分支代码；表格行改为「`.switch` 启停、模式一键切换、编辑、历史、删除」；`policyEditorModal()` 改为 `md` 抽屉（提案模式一并进去），`policyVersionsModal()` 改为 `sm` 抽屉；
  - 账号菜单：`pwdBtn`、`recoveryBtn` 与成员管理入口换成一条「个人与安全」链接；
  - `cmdk()` 的 `pages`、`quickGuideModal()`、`Assistant.ROUTE_LABEL` 补 `设置`，去掉 `成员管理`。
- 修改 `web_demo/static/index.html`：`#settingsBtn` 由 `<button>` 改为 `<a href="#/settings" data-nav="settings">`（对全部角色显示）；账号上弹菜单瘦身为「个人与安全 + 退出登录」；`#navUsers` 删除。
- 修改 `web_demo/static/app.css`：`.settings-layout`（双栏，`< 860px` 转顶部横向 `.page-tabs`）、`.set-card`；被测智能体页那组 `.btn.primary` 改为描边按钮；策略表行内操作样式。

### 测试
- `legacy-redirects.test.mjs` 已覆盖映射；补一条「`#/users?status=pending` 保留 `status`」。
- `smoke.mjs` Wave 2 检查组：
  - 三个旧地址各打开一次，地址栏换成新地址且分组正确；非管理员访问 `#/settings?tab=members` 回落到 `account`；
  - 六个分组逐个点开，每屏实心蓝主按钮不超过 1 个；
  - 被测智能体「新增」从右侧滑出，点遮罩不关、按 Esc 弹出「放弃未保存修改？」，确认后才关；
  - 策略「编辑」「历史」是抽屉不是弹窗；`策略与场景` 页顶部分段按钮消失；
  - 助手面板里点「去配置助手模型」进入设置、保存后回到原页面且助手重新打开（这一步不实际保存，只验证跳转与收起）；
  - 控制台无未捕获异常，`settingsModal`、`agentFormModal` 在源码中已无定义与调用。

### 阶段验证
```bash
node --check web_demo/static/app.js && tests/web/run.sh
grep -c "settingsModal\|agentFormModal" web_demo/static/app.js     # 应为 0
```
手工验收（隔离实例）：管理员过一遍六个分组；只读用户登录后侧栏有「设置」、进去只有「个人与安全」；主题三选一刷新后保持；1280 宽窗口下设置页左栏转成顶部标签。

建议提交点：`feat(web): 新增 #/settings 设置中心并迁入通知渠道、探测器 Token 与成员管理`、`refactor(web): 删除设置弹窗与智能体表单弹窗，改为抽屉`、`refactor(web): 策略与场景只保留策略管理，编辑与历史改为抽屉`。

---

## Wave 3：旧页面骨架对齐

### 改动文件
- 修改 `web_demo/static/app.js`：
  - 新增 `pageTabs(items, active)` 辅助函数，产出 `.page-tabs`；`pRuns()`、`pTraces()`、`pMatrix()`、`pChats()` 的页头统一为父标题「评测记录」+ 四个 `.page-tabs`（运行历史 / 追踪检索 / 跨智能体矩阵 / 线上对话）；`pRunDetail()`、`pCompare()`、`pChatDetail()` 作为二级页显示各自标题与「评测记录 / …」面包屑；
  - `pCases()`：页头右侧改为 `[导入 YAML] [立即体检] [+ 新增用例]`，删掉页头重复的「+ 新建子用例集」；`.toolbar` 改 `.filters`；`caseEditorModal()` 与 `importCasesModal()` 改为 `md` 抽屉（带 `dirtyCheck`）；
  - `pMatrix()`：删除 `openCellModal`，单元格点击改为 `setQuery({ peek })` 直开 Trace 抽屉；
  - `pRunDetail()`：四条 `.refusal-bar` 合成一条紧凑汇总栏（左段四态胶囊可点选过滤，右段线上暴露 / 拒绝归因 / 蓝方回放的计数与重扫按钮，无数据的模块不显示）；`renderExposureTopBar()` 的逻辑保留，只换承载位置；
  - `pAnnotate()` / `pFocus()`：专注模式不再隐藏侧栏，`.shell.focus` 只保留主工作区内的双栏布局，头部加「退出专注返回列表」；
  - `pDevices()`：页头、`.kpis`、`.filters`、行内按钮按统一骨架对齐（功能不动）；`probeInstallGuideModal()` 用 `lg`，`probeQuarantineModal()` 用 `sm`；
  - 23 处 `.seg` 按设计文档 5.4 的两条规则逐处归类：切换子视图的改 `.page-tabs`，筛选状态的保留 `.seg`。
- 修改 `web_demo/static/app.css`：`.kpis` 吸收 `.ck-kpis`（后者保留为别名）；删除 `.toolbar`、`.suite-tabs`、`.dr-mode-tabs` 中重复的样式；`.shell.focus` 去掉隐藏侧栏与 `--nav-w: 0px`；`.refusal-bar` 的堆叠样式换成单条汇总栏。

### 测试
- `smoke.mjs` Wave 3 检查组：
  - `#/runs`、`#/traces`、`#/matrix`、`#/chats` 四个地址的 `<h1>` 都是「评测记录」；
  - 横向矩阵点单元格打开的是右侧抽屉而不是居中弹窗；
  - 单次运行详情表格上方最多一条汇总栏，四态胶囊可点且过滤生效；
  - 用例集页头最右是唯一的实心蓝按钮；「新增用例」是抽屉；
  - 专注模式下侧栏仍可见，点「退出专注」回到列表；
  - 终端看板页每屏不超过 1 个实心蓝按钮；
  - 控制台无未捕获异常。

### 阶段验证
```bash
node --check web_demo/static/app.js && tests/web/run.sh
```
手工验收（隔离实例）：1440 与 1280 两个宽度过一遍用例集、评测记录、运行详情、横向矩阵、人工复核、终端看板。

建议提交点：`feat(web): 评测记录统一父标题与页级标签，矩阵单元格直开 Trace 抽屉`、`refactor(web): 用例编辑与导入改为抽屉，用例集页头收敛`、`feat(web): 运行详情四条状态栏合为一条汇总栏`、`feat(web): 专注模式保留侧栏并对齐终端看板页骨架`。

---

## Wave 4：告警、驾驶舱降噪与终检

### 改动文件
- 修改 `web_demo/static/app.js`：
  - `pAlerts()`：顶部封禁提示收成单条可展开横条；会话卡片头部只留「最高严重度、会话 ID、待处置计数、封禁标记」；`openAlertRawModal()` 改为 `md` 抽屉；逐条视图的关联 Trace 新增 `alertTraceHref(alert)`：按会话拉 `/api/chats/<session_id>`、用 `trace_id` 反查出 `peek`，查得到才渲染入口，查不到保留现有整段会话链接；
  - `pLoopCockpit()`：页头只留「刷新」与随子页变化的唯一主操作；一级切换改 `.page-tabs` 并按设计文档改名；二级分类挪到 `.filters` 左侧 `.seg`；`ck-rt-split` 两处拆成「统一战报列表 + `lg` 抽屉」，`?suite_run=` 与 `?episode=` 两个深链、任务完成通知与任务胶囊里的跳转一并映射；`ckOpenOutlineModal()` 改为 `md` 抽屉；
  - 新三页的静态 `style="..."` 逐处改为语义类；`font-size: 10px` 等越界字号改用 `--fs-xs`；紫 / 青 / 橙分类色改中性灰阶 `.badge`，分布条改单一透镜蓝透明度梯度；`.ck-stacked-seg` 的 `transition: width` 改 `transform: scaleX(var(--p))`。
- 修改 `web_demo/static/app.css`：`.ck-*` 中对应的彩色变量与 10px 字号清理；`.badge` 的中性变体；`.refusal-bar` 之外的左色条堆叠规则删除。
- 新增 `docs/ui-review/README.md` 及两份清单：从 `pbakaus/impeccable` 与 `emilkowalski/skills` 取固定提交号的规则清单（记录提交号），整理成本仓库的验收清单；与设计系统冲突处以设计系统为准。
- 修改 `docs/DESIGN_SYSTEM.md`：补「四类容器」与「设置中心」两小节、动效变量名；把第 6 节的抽屉曲线改正为实际值 `.22, 1, .36, 1`；补 `.page-head` / `.page-tabs` / `.filters` / `.kpis` 页面四件套。
- 修改 `README.md`：入口说明里的「成员管理」「通知渠道」「探测器 Token」指向新位置。

### 测试
- `smoke.mjs` Wave 4 检查组：
  - 告警中心「敏感原文」是抽屉；能反查到对话的告警有「查看 Trace」入口，点击打开 Trace 抽屉；
  - 驾驶舱六个一级标签可切换；红蓝对抗里点一条套题运行和一条单场战报都在同一抽屉里打开，`↑/↓` 不跨类；`?suite_run=` 与 `?episode=` 两个深链直接打开抽屉；
  - 「从大纲生成套题」是抽屉；
  - 脚本检查：`pAlerts`、`pLoopCockpit`、`pPolicies` 三个函数体内 `style="` 的出现次数为 0（动态 `style="--p:…"` 形式除外）；`app.css` 中没有小于 `11px` 的 `font-size`；`app.css` 中没有对 `width` / `height` / `top` / `left` 的 `transition`。

### 阶段验证
```bash
node --check web_demo/static/app.js && tests/web/run.sh
.venv/bin/python - <<'PY'
import re, pathlib
js = pathlib.Path("web_demo/static/app.js").read_text()
css = pathlib.Path("web_demo/static/app.css").read_text()
# 三处函数体内的静态内联样式（见设计文档反目标）
print("static inline styles:", len(re.findall(r' style="(?!--)[^"]*"', js)))
print("font-size < 11px:", re.findall(r"font-size:\s*(\d(?:\.\d+)?)px", css))
print("layout transitions:", re.findall(r"transition:[^;]*(?:width|height|top|left)[^;]*;", css))
PY
```
最后按两份清单逐页走查，并在隔离副本上重跑一次全量 Python 套件，与基线数字比对。

手工验收（隔离实例，1440 与 1280 两个宽度，浅色与暗色各一遍）：告警中心、闭环驾驶舱、策略与场景不再出现紫 / 青 / 橙装饰色；抽屉、弹窗、通知栈在暗色下对比度正常；`prefers-reduced-motion` 下无位移动画。

建议提交点：`feat(web): 告警敏感原文与关联 Trace 改为抽屉，会话卡片降噪`、`refactor(web): 驾驶舱标签扁平化、去彩虹色，红蓝战报改列表加抽屉`、`docs(design): 补充四类容器、设置中心与页面骨架规范`、`test(web): 全站终检清单与静态样式检查`。

---

## 交付记录（每个波次完成后填写）

| 波次 | 状态 | 冒烟检查 | Node 单测 | Python 套件 | 备注 |
|---|---|---|---|---|---|
| Wave 0 | 已完成 | `base` 24 / 24 通过 | — | 基线：557 项（2 处缺 `recordings/` 已知预期失败，1 跳过） | 前端三文件已备份至 `/tmp/agentlens-ui-baseline/20261226-113647`；修复 `run.sh` 空数组兼容 |
| Wave 1 | 已完成 | `base` 24/24，`wave1` 4/4 通过 | 10 / 10 通过 | — | `ui-core.js`、三档 Modal、三档 Drawer+工作区铺满、右下角 `#notifyStack`、六层 Esc 栈、全平台作用域指示 |
| Wave 2 | 已完成 | `base` 24/24，`wave1` 4/4，`wave2` 6/6 通过 | 10 / 10 通过 | — | `#/settings` 六个分组、`#/policies?tab=webhooks` / `?tab=tokens` / `#/users` 三个旧地址重定向、`settingsModal` / `agentFormModal` / `pUsers` 等已删除；冒烟 `settle()` 的竞态已修（曾把「加载中…」误判为稳定） |
| Wave 3 | 已完成 | `base` 24/24，`wave1` 4/4，`wave2` 6/6，`wave3` 9/9 通过（合计 43） | 10 / 10 通过 | — | 评测记录四子视图共用父标题与 `.page-tabs`；运行详情四条状态栏并为 `.run-summary`；矩阵单元格直开 Trace 抽屉（`openCellModal` 已删）；用例编辑 / 导入改 `md` 抽屉（`caseEditorDrawer` / `importCasesDrawer`）；用例集页头与筛选栏收敛；专注模式保留侧栏；终端看板时间范围移入筛选栏；`.ck-kpis` 并入 `.kpis`；Trace 抽屉内 `.tabs` / `.dr-mode-tabs` 改用 `.seg`；Wave 3 前基线备份在 `/tmp/agentlens-ui-baseline/20261226-155240-pre-wave3` |
| Wave 4 | 已完成（未提交） | `base` 24/24，`wave1` 4/4，`wave2` 6/6，`wave3` 9/9，`wave4` 12/12 通过（合计 55） | 10 / 10 通过 | 557 项，2 失败均为基线已知（`test_historical_quarantine…`、`test_onegzus_fallback_selftest`），1 跳过 | 告警中心：封禁横条收成可展开单条、会话卡片降噪、「查看原文」改 `md` 抽屉、按会话反查 `trace_id` 给出「查看 Trace」；驾驶舱：一级切换改 `.page-tabs`（总览 / 分歧仲裁 / 体检发现 / 闭环记录 / 规则样本库 / 红蓝对抗，`tab=overview` 可省 / `arbitrations` / `eval` / `loops` / `kb` / `redteam`），红蓝战报并成统一列表 + `lg` 抽屉（`?suite_run=` / `?episode=` 深链，↑/↓ 不跨类），「从大纲生成套题」改 `md` 抽屉，行内「批准 / 自动生成」降为描边按钮，分布条改单蓝透明度梯度 + `transform`；三个函数体内静态内联样式 85 处清零（Wave 4 前基线备份在 `/tmp/agentlens-ui-baseline/20261226-165643-pre-wave4b`）。文档：`docs/ui-review/` 三份标尺文件（Impeccable @ `db524262`、Emil @ `82d613b2`）、`docs/DESIGN_SYSTEM.md` 补四类容器 / 页面四件套 / 设置中心 / 动效令牌并改正抽屉曲线、`README.md` 指向 `#/settings`。**未验证**：终端看板进度条改 `scaleX` 后的实渲染（隔离实例 0 台设备）、分歧仲裁的分类徽章与 `.ck-replay-trace`（实例 0 条）、多段分布条接缝（实例单段）、大纲抽屉改过内容后的脏检查、真实按键 Esc；**待定**：告警 toast「已入库加权资源库」与 ⌘K / 面包屑的「策略闭环」是否随标签改名 |
