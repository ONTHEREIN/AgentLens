# AgentLens 设计系统 · Prism Diagnostic System

<p align="center">
  <img src="images/brand/banner-social.svg" alt="AgentLens — 智能体分层归因体检平台 · 深亦可测" width="100%" />
</p>

> **深亦可测** — 以「棱镜分光（Prism Lens）」图标为视觉基点，统一 AgentLens 在 **跨平台桌面端、Web 审计台、离线 HTML 报告、CLI 终端与对外传播物料** 上的品牌语言、设计 Token 与交互规范。

---

## 1. 品牌基点：从「棱镜分光」到设计体系

AgentLens 的全部视觉决策都从主图标 [agentlens-icon.svg](images/agentlens-icon.svg) 的几何与光学隐喻推导而来：

1. **单光入射 → 三束折射（核心隐喻）**
   传统测试只给出单一的 `pass / fail` 信号（左侧单束白光）；经过 `A` 形光学棱镜折射后，黑盒执行被拆解为可追溯的 `span` 链路与 **L0–L6 七层归因**（右侧三道分层光束），其中主光束以 **透镜蓝 `#3b82f6`** 直指根因。
2. **三条设计公理**
   - **暗场为台（Dark-Field Bench）**：低干扰中性灰阶构成精密诊断台，让数据、Trace 链路与异常结论浮现到前景，而不是让界面装饰抢戏。
   - **单蓝为光（Single Lens Light）**：整套界面只允许 **透镜蓝** 作为唯一品牌强调色与热力图基色，绝不使用多色渐变或彩虹色块。
   - **语义不滥用（Strict Verdict Semantics）**：绿（通过）、红（失败）、琥珀（告警/分歧）严格保留给判定与门禁语义，绝不用于装饰性图标或普通按钮。

---

## 2. 品牌资产矩阵（Brand Assets）

所有矢量资产均以 `64×64` 网格与 `rx="14"` 连续圆角为几何母版，按使用场景收敛为以下 11 个标准交付件：

| 类别 | 文件 | 适用场景 |
|---|---|---|
| **标准主标（暗场）** | [docs/images/agentlens-icon.svg](images/agentlens-icon.svg) / [web_demo/static/icon.svg](../web_demo/static/icon.svg) | 深色审计台侧栏 `.logo-mark`、登录页、暗色 PPT、应用图标母版 |
| **标准主标（浅色）** | [docs/images/agentlens-icon-light.svg](images/agentlens-icon-light.svg) / [web_demo/static/icon-light.svg](../web_demo/static/icon-light.svg) | 白底技术文档、浅色 PPT、浅色报告页眉 |
| **高清渲染图（1024px）** | [docs/images/agentlens-icon.png](images/agentlens-icon.png) | 比赛展示、桌面安装包打包源、高分屏宣传物料 |
| **极小尺寸 Favicon** | [docs/images/brand/favicon-16.svg](images/brand/favicon-16.svg) / [web_demo/static/favicon.svg](../web_demo/static/favicon.svg) | `16px / 20px` 浏览器标签页与书签栏（加粗描边、去弱渐变防糊） |
| **无底透明图形标** | [mark-dark.svg](images/brand/mark-dark.svg) · [mark-light.svg](images/brand/mark-light.svg) | 叠加在讲解视频片头/片尾、深浅海报、无框导航栏 |
| **纯单色反白 / 印刷版** | [mono-dark.svg](images/brand/mono-dark.svg) · [mono-light.svg](images/brand/mono-light.svg) | 黑白论文、比赛申报书 PDF、水印、CLI/Badge（仅靠线宽分主次） |
| **圆形头像版** | [avatar-round.svg](images/brand/avatar-round.svg) | GitHub / B站 / 飞书机器人圆形裁切头像（85% 居中缩放留足安全区） |
| **横版组合字标** | [wordmark-dark.svg](images/brand/wordmark-dark.svg) · [wordmark-light.svg](images/brand/wordmark-light.svg) | 文档页眉、PPT 封面与收尾页（`Agent` 600 字重 + `Lens` 500 字重透镜蓝） |
| **1280×640 宽幅封面** | [banner-social.svg](images/brand/banner-social.svg) | GitHub Social Preview、README 头图、比赛总览封面 |

