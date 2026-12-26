# AgentLens 本地浏览器通知、系统原生通知与桌面端集成实施计划

- **日期**：2026-12-25
- **选定方案**：方案 C（三通道统一 `webhook` + `browser` + `system` + SSE 推送 + Tauri v2 `tauri-plugin-notification` 桌面端原生通知）
- **触发策略**：未在策略里显式指定渠道时，本地 `browser` 与 `system` 渠道默认**全局按 `min_severity` 触发**（开箱即用）；若已显式配置 `notify.webhook_ids` 且匹配某渠道，则同样触发。

---

## 阶段一：统一三通道与零依赖系统通知模块（`agentlens/policy/notifier.py`）

### 改动文件
- 修改 `agentlens/policy/notifier.py`
- 新增 `tests/test_notifications.py`

### 关键实现
1. **扩展 `WebhookStore`（完全向后兼容既有 `webhooks.json`）**：
   - 每条记录新增字段：
     - `channel`: `"webhook" | "browser" | "system"`（旧记录缺省视为 `"webhook"`）
     - `sound`: `bool`（默认 `True`，仅 `browser` / `system` 使用）
     - `global_trigger`: `bool`（`browser` / `system` 默认 `True`，即全局按 `min_severity` 触发；`webhook` 默认 `False` 沿用既有规则）
   - 校验规则：`channel == "webhook"` 仍强制要求 `url`；`browser` / `system` 无需 `url` / `secret`。
   - 提供 `ensure_builtin_local_channels()`：幂等确保预置 `default-browser`（默认 `enabled=False`, `min_severity="high"`）与 `default-system`（默认 `enabled=False`, `min_severity="high"`）两条本地渠道可一键开关（不覆盖用户已改配置）。
   - `upsert_channel(...)` / `upsert_webhook(...)`：更新既有 `webhook` 记录时若 `secret` 留空则保留原密钥（顺手修复此前验收备注）。
2. **新增 `SystemNotifier`（零新增 Python 依赖，严格 `shell=False`）**：
   - 按平台选择命令参数列表（绝不经 shell 拼接，杜绝命令注入）：
     - **macOS**：`osascript -e 'on run argv' -e 'display notification (item 2 of argv) with title (item 1 of argv) subtitle (item 3 of argv)' -e 'end run' -- <title> <body> <subtitle>`（支持可选 `sound name "default"`）。
     - **Windows**：PowerShell `WinRT ToastNotificationManager`（或回退 `[System.Windows.Forms]` BalloonTip），参数经环境变量/Base64 安全传入。
     - **Linux**：`notify-send --app-name=AgentLens -- <title> <body>`（未安装时静默返回 `skipped` 不抛错）。
   - **节流防轰炸**：按 `(session_id, policy_id)` 维护线程安全 30 秒节流窗口（`test` 绕过节流），避免连续命中刷爆锁屏。
   - **严格脱敏**：标题与正文只使用 `build_redacted_webhook_payload()` 产出字段（如 `高危拦截 · company-name-disclosure` + 截断后的 `redacted_summary`），绝不包含 `raw_ref` 或敏感原文。
3. **升级 `WebhookNotifier` 分发逻辑**：
   - 新增构造参数 `on_browser_alert: Callable[[dict[str, Any]], None] | None = None`、`system_notifier: SystemNotifier | None = None`、`allow_system: bool = True`。
   - `send_alert(alert_dict, webhook_ids=None, sync=False)`：
     - 统一构造脱敏载荷；
     - `webhook` 沿用原有过滤（`enabled` + `min_severity` + `webhook_ids`）与 HMAC 签名 / SSRF / 3 次重试；
     - `browser` / `system` 当 `enabled` 且满足 `min_severity` 且（`global_trigger=True` 或在 `webhook_ids` 内）时分发；
     - `cloud` 模式下（`allow_system=False`）强制跳过 `system` 渠道。
   - `test_webhook(target_id)` 升级为支持 3 种渠道测试：
     - `webhook`：发送签名测试 POST；
     - `browser`：触发 `on_browser_alert` 广播一条 `event: alert_triggered` 测试事件；
     - `system`：立即跳过节流调用 `system_notifier.send(...)`。

### 阶段验证
```bash
.venv/bin/python -m unittest -v tests/test_notifications.py tests/test_enforcement_and_alerts.py
```

---

## 阶段二：服务端 SSE 实时广播与 API 升级（`web_demo/server.py`）

### 改动文件
- 修改 `web_demo/server.py`
- 扩展 `tests/test_guard_check_api.py`（或 `tests/test_notifications.py`）覆盖 API 链路

### 关键实现
1. **挂载本地通知能力**：
   - 在 `AgentLensHTTPServer.__init__` 初始化 `self.system_notifier = SystemNotifier(enabled=(self.deploy_mode != "cloud"))`；
   - 创建 `WebhookNotifier(..., on_browser_alert=self._broadcast_alert_event, system_notifier=self.system_notifier, allow_system=(self.deploy_mode != "cloud"))`；
   - 在启动时调用 `self.webhook_store.ensure_builtin_local_channels()`。
