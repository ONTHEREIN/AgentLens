# AgentLens Probe 独立终端应用与多设备使用看板设计文档

- **日期**：2026-12-26
- **状态**：已评审通过（2026-12-26），已按本设计实现；落地时明确的几处口径见 §7
- **定位**：面向管理端的多终端 Agent 统一接入、状态监控与使用情况看板

---

## 1. 背景与核心目标（Intent & Why）

当前 AgentLens 的终端探针（`agentlens-probe`）以 Python CLI 形态存在，接入每台终端需要：
1. 管理员在 Web 审计台手动逐个签发 `X-Probe-Token`；
2. 终端用户自行配置 Python 3.10+ 环境、安装仓库，再依次执行 `agentlens-probe init`、`hook install`、`watch`；
3. 接入完成后，服务端 `probe_tokens` 表只保存静态凭证元数据，管理端看不到哪些设备在线、Hook 是否启用、策略快照是否同步，也缺少全员多设备维度的 Agent 使用情况统计。

本次设计目标是**把终端探针简化为可登录、自动绑定服务端的轻量桌面应用（`AgentLens Probe`），并在管理端审计台补齐多设备纳管与 Agent 使用看板**，彻底解决多设备下的部署难、不可见、难治理痛点。

---

## 2. 目标、非目标与反目标

### 目标（Goals）
- **零命令行接入**：终端安装独立桌面应用后，输入服务端地址与账号密码即可完成登录绑定、拉取策略快照、一键开启实时拦截 Hook 与后台日志采集，免配置本机 Python。
- **混合登录绑定模型**：普通账号登录自动绑定到本人 `actor_id`；管理员账号登录时支持指定目标 `actor_id` 为公共机/测试机代绑。
- **多设备可见与可控**：终端定时上报心跳与运行态（在线/离线、主机名、系统、Hook 状态、同步状态、已检测到的本地 Agent、快照时间），管理端可实时查看并一键隔离/解封/吊销任意设备。
- **Agent 使用情况看板**：管理端审计台提供专门的「终端看板」，按时间窗口展示各 Agent（Claude Code / Codex / Cursor / Gemini CLI 等）的使用分布、活跃会话与工具调用趋势、高频工具排行、拦截/告警数及设备明细。

### 非目标（Non-Goals）
- **不做 MDM / 静默强制下发**：不涉及企业级 MDM 静默安装或系统级防卸载驱动，仍由用户或管理员双击安装。
- **不重写多源日志解析与策略引擎**：不将 `agentlens/ingest/sessions.py` 与 `agentlens/policy/engine.py` 用 Rust 重写，继续复用现有 Python 实现以保持单一真相源。
- **不替换现有 CLI**：保留 `agentlens-probe` CLI 及审计台原有的手动 Token 签发入口，供无桌面环境的 Linux 服务器或 CI 使用。

### 反目标（Anti-Goals）
- **不把完整审计台塞进探针包**：探针安装包不得携带 `web_demo`、`cases`、`recordings`、`judgements` 等审计台资产。
- **不在终端持久化管理员会话凭证**：管理员代绑完成后，终端本地仅保存该设备专属的 `scope="probe"` Token，绝不缓存管理员密码或管理员登录态 Cookie。

---

## 3. 约束条件（Constraints）

- **架构隔离**：`agentlens/probe/` 继续保持零 `web_demo` / 零 `rich` 依赖。
- **数据存储兼容**：服务端账号与设备数据仍在 `auth.py` 管理的 SQLite 中维护，通过增量 `ALTER TABLE` 兼容已有 `probe_tokens` 记录，不破坏现有 Token 鉴权逻辑。
- **前端规范**：管理端看板集成在现有 `web_demo/static/`（零构建、零 CDN），视觉风格遵循 `docs/DESIGN_SYSTEM.md`（暗场 `#0b0b0d` + 透镜蓝 `#3b82f6`）。
- **离线降级保留**：探针 App 必须完整保留现有 `local-cache` / `fail-open` / `fail-closed` 离线降级与 `401/403` 强制阻断语义。

---

## 4. 实现方案对比（Approaches）