### 标志使用规范
- **最小尺寸**：标准主标不小于 `20px`；低于 `20px`（如 `16px` 浏览器标签页）必须切换为 `favicon-16.svg`。
- **安全留白**：组合字标与透明标四周至少保留相当于图标高度 `25%` 的净空。
- **禁止行为**：禁止非等比拉伸、禁止将三道光束改为彩虹多色、禁止在复杂背景图上叠加低对比度单色标、禁止给标志额外添加高饱和霓虹外发光。

---

## 3. 色彩体系（Color Tokens）

色彩直接映射自棱镜图标材质，并与 [web_demo/static/app.css](../web_demo/static/app.css) 的 CSS 变量保持 1:1 同步，满足 **WCAG AA** 文本对比度基线。

### 3.1 中性表面与边框（Neutral Surfaces）

| Token | 暗场主主题（Dark） | 浅色工作台（Light） | 用途 |
|---|---|---|---|
| `--bg` | `#0b0b0d` | `#fcfcfd` | 主画布底色 |
| `--bg-subtle` | `#111114` | `#f8f8fa` | 侧边栏、卡片次级底面 |
| `--bg-muted` | `#18181c` | `#f2f2f5` | 选中态、代码块、输入框底面 |
| `--bg-hover` | `#1d1d22` | `#f2f2f5` | 列表行与菜单悬停态 |
| `--border` | `#252529` | `#e4e4e7` | 默认细边框、分割线 |
| `--border-strong` | `#3a3a42` | `#d0d0d6` | 交互控件描边、强调面板边框 |

### 3.2 前景文字阶梯（Foreground）

| Token | 暗场主主题（Dark） | 浅色工作台（Light） | 用途 |
|---|---|---|---|
| `--fg` | `#f4f4f6` | `#18181b` | 主标题、核心 KPI 数字、正文 |
| `--fg-muted` | `#a1a1aa` | `#52525b` | 次级说明、表格辅助列、副标题 |
| `--fg-subtle` | `#787882` | `#71717a` | 时间戳、占位符、图标默认态 |

### 3.3 主角光与严格语义色（Lens Blue & Verdict）

| Token | 暗场主主题（Dark） | 浅色工作台（Light） | 严格使用范围 |
|---|---|---|---|
| `--accent` | `#3b82f6` | `#2563eb` | 唯一主按钮、当前聚焦节点、主光束强调、热力图基色 |
| `--accent-soft` | `#172036` | `#eff4ff` | 聚焦态浅底、选中徽章背景 |
| `--heat` | `59, 130, 246` | `37, 99, 235` | 维度 × 根因热力图单色相透明度梯度 |
| `--pass` / `--pass-soft` | `#4ade80` / `#0f2418` | `#15803d` / `#ecfdf3` | 仅用于 `PASS`、达标门禁、正向收益 |
| `--fail` / `--fail-soft` | `#f87171` / `#2a1414` | `#dc2626` / `#fef2f2` | 仅用于 `FAIL`、未达标拦截、阻断缺陷 |
| `--warn` / `--warn-soft` | `#fbbf24` / `#2a2110` | `#b45309` / `#fffbeb` | 仅用于双轨分歧、降级标注（`degraded`）、待复核提示 |

---

## 4. 排版、圆角与图层刻度（Typography & Scale）

### 4.1 字体栈
- **界面无衬线（`--font`）**：`-apple-system, BlinkMacSystemFont, "PingFang SC", "Segoe UI", "Microsoft YaHei", sans-serif`
- **诊断等宽（`--mono`）**：`ui-monospace, "SF Mono", Menlo, Consolas, monospace`（用于 `run_id`、Trace Span、JSON 参数、`L0–L6` 层级编号与耗时指标）
- **排版细节**：
  - 所有表格数值、得分、延迟、百分比强制开启 `font-variant-numeric: tabular-nums`；
  - 标题使用 `text-wrap: balance`，长段说明使用 `text-wrap: pretty`，杜绝孤字折行。

