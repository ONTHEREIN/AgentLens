# AgentLens 双档启动画面（Splash Screen）设计说明

- **创建日期**：2026-12-24
- **状态**：已批准
- **范围**：
  - 桌面端：`desktop/src-tauri/src/lib.rs`、`desktop/ui/index.html`
  - Web 端：`web_demo/static/index.html`、`web_demo/static/app.css`、`web_demo/static/app.js`

## 1. 意图与背景

为桌面端与 Web 端提供统一视觉母题的双档启动画面（选定 **风格 B · 粒子流光收敛**）：
1. **初次使用（炫酷版）**：用高帧率 `<canvas>` 粒子从混沌流线汇聚过中心透镜、伴随冲击波光环锁定进右侧 7 条平行归因轨道（象征 L0–L6 七层定位）的动效建立产品第一印象，同时自然覆盖首次初始化工作区的耗时。
2. **日常启动（精简版）**：用不到 1 秒的单圈聚焦光环收缩锁定棱镜徽标，快速利落淡出进入工作台，不拖慢日常使用。

## 2. 目标、非目标与反目标

- **目标**：
  - 桌面端与 Web 端共用同一套两档「粒子流光收敛」视觉与自动淡出过渡。
  - 完整保留桌面端顶部无边框拖拽标题栏（最小化 / 关闭）及 Python 服务启动失败时的错误日志、重试启动与打开日志目录能力。
  - 支持 `prefers-reduced-motion: reduce` 无障碍降级，并支持 `?splash=first` / `?splash=daily` 参数随时预览。
- **非目标**：
  - 不引入第三方动画依赖或构建步骤，保持纯原生 HTML / CSS / Canvas JS。
- **反目标**：
  - 桌面端启动页与跳转后的 Web 页面不得重复播放两遍启动画面，也不得在动画播到一半时被后端就绪硬切断。
  - Web 端同一浏览器标签页普通刷新不得反复弹出启动画面打断操作。

## 3. 方案对比与选型

| 方案 | 描述 | 取舍 | 结论 |
|---|---|---|---|
| A. 纯 SVG 光学棱镜分光 | 矢量白光射入棱镜折射出 7 道静态光谱线 | 精致但动态张力弱于粒子汇聚 | 不采用 |
| **B. Canvas 粒子流光收敛（已选）** | 初次版用 HiDPI Canvas 渲染 120 颗采样粒子从混沌汇聚并锁定进 7 条平行轨道 + 冲击波光环 + 品牌显影；日常版用单圈光环快速收缩锁定棱镜图标 | 动态张力强、寓意贴合「杂乱 Trace 收敛为 7 层归因」，且日常版克制迅速 | **采用** |
| C. 工程遥测 HUD 自检 | CAD 线框 + 7 行等宽文字自检矩阵 | 偏终端风，缺少视觉冲击力 | 不采用 |

## 4. 触发判定与双端无缝接力

### 4.1 桌面端（Tauri）
1. **首次判定**：`lib.rs` 在拉起后端前检查目标工作区目录下是否存在 `.agentlens-workspace.json`（工作区初始化标记）。若不存在则记 `first_run = true`，否则 `first_run = false`（切换工作区或重试启动时沿用日常精简版 `first_run = false`），随 `StartupStatePayload` 与 `backend-ready` 事件传给 `desktop/ui/index.html`。
2. **节奏控制与跳转接力**：
   - `lib.rs` 在后端 `/api/health` 通过后不再立即由 Rust 强行 `window.navigate()`，而是将目标 URL（附加 `?from_desktop=1`）写入 `StartupStatePayload.url` 并派发 `backend-ready` 事件（菜单栏「刷新页面」仍使用干净 URL 正常导航）。
   - `desktop/ui/index.html` 等到 **后端 `url` 已就绪** 且 **当前档位最短展示时长已满**（初次版 `2500ms`，日常版 `680ms`；开启 `prefers-reduced-motion` 时缩短至 `180ms`）后，执行淡出过渡，随即调用 `window.location.replace(url)` 进入审计台。
   - 若后端启动超过最短时长仍未就绪，画面保持柔和呼吸态并展示单行状态提示；一旦报错立即停止淡出计时并平滑展开错误日志与「重试启动」「打开日志目录」按钮。

### 4.2 Web 端（浏览器直连与桌面接力）
1. **桌面接力防重播**：页面加载时若 URL query 含 `from_desktop=1`（或 `sessionStorage.getItem("al.desktopHandedOff") === "1"`），立即标记 `sessionStorage`、用 `history.replaceState` 清理 query 中的 `from_desktop=1` 并直接隐藏 `#splash`，实现零重播无缝衔接。
2. **强制预览参数**：若 URL query 含 `splash=first` 或 `splash=daily`，按指定档位播放一次，并用 `history.replaceState` 清理该一次性参数以免刷新死循环。
3. **常规访问判定**：
   - 若 `localStorage.getItem("al.welcomed") !== "1"`（或首次加载即获知 `needs_setup === true`）：播放 **初次炫酷版**，播放启动后写入 `localStorage.setItem("al.welcomed", "1")` 与 `sessionStorage.setItem("al.booted", "1")`。
   - 否则若当前标签页 `sessionStorage.getItem("al.booted") !== "1"`：播放 **日常精简版** 并写入 `sessionStorage.setItem("al.booted", "1")`。
   - 同一标签页后续刷新（`al.booted === "1"`）：直接跳过 `#splash`，零延迟进入当前路由。
4. **收尾过渡**：`#splash` 播放完毕且首屏鉴权接口 `/api/auth/me`（及已登录态首屏数据）返回后，执行 `opacity: 0` + `transform: scale(1.02)` 淡出并在过渡结束后销毁 `<canvas>` 释放内存。