| 方案 | 核心思路 | 权衡取舍 | 结论 |
|---|---|---|---|
| **方案 A（选定）**：独立轻量 Tauri v2 托盘应用（`probe-app/`）+ 内置精简 Python 探针运行时 + 审计台「终端看板」 | 独立打包探针 App，内置精简 Python 运行时（仅含 `probe` / `ingest` / `policy` 核心），`hook install` 自动指向 App 内置入口；服务端补全绑定/心跳/看板 API | 100% 复用现有多源日志解析与离线策略引擎，无双份维护成本；包体远小于完整桌面端；Hook 单次冷启动约 100–200ms，日常无感 | **选定** |
| **方案 B**：纯 Rust Tauri v2 探针 | 用 Rust 重写 Hook、离线策略引擎与多源日志解析 | 包体极小（<10MB）、Hook 启动 <10ms，但需重写并长期双维护 75KB `sessions.py` 与完整 `policy/engine.py` | 放弃 |
| **方案 C**：复用现有 `desktop/` 增加「探针模式」 | 与完整审计台共用一个安装包，启动时切换模式 | 少一个 Tauri 工程，但普通终端需下载完整审计台与演示数据，体积重且易误入审计台 | 放弃 |

---

## 5. 详细设计

### 5.1 服务端数据模型扩展（`agentlens/auth.py`）

在现有 `probe_tokens` 表上通过幂等 `ALTER TABLE` 增量追加设备与心跳列（保留存量数据兼容性）：

| 新增列名 | 类型 | 说明 |
|---|---|---|
| `device_id` | `TEXT` | 终端持久化唯一标识（UUIDv4，首次启动生成并存于本地配置） |
| `hostname` | `TEXT` | 设备主机名 |
| `os_platform` | `TEXT` | 操作系统与架构（如 `macOS arm64`、`Windows x64`） |
| `app_version` | `TEXT` | 探针 App 版本号 |
| `last_seen_at` | `TEXT` | 最近一次心跳或上报的 UTC ISO 时间戳 |
| `hook_installed` | `INTEGER` | `0/1`，Claude Code 实时 Hook 是否已安装 |
| `watch_running` | `INTEGER` | `0/1`，后台日志采集是否运行中 |
| `active_sources_json` | `TEXT` | JSON 数组，当前启用的采集源（如 `["claude-code","codex"]`） |
| `detected_agents_json` | `TEXT` | JSON 数组，本机检测到的已安装/有日志的 Agent 列表 |
| `snapshot_synced_at` | `TEXT` | 本地策略快照最近同步时间 |
| `fail_mode` | `TEXT` | 当前离线降级模式（`local-cache` / `fail-open` / `fail-closed`） |

**在线状态判定规则**：
- `status == 'revoked'` → 已吊销
- `status == 'quarantined'` → 已隔离
- `status == 'active'` 且 `last_seen_at` 距当前时间 `<= 90s` → 在线（`online`）
- `status == 'active'` 且 `last_seen_at` 超过 `90s` 或为空 → 离线（`offline`）

---

### 5.2 服务端新增接口（`web_demo/server.py`）

#### 1) 混合登录绑定：`POST /api/probe/enroll`
- **认证**：无需预先 Cookie，请求体直接提交账号密码（复用现有 `login_limiter` 防爆破与 `auth.authenticate()` 校验）。
- **请求体**：
  ```json
  {
    "username": "alice",
    "password": "******",
    "target_actor_id": "",
    "device_id": "uuid-v4",
    "hostname": "MBP-Alice",
    "label": "Alice 的研发本机",
    "os_platform": "macOS arm64",
    "app_version": "0.1.0"
  }
  ```
- **绑定规则（混合模式）**：
  - 普通角色（非 `admin`）：忽略/拒绝非空且不同于自身的 `target_actor_id`（返回 `403`），强制绑定 `actor_id = user.username`。
  - `admin` 角色：若 `target_actor_id` 非空，则绑定到该目标 `actor_id`；为空则绑定到管理员自身 `user.username`。
  - **同设备重登处理**：若同一 `device_id` + `actor_id` 下已存在 `active` 状态的旧 Token，自动吊销旧 Token 并签发新 Token（`scope="probe"`），防止重复产生僵尸设备记录。若该设备或主体处于 `quarantined` 状态，拒绝重新签发并返回 `403`。
