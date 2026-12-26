# AgentLens Probe 独立终端应用与多设备使用看板实施计划

> **设计依据**：[2026-12-26-probe-app-and-fleet-dashboard-design.md](../specs/2026-12-26-probe-app-and-fleet-dashboard-design.md)
> **架构目标**：独立轻量 Tauri v2 托盘探针应用（`probe-app/`）+ 精简内置探针运行时 + 混合登录绑定 + 单设备隔离 + 管理端多设备与 Agent 使用看板（`#/devices`）。

---

## 阶段总览

| 阶段 | 目标 | 核心改动文件 | 独立可验证产物 |
|---|---|---|---|
| **Phase 1** | 存储层扩展与单设备隔离 | `agentlens/auth.py`、`agentlens/policy/enforcement.py`、`agentlens/policy/alerts.py` | 单元测试全绿（设备表迁移、单 Token 隔离不误伤同用户其他设备、告警带 `token_id`/`device_id`） |
| **Phase 2** | 服务端绑定、心跳与看板 API | `web_demo/server.py` | HTTP 集成测试全绿（`enroll` 混合登录、`heartbeat`、`logout`、单设备隔离/解封、`dashboard` 精确口径聚合） |
| **Phase 3** | 探针 CLI 与客户端心跳/登录能力 | `agentlens/probe/config.py`、`client.py`、`cli.py` | 探针单元测试全绿（`enroll`、`heartbeat`、本机 Agent 自动检测、`watch` 附带 `device_id`/`hostname`） |
| **Phase 4** | Web 审计台「终端看板」 | `web_demo/static/index.html`、`app.js`、`app.css` | 浏览器实测 `#/devices` KPI、分布图、趋势图、多设备筛选与单设备隔离/解封/吊销 |
| **Phase 5** | 精简探针运行时打包脚本 | `scripts/prepare_probe_runtime.py` | 生成独立精简运行时目录，验证脱离仓库直接执行 `agentlens.probe` 零 `web_demo`/`rich` 依赖 |
| **Phase 6** | 独立轻量 Tauri v2 托盘应用 | `probe-app/`（Rust 托盘壳 + 极简暗场前端 UI） | 本地 `cargo check` / `tauri dev` 跑通登录绑定、托盘状态、一键 Hook 开关、后台 `watch` 与心跳 |

---

## Phase 1：存储层扩展与单设备隔离

### Task 1.1：`AuthStore` 设备元数据迁移与单设备操作（`agentlens/auth.py`）
- 在 `_init_schema()` 中以幂等 `ALTER TABLE probe_tokens ADD COLUMN ...` 追加列：
  `device_id`, `hostname`, `os_platform`, `app_version`, `last_seen_at`, `hook_installed`, `watch_running`, `active_sources_json`, `detected_agents_json`, `snapshot_synced_at`, `fail_mode`。
- 更新 `_row_to_probe_token()` 输出上述新字段（JSON 列解析为 `list[str]`，布尔列转为 `bool`），同时计算衍生字段 `online`（`status == 'active'` 且 `last_seen_at` 在 90 秒内）。
- 扩展 `create_probe_token()` 支持传入可选设备字段（`device_id`、`hostname`、`os_platform`、`app_version`）。
- 新增方法：
  - `enroll_probe_device(...)`：同一 `(device_id, actor_id)` 下若存在 `quarantined` 记录则抛出 `AuthError(403)`；若存在 `active` 记录则自动吊销旧 Token 后签发新 Token。
  - `update_probe_heartbeat(token_id, ...)`：更新 `last_seen_at` 与设备运行态字段。
  - `quarantine_probe_token(token_id, reason="")`：仅将单个 `token_id` 设为 `quarantined`（不动同 `actor_id` 的其他 Token）。
  - `unquarantine_probe_token(token_id)`：仅将单个 `token_id` 从 `quarantined` 恢复为 `active`。

### Task 1.2：`EnforcementStore` 支持纯单 Token 隔离（`agentlens/policy/enforcement.py`）
- 新增 `quarantine_token(token_id, *, reason="", operator="admin", expires_in_s=None)`：写入 `actor_id=""`、`token_id=token_id` 的隔离记录，并写 `enforcement_audit_log`（`target_type="token"`）。
- 新增 `release_token_quarantine(token_id, *, operator="admin", reason="")`：释放该 `token_id` 的有效隔离记录并写审计日志。
- 检查 `get_active_actor_quarantine(actor_id=..., token_id=...)` 查询条件：仅当参数非空时才匹配对应列，确保 `actor_id=""` 的单设备隔离行不会匹配同一用户的其他设备。