### 4.2 6 级固定字号刻度

| Token | 尺寸 | 用途 |
|---|---|---|
| `--fs-xs` | `11px` | 快捷键 `<kbd>`、计数徽标、辅助角标 |
| `--fs-sm` | `12px` | 等宽代码、表格次要列、筛选控件、页眉眉标 |
| `--fs-base` | `13px` | 正文、导航项、常规表格单元格（工作台基准字号） |
| `--fs-md` | `15px` | 卡片分组标题、抽屉标题 |
| `--fs-lg` | `19px` | 页面主标题 `<h1>` |
| `--fs-kpi` | `28px` | 概览核心可靠性分与关键指标数字 |

### 4.3 4 级圆角刻度（呼应棱镜容器 `14/64` 几何比例）
- `--radius-sm: 4px` — 小标签、`<kbd>`、热力图色块
- `--radius: 6px` — 按钮、输入框、下拉框、侧栏导航项
- `--radius-lg: 10px` — 数据卡片、弹窗、抽屉面板
- `--radius-pill: 999px` — 状态胶囊、模式指示灯、筛选 Chip

### 4.4 统一 `z-index` 图层刻度
`--z-sticky (2)` → `--z-scrim (20)` → `--z-mobile-bar (25)` → `--z-drawer (30)` → `--z-mobile-nav (35)` → `--z-auth (40)` → `--z-dock (45)` → `--z-popover (48)` → `--z-modal (50)` → `--z-toast (60)` → `--z-splash (80)` → `--z-titlebar (90)` → `--z-titlebar-menu (95)`。禁止在业务样式中写魔法数字 `z-index`。

---

## 5. 核心组件与界面约束（Components & Guardrails）

1. **单主操作预算**：同一视口内最多允许 **1 个实心透镜蓝主按钮**；次要操作一律使用中性描边按钮或幽灵按钮。禁止多个 `border-left: 3px` 提示横幅上下堆叠。
2. **L0–L6 归因徽章**：使用等宽层号 + 直白中文环节说明并列呈现（如 `L4 结果解读`），避免只展示裸代码；热力图统一用 `rgba(var(--heat), alpha)` 单色相表达密度，避免五颜六色干扰判断。
3. **全局 Trace 抽屉**：所有页面共享右侧同一抽屉查看完整思考—行动链路与双轨判定，宽度为 `min(960px, calc(100vw - 196px))`（折叠态与窄屏自动对齐），避免与侧边栏之间留出尴尬窄缝。
4. **直白文案原则**：界面面向一线工程与测试人员，优先使用直白中文——「人机一致率」（悬停显示 Cohen's $\kappa$ 口径）、「对比达标 / 未达标」、「出错环节变化」、「修复前后对照」。

### 5.1 四类容器底座（Overlay Primitives）

全站只有四类浮层容器。纯逻辑（Esc 栈、通知队列、抽屉状态机、旧地址重定向、Lucide 图标字典）在 [web_demo/static/ui-core.js](../web_demo/static/ui-core.js)（`window.AgentLensUI`，浏览器与 Node 单测共用），DOM 控制器在 `app.js`。**超过 5 个输入项的表单不进弹窗，一律进抽屉。**