- **响应（201）**：返回一次性明文 `token`、`token_id`、`actor_id`、`device_id`、当前策略 `snapshot` 以及服务端当前策略时间戳 `policies_updated_at`。

#### 2) 设备心跳：`POST /api/probe/heartbeat`
- **认证**：`X-Probe-Token`（`scope` 需含 `probe`）。
- **请求体**：上报 `device_id`、`hostname`、`os_platform`、`app_version`、`hook_installed`、`watch_running`、`active_sources`、`detected_agents`、`snapshot_synced_at`、`fail_mode`。
- **响应（200）**：返回 `ok: true`、`status`、`server_time`、`policies_updated_at`（若晚于终端本地快照时间，探针自动触发一次 `fetch_snapshot()` 同步最新策略）。
- 若凭证已吊销或主体被隔离，直接返回 `401` / `403`，探针立即更新 UI 状态并弹出系统通知。

#### 3) 终端主动解绑登出：`POST /api/probe/logout`
- **认证**：`X-Probe-Token`。
- **行为**：吊销当前请求所使用的 `token_id`，终端清空本地 `token` 并回到登录页。

#### 4) Trace、检测与告警的精确设备归属（写入路径增强）
- **`POST /api/ingest/trace`**：当请求携带 `X-Probe-Token` 时，服务端自动将已认证的 `actor_id`、`token_id`、`device_id`、`hostname` 写入 `trace["meta"]["probe"]`（若尚未存在）。
- **`POST /api/guard/check` 与 `AlertStore`（`reviews/alerts.jsonl`）**：在 `AlertRecord` 中追加可选字段 `token_id`、`device_id`（向后兼容历史告警记录）；`POST /api/guard/check` 与 `scan_trace_dict()` 在认证为探针 Token 时自动透传并落盘 `token_id` 与 `device_id`，保证实时 Hook 拦截与异步告警可精确归属到单台设备（即使同一 `actor_id` 绑定了多台设备）。

#### 5) 单设备隔离与解封（`token_id` 粒度）
- 隔离操作严格作用于**单台设备（`token_id`）**，不影响同一 `actor_id` 下其他正常设备：
  - `AuthStore` 新增 `quarantine_probe_token(token_id, reason)` 与 `unquarantine_probe_token(token_id)`，仅变更目标 `token_id` 的 `status` 与 `quarantine_reason`；
  - `EnforcementStore` 扩展单 Token 隔离记录支持（写入仅绑定 `token_id`、不填入 `actor_id` 的隔离行，避免按 `actor_id` 误伤同用户的其他设备），并在 `POST /api/enforcement/unblock` 支持 `target_type="token"`；
  - 新增管理端接口：`POST /api/probe-tokens/<token_id>/quarantine` 与 `POST /api/probe-tokens/<token_id>/unquarantine`（仅 `admin` 可调用）；吊销继续复用 `DELETE /api/probe-tokens/<token_id>`。

#### 6) 管理端多设备与使用看板：`GET /api/probe/dashboard?range=7d`
- **认证**：仅 `admin` 角色可访问（`403` 拒绝非管理员）。
- **参数**：`range` 支持 `24h` / `7d`（默认）/ `30d`。
- **统计口径**：仅聚合通过探针接入的流量（带 `meta.probe` 的 Trace 以及带 `token_id`/`device_id` 的告警与拦截记录），确保顶部 `summary` 总数与下方 `devices` 明细表之和严格一致；非探针渠道的本地导入对话与告警继续在「评测记录」与「告警中心」展示。
- **返回结构**：
  - `summary`：`total_devices`、`online_devices`、`offline_devices`、`quarantined_devices`、`hook_enabled_devices`、`active_sessions`、`total_turns`、`total_tool_calls`、`alert_count`、`blocked_count`
  - `by_agent`：按 Agent（`claude-code`、`codex`、`cursor`、`gemini-cli` 等）统计 `sessions`、`turns`、`tool_calls`、`alerts`、`share_pct`
  - `daily_trend`：按日聚合的 `sessions`、`tool_calls`、`alerts`、`blocked` 时间序列
  - `top_tools`：Top 10 高频工具调用统计（`tool_name`、`count`）
  - `devices`：多设备明细列表（含设备元数据、在线状态、Hook/同步状态、已检测 Agent、该设备在窗口期内的会话数/工具调用数/告警数/拦截数，以及 `token_id` 供单设备隔离/解封/吊销操作）。