### Task 1.3：`AlertStore` 支持精确设备归属（`agentlens/policy/alerts.py`）
- `create_alert()` 新增可选参数 `token_id: str = ""`、`device_id: str = ""`，落盘到 `reviews/alerts.jsonl`（历史记录无该字段时默认为空字符串，完全向后兼容）。
- `list_alerts()` 新增可选筛选参数 `token_id` / `device_id`。

### Phase 1 验证
- 新增 `tests/test_probe_device_store.py`，运行 `.venv/bin/pytest tests/test_probe_device_store.py -v` 并回归现有 `tests/test_auth.py`、`tests/test_policy_enforcement.py`、`tests/test_policy_alerts.py`。

---

## Phase 2：服务端绑定、心跳与看板 API

### Task 2.1：设备登录绑定、心跳与登出接口（`web_demo/server.py`）
- `POST /api/probe/enroll`：
  - 复用 `login_limiter` 与 `auth.authenticate(username, password)`；
  - 普通角色禁止传不同于自身的 `target_actor_id`（返回 `403`）；`admin` 允许指定 `target_actor_id`；
  - 调用 `auth.enroll_probe_device(...)` 签发 `scope="probe"` Token，并附带当前策略 `snapshot` 与 `policies_updated_at`。
- `POST /api/probe/heartbeat`：
  - 校验 `X-Probe-Token`（`scope="probe"`），若是已隔离/已吊销返回 `403`/`401`；
  - 调用 `auth.update_probe_heartbeat(...)`；返回 `ok`、`status`、`server_time`、`policies_updated_at`。
- `POST /api/probe/logout`：
  - 校验 `X-Probe-Token` 并吊销当前 `token_id`。

### Task 2.2：单设备隔离/解封接口与写入路径透传（`web_demo/server.py`）
- 新增管理员接口：
  - `POST /api/probe-tokens/<token_id>/quarantine`（调用 `auth.quarantine_probe_token` + `enforcement.quarantine_token`）
  - `POST /api/probe-tokens/<token_id>/unquarantine`（调用 `auth.unquarantine_probe_token` + `enforcement.release_token_quarantine`）
- 扩展 `POST /api/enforcement/unblock` 支持 `target_type="token"`。
- 透传 `token_id` 与 `device_id`：
  - `_authenticate_probe_or_user()` 返回对象补全 `token_id` 与 `device_id`；
  - `_handle_ingest_trace()` 自动写入 `trace["meta"]["probe"] = {"actor_id", "token_id", "device_id", "hostname"}`；
  - `_handle_guard_check()` 与 `scan_trace_dict()` 创建告警时透传 `token_id`、`device_id`。

### Task 2.3：多设备与 Agent 使用看板聚合接口（`web_demo/server.py` + `agentlens/probe/dashboard.py`）
- 新建聚合模块 `agentlens/probe/dashboard.py`（保持 `server.py` 精简、便于单元测试），实现 `build_fleet_dashboard(...)`：
  - 仅统计探针流量（`meta.probe` 标记的 Trace + 带 `token_id`/`device_id` 的告警/拦截记录）；
  - 按 `range`（`24h` / `7d` / `30d`）聚合 `summary`、`by_agent`、`daily_trend`、`top_tools` 与 `devices` 明细。
- 在 `web_demo/server.py` 注册 `GET /api/probe/dashboard`（仅 `admin` 可访问）。

### Phase 2 验证
- 新增 `tests/test_probe_fleet_api.py`，覆盖混合登录绑定、同设备重登轮换、心跳刷新策略版本号、单设备隔离不影响同人其他设备、以及看板统计口径一致性。

---

## Phase 3：探针 CLI 与客户端扩展

### Task 3.1：`ProbeConfig` 与 `ProbeClient` 扩展（`agentlens/probe/config.py`, `client.py`）
- `ProbeConfig` 新增可选字段 `device_id`（首次加载/初始化自动生成 UUIDv4）、`actor_id`、`label`，完全兼容旧配置文件。
- `ProbeClient` 新增 `enroll(...)`、`heartbeat(...)`、`logout()` 方法。

### Task 3.2：本机 Agent 检测与子命令补充（`agentlens/probe/cli.py`）
- 新增 `detect_local_agents(home)`：基于 `~/.claude`、`~/.codex`、`~/.gemini`、`~/.cursor` 等目录与 CLI 存在性返回本机已检测到的 Agent 列表。
- `agentlens-probe` 新增子命令：
  - `enroll --server <url> --username <u> --password <p> [--target-actor <id>] [--label <lbl>]`
  - `heartbeat`（上报当前 Hook/采集状态，若服务端 `policies_updated_at` 更新则自动拉取新快照）
  - `logout`
- `sync` / `watch` 推送 Trace 时在 `meta.probe` 附带 `device_id` 与 `hostname`。