| 容器 | 入口 | 规格 | 适用 |
|---|---|---|---|
| 弹窗 Modal | `openModal(html, { size, onCancel })`、`confirmModal({ title, body, confirmText, danger, onConfirm })`、`closeModal({ confirmed })` | 居中，三档 `sm 420px / md 540px / lg 680px`（`wide`、`xl` 为兼容别名）；`scale(.98) → 1` + `160ms`；存在 `.modal-head` 时自动补右上角关闭键 | 确认、危险操作、≤ 5 个输入项的小表单、命令面板 |
| 抽屉 Drawer | `Drawer.open({ mode, size, title, subtitle, badges, body, foot, rawHtml, dirty, dirtyCheck, onClose, cursor, ariaLabel })`、`Drawer.close({ force, silent })`、`Drawer.requestClose()`、`Drawer.toggleFull()` | 右侧滑入，三档 `sm 440px / md 680px / lg 960px`，均受 `max-width: calc(100vw - var(--nav-w))` 约束；头部动作区固定为 `[↑ ↓ 计数] [铺满 / 还原] [关闭]` | 详情查看、编辑表单、多字段录入 |
| 全屏 Workspace | 抽屉头部「铺满工作区」（`.drawer.is-full`，`width: calc(100vw - var(--nav-w))`） | 宽度切换不做过渡，只做一次 `160ms` 透明度过渡；URL 驱动的抽屉记住上次的铺满态 | 长时间对照、宽表格、多轮回放 |
| 轻提示 Toast | `toast(message, { tone, duration })`、`toastAction(html, duration)` | 右下角 `.notify-stack`（`--z-toast`），最多 3 条叠放、先进先出、悬停暂停；`info` 停留 `2600ms`、`fail` 停留 `4200ms`，带操作区的通知自带时长；任务胶囊 `#jobDock` 在同一栈内 | 操作结果、任务进度、可跳转的提示 |

抽屉有两种驱动方式：

| `mode` | 行为 | 关闭 |
|---|---|---|
| `url` | 由地址参数决定开合（`?peek=`、`?suite_run=`、`?episode=` 等），可刷新、可分享、可后退 | 清掉对应参数；遮罩、Esc、「关闭」都走 `onClose` |
| `action`（默认） | 由一次点击打开，不进地址栏 | Esc / 「关闭」；`dirty` 或 `dirtyCheck()` 为真时先弹「放弃未保存修改？」；点遮罩不关 |

Esc 自顶向下逐层剥离（`nextEscape`）：账号或标题栏菜单 → 弹窗 → 移动端导航 → 退出铺满态 → 抽屉 / 助手面板 → 专注模式。抽屉与助手面板互斥，互相打开前先关对方（有未保存修改时先确认）。容器打开时聚焦首个可交互控件，关闭时把焦点还给触发元素。

### 5.2 页面骨架四件套

每个页面自上而下固定四段，新旧页面同构：

| 区块 | 类 | 约束 |
|---|---|---|
| 页头 | `.page-head`（二级页另有 `.crumbs` 面包屑） | `<h1>` + `.meta` 一句说明 + 右侧 `.actions`；**整页只有一个 `.btn.primary`，位于 `.actions` 最右**，其余为描边或幽灵按钮；行内「批准 / 自动生成」这类次级操作不得使用主按钮 |
| 一级标签 | `.page-tabs` | 页内切换子视图；`.n` 为计数徽标，`.page-tabs-add` 为行内「+ 新建」；当前项底部为透镜蓝下划线 |
| 筛选条 | `.filters` | 左侧放 `.seg`（筛选状态，可多组），`.spacer` 之后放搜索、选择器与批量操作。**切换子视图用 `.page-tabs`，表达筛选状态用 `.seg`** |
| 指标卡 | `.kpis`（`.ck-kpis` 为别名，`.k6` 六列） | 4 列等分的一体化卡片（整块描边、格间无缝），数字使用等宽数字 |

其他约定：空态统一 `.empty`（`.roomy` 宽松、`.tight` / `.tight-y` 紧凑）；可展开的说明块用 `<details class="diag-details">`；点击查看详情的表格行加 `tabindex="0"` 并响应 `Enter`；运行详情顶部的多条状态条合并为单条 `.run-summary`。

### 5.3 设置中心

设置是页面而不是弹窗：`#/settings`，`.page-head` + 左侧 `200px` 分组导航（`.settings-nav`）+ 右侧内容区（`.set-card` 卡片）；窗口宽度 `< 860px` 时导航转为顶部横向标签。侧栏入口对所有角色显示。