---

### 5.3 独立轻量桌面探针应用（`probe-app/`）

#### 目录与构建
- 新增独立 Tauri v2 工程 `probe-app/`（`identifier: "io.agentlens.probe"`，`productName: "AgentLens Probe"`），与完整桌面端 `desktop/` 互不干扰。
- 新增打包脚本 `scripts/prepare_probe_runtime.py`，生成精简版内置 Python 运行时到 `probe-app/src-tauri/resources/`：
  - 仅包含 `agentlens/__init__.py`、`agentlens/schema.py`、`agentlens/probe/`、`agentlens/ingest/`、`agentlens/policy/`（及最小第三方依赖 `pydantic`、`PyYAML`），剔除 `web_demo`、`cases`、`recordings`、`judgements`、`rich` 等所有非探针资产。

#### 本地配置与 Hook 集成
- 沿用 `~/.agentlens-probe/config.json`（权限 `0600`），新增 `device_id`、`actor_id`、`label` 字段（向后兼容旧版 CLI `ProbeConfig`）。
- 当用户在 App 中开启 Claude Code Hook 时，调用内置运行时执行：
  `agentlens-probe hook install --client claude-code --probe-command "<App内置Python绝对路径> -m agentlens.probe"`
  确保终端无需安装系统 Python，Claude Code 也能直接拉起内置探针执行 `hook-run`。

#### 托盘与极简 UI（`probe-app/ui/`）
- **系统托盘 / 菜单栏常驻**：点击托盘图标唤起/隐藏紧凑面板（`420 × 600`，无边框暗场风格）；托盘右键菜单提供「打开面板」「立即同步策略」「退出」。
- **视图 1：登录绑定页**（未登录或 Token 失效时显示）：
  - 服务端地址（默认记忆上次地址，附「测试连接」按钮）
  - 用户名、密码
  - 可选折叠区「管理员代绑选项」：目标归属人 `target_actor_id`、设备备注 `label`（普通用户留空即可；若普通用户误填非本人 ID，后端明确返回提示）
  - 「登录并绑定此设备」主按钮
- **视图 2：主状态面板**（已绑定时显示）：
  - **状态头部**：状态指示灯（● 在线 / ◐ 离线降级 / ✕ 已隔离或失效）、当前设备名 + 归属 `actor_id`、服务端地址。
  - **策略卡片**：已加载策略条数、快照同步时间、「立即刷新」按钮、离线降级模式下拉（`local-cache` / `fail-open` / `fail-closed`）。
  - **防护与采集开关**：
    - `Claude Code 实时拦截 Hook` 开关（显示当前检测到的 `~/.claude/settings.json` 状态）
    - `后台会话日志采集` 开关 + 采集源复选框（`claude-code` / `codex` / `gemini-cli` / `cursor`，显示本机已检测到的客户端标记与最近同步时间）
    - `开机自动启动` 开关（通过 Tauri autostart 插件实现）
  - **底部操作**：最近同步结果摘要、退出登录（调用 `/api/probe/logout` 并解绑本机；退出前提示是否同时卸载 Hook）。

#### 后台守护循环
- **心跳线程（每 30 秒）**：调用 `POST /api/probe/heartbeat`，上报最新本机状态；若响应中的 `policies_updated_at` 较新，自动拉取 `GET /api/policies/snapshot` 更新本地快照；若收到 `401/403`，停止后台同步并发送桌面系统通知。
- **采集守护（按开关启停）**：托管 `watch` 子进程（默认间隔 15s），推送 trace 时附带本机 `device_id` 与 `hostname`。

---

### 5.4 管理端审计台「终端看板」（`web_demo/static/`）