2. **SSE 广播 `event: alert_triggered`**：
   - 复用现有 `/api/ingest/events` 的 `publish_ingest_event({"type": "alert_triggered", "test": bool(...), "alert": payload["alert"], "sound": ..., "route": "#/chats/<cid>?turn=<N>"或"#/alerts"})`；
   - 无新增 WebSocket 或长轮询接口，与已有 SSE 保活和断线重连完全复用。
3. **API 兼容性升级（均保留既有 `admin` 权限校验）**：
   - `GET /api/webhooks`：返回 `channels`（含 `channel`、`sound`、`global_trigger`、`system_available`: `deploy_mode != "cloud"`）并保留 `webhooks` 兼容字段；
   - `POST /api/webhooks`：支持创建/更新 `webhook` / `browser` / `system` 三类渠道；`deploy_mode == "cloud"` 下创建或启用 `system` 返回 `403`；
   - `POST /api/webhooks/<id>/test`：按渠道类型分发测试（`cloud` 模式下测 `system` 返回 `403`）；
   - `DELETE /api/webhooks/<id>`：允许删除自定义目标（内置 `default-browser` / `default-system` 仅建议禁用，若删除返回提示或允许重建）。

---

## 阶段三：前端通知消费与 `#/policies` 管理面板（`web_demo/static/app.js` / `app.css`）

### 改动文件
- 修改 `web_demo/static/app.js`
- 修改 `web_demo/static/app.css`

### 关键实现
1. **SSE 监听与通知分发（兼容浏览器 + Tauri 桌面端）**：
   - 在现有 `EventSource("/api/ingest/events")` 上新增 `addEventListener("alert_triggered", ...)`；
   - 维护内存去重集合（按 `alert_id` 去重，测试通知按请求独立展示）；
   - **桌面端判断**：若检测到 `window.__TAURI_INTERNALS__` 或 `window.__TAURI__`，优先调用 `invoke("send_native_notification", { title, body, route })`（避免同时弹两次浏览器 + 系统弹窗）；
   - **纯浏览器端**：检查 `Notification.permission === "granted"` 后弹出 `new Notification(title, { body, tag: session_id + ":" + policy_id, icon: "/static/..." })`，绑定 `onclick`：`window.focus()` 并跳转 `route`（优先 `#/chats/<session_id>?turn=<N>`，否则 `#/alerts`）；
   - 同时联动更新侧栏 `#alertsBadge` 计数与页内轻量 Toast。
2. **`#/policies` 通知渠道管理区升级**：
   - 标题升级为「通知渠道管理（Webhook / 浏览器通知 / 系统原生通知）」；
   - 顶部置顶两张快捷开关卡片：
     - **浏览器通知（`default-browser`）**：开关、最低严重度、提示音开关、当前权限状态徽标（`已授权 / 未授权 / 已阻止`）、「授权并测试」按钮；
     - **系统原生通知（`default-system`）**：开关、最低严重度、提示音开关、「发送测试通知」按钮；云端模式下灰显并标注「仅本地/桌面端可用」；
     - 在 Tauri 桌面端自动提示「已接入原生桌面通知（带应用图标）」。
   - 下方保留自定义 HTTP Webhook 列表、新增/编辑/删除与签名测试发送。

---

## 阶段四：Tauri v2 桌面端原生通知集成（`desktop/src-tauri/`）

### 改动文件
- 修改 `desktop/src-tauri/Cargo.toml`：新增 `tauri-plugin-notification = "2"`
- 修改 `desktop/src-tauri/capabilities/default.json`：添加 `"notification:default"` 权限
- 修改 `desktop/src-tauri/src/lib.rs`：
  - 注册 `.plugin(tauri_plugin_notification::init())`；
  - 新增 `#[tauri::command] fn send_native_notification(app: AppHandle, title: String, body: String, route: Option<String>) -> Result<(), String>`：
    - 使用 `app.notification().builder().title(title).body(body).show()` 弹出带 AgentLens 应用图标的原生系统通知；
    - 避免前端与 Python `system` 渠道在桌面端重复弹出（桌面端可自动优先走 Tauri 原生通道，Python `system` 通道仅在非桌面端或无打开窗口时生效——通过前端/后端约定标记 `AGENTLENS_DESKTOP_NATIVE_NOTIFY` 或在桌面端默认开启 `browser` 由 Tauri 桥接、用户也可按需开关 `system`）。
  - 可选：在启动时检测通知权限并向前端暴露 `notification_permission_state` 状态查询命令。

---

## 验证清单

1. Python 单元与集成测试：
   ```bash
   .venv/bin/python -m unittest -v tests/test_notifications.py tests/test_enforcement_and_alerts.py tests/test_guard_check_api.py tests/test_cloud_mode.py
   ```
   覆盖：脱敏载荷、30s 节流、`shell=False` 参数化命令、macOS/Linux/Windows 分支 mock、SSE `alert_triggered` 广播、全局 `min_severity` 触发、cloud 模式禁用 `system`（403）、`webhook` 留空保留原 secret。
2. 前端语法检查：
   ```bash
   node --check web_demo/static/app.js
   ```
3. 桌面端 Rust 编译检查（若本机已安装 Rust/Cargo）：
   ```bash
   cd desktop/src-tauri && cargo check
   ```
4. 实机验证：在当前 macOS 上触发一次「发送测试通知」，确认浏览器通知与 macOS 系统通知中心均正常弹出且内容已脱敏、点击可跳转对应页面。