| 分组 | 地址 | 承接内容 |
|---|---|---|
| 运行与模型 | `#/settings?tab=general` | 运行模式、裁判模型、助手模型 |
| 被测智能体 | `#/settings?tab=agents` | 智能体列表；新增 / 编辑为 `md` 动作抽屉 |
| 外部接入与探针 | `#/settings?tab=integrations` | 实时采集 / MCP、终端探测器 Token（`&sec=tokens` 直达）、终端设备看板入口 |
| 通知渠道 | `#/settings?tab=notifications` | Webhook 管理与测试 |
| 成员管理 | `#/settings?tab=members` | 待审核申请、重置密码申请、角色、启停 |
| 个人与安全 | `#/settings?tab=account` | 身份信息、主题三选一、修改密码、恢复码 |

非管理员只能进入「个人与安全」，访问其他分组时回落。旧地址自动重定向（`redirectLegacy`）：`#/policies?tab=webhooks` → `#/settings?tab=notifications`，`#/policies?tab=tokens` → `#/settings?tab=integrations&sec=tokens`，`#/users` → `#/settings?tab=members`，其余参数保留。

---

## 6. 动效物理（Motion Grammar）

动效性格延续光学仪器的 **「精确、克制、有据」**，严禁果冻回弹与布局属性重排：

- **只驱动合成器属性**：所有过渡仅允许作用于 `transform` 与 `opacity`，禁止对 `width` / `height` / `top` / `left` 做动画。
- **动效令牌**（定义在 `app.css` 的 `:root`，业务样式不得另写时长与曲线）：

  | Token | 值 | 用途 |
  |---|---|---|
  | `--ease-out` | `cubic-bezier(.22, 1, .36, 1)` | 全站唯一标准曲线 |
  | `--dur-fast` | `120ms` | 按钮、表格行悬停与按压 |
  | `--dur-base` | `160ms` | 页面切换、弹窗、淡入 |
  | `--dur-drawer` | `180ms` | 抽屉滑入与归位 |

- **标准组合**：
  - 按钮、表格行悬停与按压：`var(--dur-fast) var(--ease-out)`（不超过 `140ms`）
  - 页面切换（`#view > .page`，`translateY(4px) → 0` 加淡入）与弹窗（`scale(0.98) → 1`）：`var(--dur-base) var(--ease-out)`
  - 抽屉滑入与归位：`transform var(--dur-drawer) var(--ease-out), opacity var(--dur-base) var(--ease-out)`
  - 进度、分布、衰减柱等数值条用 `scaleX / scaleY(var(--p))` 表达；抽屉铺满与还原的宽度切换不做过渡
  - 桌面端双档启动页：首次启动展示棱镜粒子流光汇聚，日常启动切换为精简透镜脉冲环（详见 [双档启动画面设计说明](superpowers/specs/2026-12-24-splash-screen-design.md)）。
- **无障碍退避**：完整覆盖 `@media (prefers-reduced-motion: reduce)`，减弱动态环境下直接关闭位移动画；弹窗与抽屉打开时自动聚焦首个可交互控件，关闭时归还焦点至触发元素。

---

## 7. 跨端落地映射（Multi-Surface Consistency）

| 载体 | 实现位置 | 一致性要点 |
|---|---|---|
| **Web 审计台** | `web_demo/static/`（`index.html`、`ui-core.js`、`app.css`、`icon.svg`、`favicon.svg`） | 零构建原生 CSS Token；双主题自动跟随系统并支持在「个人与安全」手动切换 |
| **跨平台桌面端** | `desktop/`（Tauri v2 + `icons/`） | 无边框一体化标题栏与审计台底色无缝衔接；双档启动页沿用暗场透镜蓝 |
| **离线 HTML 报告** | `agentlens/report.py` | 零外部依赖内联棱镜 SVG 页眉与 Favicon，通过离线自包含测试门禁 |
| **终端 CLI** | `agentlens/render.py` | 使用 Rich 终端树与统一语义色（蓝强调、绿通过、红失败、黄告警） |
| **GitHub / 演示材料** | `docs/images/brand/`、`video/promo/DESIGN-SPEC.md` | 统一使用 `banner-social.svg`、`wordmark-*.svg` 与「暗场诊断台」色板 |