- **导航入口**：在 [index.html](file:///Volumes/Exter/Coding_Project/AgentLens/web_demo/static/index.html) 侧栏安全治理区新增 `#/devices`（标题「终端看板」，仅管理员显示），并在原「策略与场景 → 探测器 Token」页提供直达跳转。
- **页面布局**：
  1. **顶部工具栏**：时间范围切换（24h / 7天 / 30天）、手动刷新按钮、下载/安装探针指引弹窗入口。
  2. **KPI 概览行（4 卡）**：在线设备（`在线 / 总数` + Hook 覆盖率）、活跃会话数、工具调用总数、拦截 / 告警数。
  3. **可视化分析行（双栏）**：
     - 左栏：**各 Agent 使用分布**（横向占比条，显示会话数、轮次与占比）+ **Top 高频工具排行**；
     - 右栏：**N 日活跃与拦截趋势图**（纯 SVG 折线/柱状组合图，零第三方图表库依赖）。
  4. **多设备纳管表**：
     - 筛选器：状态（全部 / 在线 / 离线 / 已隔离）、归属人/设备名搜索框。
     - 列：设备名与系统、归属人 `actor_id`、在线状态、Hook 状态、日志同步状态、已检测 Agent 标签、窗口期会话/工具/告警数、最后心跳时间、操作（`查看记录` / `隔离或解封` / `吊销`）。

---

## 6. 留给实现阶段自主决定的细节（Left to the Builder）

- Tauri 托盘图标在不同系统（macOS Template Icon vs Windows ICO）的细化适配。
- `probe-app/` 的窗口隐藏/关闭行为细节（如点击关闭按钮默认最小化到托盘而非直接退出进程）。
- `GET /api/probe/dashboard` 的 SQLite 缓存或内存短 TTL（如 5–10s）优化策略，以及无历史数据时的空态展示文案。
- CI 构建流水线（`.github/workflows/`）中 `probe-app` 的打包 job 拆分方式。

---

## 7. 实现备注（as-built，2026-12-26）

实现阶段把下面几处原文留白的口径定死了，行为以本节为准：

1. **看板上一台设备只占一行**：同一设备每次重新登录都会轮换出新 Token，看板按 `(device_id, actor_id)` 把历代 Token 归并为一行，展示当前这一代（active > quarantined > revoked，同状态取最近活跃者），历史 Token 上报的用量滚动计入该设备；行上的 `token_id` 是当前代，供隔离/解封/吊销使用。手工签发、没有 `device_id` 的 CLI 凭证各自成行。
2. **时间窗按审计端所在时区的自然日计算**：Trace 落盘时不带时间戳，日期只体现在 `run_id` / 文件名的 `YYYYMMDD` 里，且本来就是审计端的本地日期。由于 Trace 只有日粒度，`24h` 口径按自然日近似（含昨日与今日）。响应新增 `timezone` 字段，前端据此标注统计口径。
3. **仅签发给内网守护代理的 `scope="proxy"` 凭证不是终端设备**，不纳入看板。
4. **`POST /api/probe/enroll` 同时检查主体级隔离**：归属人被策略或管理员隔离（`actor_quarantines`）时同样返回 `403`，不能靠重新绑定换取新凭证。
5. **心跳不改写设备标识**：`device_id` 以绑定时的记录为准，心跳里的 `device_id` 只在当初未登记时用于补全；`hostname` / `os_platform` / `app_version` 等运行态随心跳更新。
6. **探针客户端拒绝跟随重定向**：任何 3xx 直接按该状态码报错，凭证与账号密码不会被转发到其他主机。审计端地址填错时应直接失败并提示。
7. **`agentlens-probe watch` 在凭证失效或设备被隔离时以退出码 `3` 自行退出**（普通同步失败为 `1`），探针 App 据此停止采集子进程并提示，而不是无限重试。
8. **`GET /api/probe/dashboard` 有 5 秒结果缓存**，输入（线上对话文件、告警文件、设备凭证状态）的指纹一变即失效。
9. **主题**：审计台同时提供浅色与深色两套主题（跟随系统），看板沿用现有 CSS 变量，不单独配色。
