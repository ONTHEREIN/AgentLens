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

---

## 6. 动效物理（Motion Grammar）

动效性格延续光学仪器的 **「精确、克制、有据」**，严禁果冻回弹与布局属性重排：

- **只驱动合成器属性**：所有过渡仅允许作用于 `transform` 与 `opacity`，禁止对 `width` / `height` / `top` / `left` 做动画。
- **标准时长与曲线**：
  - 按钮、表格行悬停与按压：`≤ 140ms ease-out`
  - 页面切换（`#view > .page`）与弹窗（`scale(0.98) → 1`）：`160ms ease-out`
  - 抽屉滑入与归位：`180ms cubic-bezier(0.16, 1, 0.3, 1)`
  - 桌面端双档启动页：首次启动展示棱镜粒子流光汇聚，日常启动切换为精简透镜脉冲环（详见 [双档启动画面设计说明](superpowers/specs/2026-12-24-splash-screen-design.md)）。
- **无障碍退避**：完整覆盖 `@media (prefers-reduced-motion: reduce)`，减弱动态环境下直接关闭位移动画；弹窗与抽屉打开时自动聚焦首个可交互控件，关闭时归还焦点至触发元素。

---

## 7. 跨端落地映射（Multi-Surface Consistency）

| 载体 | 实现位置 | 一致性要点 |
|---|---|---|
| **Web 审计台** | `web_demo/static/`（`index.html`、`app.css`、`icon.svg`、`favicon.svg`） | 零构建原生 CSS Token；双主题自动跟随系统并支持手动切换 |
| **跨平台桌面端** | `desktop/`（Tauri v2 + `icons/`） | 无边框一体化标题栏与审计台底色无缝衔接；双档启动页沿用暗场透镜蓝 |
| **离线 HTML 报告** | `agentlens/report.py` | 零外部依赖内联棱镜 SVG 页眉与 Favicon，通过离线自包含测试门禁 |
| **终端 CLI** | `agentlens/render.py` | 使用 Rich 终端树与统一语义色（蓝强调、绿通过、红失败、黄告警） |
| **GitHub / 演示材料** | `docs/images/brand/`、`video/promo/DESIGN-SPEC.md` | 统一使用 `banner-social.svg`、`wordmark-*.svg` 与「暗场诊断台」色板 |
