# 设计工程与微交互清单（Emil Kowalski 标尺）

> **来源（固定版本）**：[`emilkowalski/skills`](https://github.com/emilkowalski/skills) @ [`82d613b20ae1ef6e8c1951232d8f8edabf784f95`](https://github.com/emilkowalski/skills/commit/82d613b20ae1ef6e8c1951232d8f8edabf784f95)（2026-12-17T15:15:43Z）。取用日期 2026-12-26。
> 取用文件（均在 `skills/` 下）：[`review-animations/STANDARDS.md`](https://github.com/emilkowalski/skills/blob/82d613b20ae1ef6e8c1951232d8f8edabf784f95/skills/review-animations/STANDARDS.md)、[`animate/SKILL.md`](https://github.com/emilkowalski/skills/blob/82d613b20ae1ef6e8c1951232d8f8edabf784f95/skills/animate/SKILL.md)、[`choreograph/SKILL.md`](https://github.com/emilkowalski/skills/blob/82d613b20ae1ef6e8c1951232d8f8edabf784f95/skills/choreograph/SKILL.md)、[`animation-vocabulary/SKILL.md`](https://github.com/emilkowalski/skills/blob/82d613b20ae1ef6e8c1951232d8f8edabf784f95/skills/animation-vocabulary/SKILL.md)，以及仓库根目录的 [`ui-cheatsheet.md`](https://github.com/emilkowalski/skills/blob/82d613b20ae1ef6e8c1951232d8f8edabf784f95/ui-cheatsheet.md)、[`performance-cheatsheet.md`](https://github.com/emilkowalski/skills/blob/82d613b20ae1ef6e8c1951232d8f8edabf784f95/performance-cheatsheet.md)。
> **冲突规则**：本清单与 [`docs/DESIGN_SYSTEM.md`](../DESIGN_SYSTEM.md) 冲突时以设计系统为准。主要冲突在动效数值，涉及条目已标「⚠ 设计系统为准」并写出本仓库实际值。源规则里依赖 Motion（Framer Motion）、React、`AnimatePresence` 的条目，已改写成与库无关的判定方法；本仓库零构建、无动画库。

## A. 该不该动（来源：STANDARDS「Should it animate?」、animate「1. Should this animate at all?」「2. What is the purpose?」）

- [ ] **E-01** 按使用频率决定动效：一天 100 次以上的操作（键盘快捷键、命令面板开合、J/K 切换抽屉内容）**不加动画**；一天几十次的（hover、列表导航、标签切换）不加或尽量轻；偶尔发生的（弹窗、抽屉、通知）用标准动效；只有罕见或首次的场合才允许装饰性动效。
- [ ] **E-02** 每个动效都说得出目的：反馈（确认听到了操作）、空间连续（东西从哪来、到哪去）、状态可见、避免突变。说不出目的的删掉。
- [ ] **E-03** 审计台里没有「纯装饰」动效：没有循环漂浮、脉冲呼吸（加载指示与启动画面除外）、滚动视差。
- [ ] **E-04** 用最便宜的工具：能用 CSS transition / animation 表达的，不用 JS 逐帧驱动；只在需要动态控制时用 JS。

## B. 时长与缓动（来源：STANDARDS「Easing」「Duration」）

- [ ] **E-05** 进入与退出用 `ease-out`（起手快、显得跟手）；屏幕内 A 到 B 的移动用 `ease-in-out`；hover 与颜色变化用 `ease`；匀速运动（跑马灯、进度推进）用 `linear`。**⚠ 设计系统为准**：本仓库全站只有一条标准曲线 `--ease-out: cubic-bezier(.22, 1, .36, 1)`，进入、退出、hover 一律用它。
- [ ] **E-06** UI 元素上没有 `ease-in`（起手慢、显得迟钝）。源规则建议「刻意的动效用强自定义曲线 `cubic-bezier(0.23, 1, 0.32, 1)` 而不是内置 ease-out」。**⚠ 设计系统为准**：本仓库的对应值是 `cubic-bezier(.22, 1, .36, 1)`。
- [ ] **E-07** 源规则的参考时长：按钮按压 100–160ms；提示与小浮层 125–200ms；下拉与选择器 150–250ms；弹窗与抽屉 200–500ms；没有理由不要超过 300ms。**⚠ 设计系统为准**：本仓库是偏快的一档——`--dur-fast: 120ms`（悬停与按压）、`--dur-base: 160ms`（页面切换、弹窗、淡入）、`--dur-drawer: 180ms`（抽屉）。按压、下拉、弹窗都在源区间内；抽屉 180ms 低于源区间下限，属于有意的取舍（高频工作台要跟手），不改。
- [ ] **E-08** 时长与缓动只从令牌取，业务样式里不另写毫秒数和贝塞尔曲线。
- [ ] **E-09** 按钮按压有反馈：`:active` 时 `transform: scale(0.95–0.98)`；本仓库 `.icon-btn` 为 `scale(.96)`，`.btn` 同理。

## C. 物理感（来源：STANDARDS「Physicality」、animate「4. Pick the properties」）

- [ ] **E-10** 没有 `scale(0)` 入场；入场从 `scale(0.9–0.97)` + `opacity: 0` 开始。本仓库弹窗从 `scale(.98)` 起，比源区间上沿略大（更克制）；**⚠ 设计系统为准**，保持 `.98`。
- [ ] **E-11** 锚定在触发元素上的浮层（下拉、菜单、提示）从触发点生长（`transform-origin` 设在触发处）；弹窗不锚定，保持居中。
- [ ] **E-12** 位移优先用相对自身的百分比（`translateX(100%)`、`translateY(4px)` 一类）而不是写死的像素；抽屉离屏用的是 `translateX(102%)`。
- [ ] **E-13** `scale()` 会连同子元素一起缩放——按压反馈利用这一点；不希望内容变形的地方不用 scale。

## D. 属性与性能（来源：STANDARDS「Performance」、animate「Never Ship」、performance-cheatsheet）

- [ ] **E-14** 只对 `transform` 和 `opacity` 做动画。不对 `width` / `height` / `margin` / `padding` / `top` / `left` 做过渡（冒烟脚本有静态检查：`app.css` 中不得出现对 width / height / top / left 的 transition）。
- [ ] **E-15** 进度条、分布条、衰减柱用 `scaleX / scaleY(var(--p))` 表达数值；不用通过父元素上的 CSS 变量驱动子元素的 transform（会让所有子元素重算样式）——变量写在做变换的元素自己身上。
- [ ] **E-16** 没有 `transition: all`；每条过渡都点名具体属性。
- [ ] **E-17** 页面忙于加载时仍要顺滑的预定动效用 CSS 动画而不是 JS 逐帧；JS 只用于动态的、可打断的动效。
- [ ] **E-18** `will-change` 只在确实看到 1px 抖动或掉帧后才加，且只加在那一个元素上；静止状态不常驻。
- [ ] **E-19** 没有在读写布局属性的循环（先批量读、再批量写）；动画的 `blur()` 若有，不超过 20px（本仓库目前没有）。
- [ ] **E-20** 长列表滚动不卡：表格行数很大时分页或只渲染可见部分；抽屉里很长的 Trace 按需渲染。

## E. 可打断与退出（来源：STANDARDS「Interruptibility」「Asymmetric timing」、animate「6. Interruption and exit」、choreograph「Interruption」）

- [ ] **E-21** 会被快速重复触发的元素（通知、开关、抽屉、标签切换）用 transition 而不是 keyframes：transition 从当前值续接，keyframes 会从头重放。
- [ ] **E-22** 中途再次触发时，先停掉进行中的动效再开始新的，不叠加：抽屉开着时点另一行、通知连发、连续切标签都不出现两层内容或残影。
- [ ] **E-23** 从哪进就从哪出：从右滑入的抽屉向右退出；从底部进来的通知向底部离开。
- [ ] **E-24** 退出同时、更短、更简单：关闭时不做反向错峰，所有内容一起走。
- [ ] **E-25** 用户在做决定的阶段可以慢，系统的响应要快（按住确认类交互）；本仓库若引入「按住确认」按此原则配时。

## F. 编排（来源：choreograph「Step 1–5」）

- [ ] **E-26** 分清角色：**主项**（用户必须注意的那一个：标题、新视图、被操作的那一行）先动、动得最多；**次项**（副标题、其余列表）跟随且幅度更小；**装饰**（胶囊、徽章、分隔线）只淡入或不动；**容器**不动。
- [ ] **E-27** 同一组件的子动效属于同一时长家族：抽屉打开和内部内容切换读起来是同一个对象（本仓库：抽屉 180ms、内容淡入 160ms，同一曲线）。
- [ ] **E-28** 需要错峰时，产品界面里相邻项间隔 30–80ms，总时长不超过约 300ms；长列表只错峰前几项，其余跟最后一项一起到，第 20 项不能等 20 倍间隔。本仓库目前列表与 KPI 不做入场错峰（高频页面，见 E-01）；若要加，按此上限。
- [ ] **E-29** 错峰顺序跟重要性而不是 DOM 顺序；方向跟阅读方向（自上而下）或跟起因（从点击处向外）。
- [ ] **E-30** 次要效果与它所属的时刻对齐，不和更早的触发对齐：hover 后点击时，背景脉冲落在点击上，不落在 hover 上。
- [ ] **E-31** 同一容器里切换视图是交叉淡化：旧视图退出的同时新视图进入；退出的元素立刻让出空间，不留空档。
- [ ] **E-32** 状态数量少时逐个手调参数，不写公式；容器尺寸变化时，变化越小用时越短，否则会像闪烁。
- [ ] **E-33** 方向符合心智模型：前进内容向左走（新内容从右进），后退向右；两者同向会让动效与动作自相矛盾。

## G. Reduced Motion 与指针门控（来源：animate「7. Reduced motion and pointer gating」「Never Ship」、STANDARDS「Accessibility」）

- [ ] **E-34** 源规则：缺少 `prefers-reduced-motion` 时应给「更温和的变体，而不是归零」，全局 `0.01ms` 一刀切会毁掉有用的反馈。**⚠ 设计系统为准**：本仓库在 `prefers-reduced-motion: reduce` 下直接关闭位移动画；但淡入淡出、状态变化与层级信息必须保留（不能让抽屉、通知、进度「凭空出现又看不出发生了什么」）。核对三个 reduced-motion 媒体块覆盖了全部位移动画。
- [ ] **E-35** hover 动效只在支持悬停的精确指针设备上生效：`@media (hover: hover) and (pointer: fine)`；触屏上没有粘住的 hover 态。本仓库是桌面工作台，移动端断点下核对没有依赖 hover 才能出现的信息或操作。
- [ ] **E-36** 动效不阻碍焦点、阅读和完成任务：抽屉滑入过程中已可交互；打开时焦点落在首个可交互控件，关闭时还给触发元素。
- [ ] **E-37** 闪烁不超过阈值；没有自动播放且时长很长的入场。

## H. 手感核对（来源：STANDARDS「Debugging」、animate「Output」）

- [ ] **E-38** 拿不准手感时，把时长放大 2–5 倍或用 DevTools 动画检查器看：颜色交叉淡化是否干净、缓动有没有突然停住、`transform-origin` 对不对、联动的属性是否同步。
- [ ] **E-39** 逐帧看 Chrome DevTools Animations 面板，确认联动属性之间没有时间漂移。
- [ ] **E-40** 交付说明里写清「哪些取决于手感、代码里判断不了」，并给出核对方法（放慢看、逐帧看、隔天再看）。

## I. 界面细节速查（来源：ui-cheatsheet，与本仓库相关的条目）

- [ ] **E-41** 数字变化时不抖动：`font-variant-numeric: tabular-nums`。
- [ ] **E-42** 很久以前的时间戳改成绝对日期，而不是「340 天前」。
- [ ] **E-43** 大号标题字距略收紧（约 `-0.02em`）；长段正文限制行宽（约 65 字符）——适用于说明文字，不适用于表格。
- [ ] **E-44** 下拉显得迟钝时用 300ms 以内的 `ease-out`，绝不用 `ease-in`。
- [ ] **E-45** 头像、图标等固定尺寸元素加 `flex-shrink: 0`，不被压扁。
- [ ] **E-46** 计数文案的单复数（中文无单复数，核对的是「1 条 / N 条」量词一致）。

## 不适用的源规则（记录在案，不走查）

- 手势类（拖拽关闭的动量与边界阻尼、指针捕获、多指保护）：本仓库抽屉与通知不支持手势拖动。
- 弹簧物理、3D 倾斜、`clip-path` 揭示、共享元素过渡、文字变形、数字滚动、骨架屏微光、滚动驱动动画：本仓库未使用，也不计划引入动画库。
- Motion 库版本相关的硬件加速说明、React 每帧重渲染的规避：本仓库无 Motion、无 React。

## 记录方式

未通过项写明：条目编号、涉及的页面与元素、当前值、建议值；凡是标了「⚠ 设计系统为准」的条目，以设计系统的数值为合格线，不要按源区间去改代码。