### Phase 3 验证
- 扩展 `tests/test_probe_cli.py`，验证 `enroll`、`heartbeat`、`logout`、`detect_local_agents` 及无 `web_demo`/`rich` 导入约束。

---

## Phase 4：Web 审计台「终端看板」

### Task 4.1：侧栏导航与路由接入（`web_demo/static/index.html`, `app.js`）
- 在侧栏安全治理区新增 `#/devices`（图标 + 「终端看板」，仅管理员可见）。
- 在原「策略与场景 → 探测器 Token」页顶部增加「前往终端看板」快捷按钮。

### Task 4.2：看板页面与交互实现（`web_demo/static/app.js`, `app.css`）
- 顶部栏：时间范围切换（`24h` / `7天` / `30天`）、手动刷新、「安装探针指引」弹窗。
- KPI 概览 4 卡：在线设备（含 Hook 覆盖率）、活跃会话数、工具调用数、拦截/告警数。
- 双栏可视化（纯 HTML + SVG，零第三方图表库，沿用 `DESIGN_SYSTEM.md`）：
  - 左栏：各 Agent 使用分布条 + Top 10 高频工具排行；
  - 右栏：N 日活跃会话与拦截趋势组合图。
- 多设备纳管表：
  - 状态筛选（全部 / 在线 / 离线 / 已隔离）+ 归属人/设备名搜索；
  - 行内操作：`隔离` / `解封`（二次确认弹窗）、`吊销`、点击归属人快速跳转到关联告警/记录。

### Phase 4 验证
- 启动本地审计台，运行前端语法检查并实际访问 `#/devices` 核对空态、有数据态、筛选与单设备隔离/解封交互。

---

## Phase 5：精简探针运行时打包脚本

### Task 5.1：`scripts/prepare_probe_runtime.py`
- 参考 `scripts/prepare_desktop_runtime.py`，生成只面向探针的独立精简 Python 运行时输出到 `probe-app/src-tauri/resources/`：
  - 仅复制 `agentlens/__init__.py`、`schema.py`、`paths.py`、`probe/`、`ingest/`、`policy/`；
  - 仅安装最小运行时依赖（`pydantic`、`PyYAML`），剥离 `web_demo`、`cases`、`recordings`、`judgements`、`rich`、`tests`。
- 输出校验：用生成的内置 Python 在隔离环境中执行 `python -m agentlens.probe status` 验证可独立运行。

---

## Phase 6：独立轻量 Tauri v2 托盘应用（`probe-app/`）

### Task 6.1：Tauri v2 工程骨架与托盘常驻（`probe-app/src-tauri/`）
- 初始化独立工程 `probe-app/`（`identifier: "io.agentlens.probe"`，`productName: "AgentLens Probe"`）。
- 配置系统托盘（`tray-icon` feature）与单实例保护（`tauri-plugin-single-instance`）、开机自启（`tauri-plugin-autostart`）、系统通知（`tauri-plugin-notification`）。
- 窗口默认紧凑尺寸 `420 × 600`、无边框暗场风格，点击关闭按钮隐藏至托盘。

### Task 6.2：Rust 命令与后台守护（`probe-app/src-tauri/src/lib.rs`）
- 暴露 Tauri IPC 命令给前端：
  - `probe_status` / `probe_test_server` / `probe_enroll` / `probe_logout`
  - `probe_refresh_snapshot` / `probe_set_fail_mode`
  - `probe_toggle_hook(enabled)`（调用内置 Python 执行 `hook install --probe-command "<内置Python路径> -m agentlens.probe"` 或 `hook uninstall`）
  - `probe_toggle_watch(enabled, sources)`（托管 `watch` 后台子进程）
  - `probe_set_autostart(enabled)`
- 后台心跳线程（每 30 秒）：上报运行态并在策略更新时刷新快照；遇 `401/403` 自动停止 `watch`、更新托盘与前端状态并弹系统通知。

### Task 6.3：极简暗场前端界面（`probe-app/ui/`）
- 视图 1（登录绑定页）：服务端 URL + 测试连接、用户名/密码、折叠「管理员代绑选项（`target_actor_id` / `label`）」、错误提示。
- 视图 2（主状态面板）：状态灯与设备信息、策略快照与降级模式、Claude Code Hook 开关、后台采集开关与采集源勾选、开机自启开关、退出登录（提示是否同步卸载 Hook）。

### Phase 6 验证
- `cd probe-app/src-tauri && cargo check` 通过；
- 运行 `prepare_probe_runtime.py` + `tauri dev` 端到端验证：探针 App 登录绑定 → 管理端 `#/devices` 实时看到设备在线 → 开启 Hook 与 `watch` → 上报数据在看板汇总展示 → 管理端单设备隔离 → 探针收到 `403` 通知并切换为已隔离状态。
