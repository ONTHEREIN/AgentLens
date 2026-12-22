# AgentLens 审计台账号系统实施计划

关联设计文档：`docs/superpowers/specs/2026-12-17-account-system-design.md`  
日期：2026-12-17

## 实施总览

按“存储与核心认证 → 服务端鉴权与身份绑定 → 前端界面 → 测试与回归验证”四个阶段推进，每个阶段可独立验证，确保零新增第三方依赖（`requirements.txt` 保持不变）。

---

## 阶段一：核心账号与会话存储模块（`agentlens/auth.py` + `.gitignore`）

### 改动文件
- 修改 `.gitignore`：加入 `.local/`（隔离本地 SQLite 账号库，防止凭证入库）。
- 新增 `agentlens/auth.py`：基于标准库 `sqlite3`、`hashlib.scrypt`、`secrets`、`hmac` 实现 `AuthStore`。
- 新增 `tests/test_auth_store.py`：纯单元测试覆盖存储与生命周期逻辑。

### 关键实现点
1. **Schema 与初始化**：
   - `users` 表（`id`, `username` 小写唯一, `display_name`, `password_hash`, `role`, `status`, `must_change_password`, `created_at`, `updated_at`, `approved_by`, `approved_at`）。
   - `sessions` 表（`token_hash` 主键, `user_id` 外键级联删除, `created_at`, `expires_at`）。
   - 自动建父目录，开启 `WAL` 与 `foreign_keys=ON`，配合 `threading.RLock` 保护写事务。
2. **密码与会话**：
   - `hash_password(password)` / `verify_password(password, stored)`：`scrypt` + 16 字节随机盐 + `hmac.compare_digest`；校验最短 8 位。
   - `create_session(user_id)` 返回明文随机 token，库内只存 `sha256(token)`；`get_user_by_session(token)` 联查 `sessions JOIN users`，校验未过期且 `status == 'active'`，返回最新角色；惰性清理过期会话。
   - `delete_session(token)` / `revoke_user_sessions(user_id, keep_token=None)`。
3. **生命周期接口**：
   - `needs_setup() -> bool`
   - `register(username, display_name, password)`：在写事务内原子判断是否无用户——首个账号直接 `admin + active`，后续账号 `viewer + pending`。
   - `authenticate(username, password)`：区分“账号或密码错误”（401）、“待审核”（403）、“已禁用”（403）。
   - `approve_user(user_id, role, approver_id)` / `reject_user(user_id)` / `update_role(user_id, role)` / `update_status(user_id, status)` / `reset_password(user_id, new_password)` / `change_password(user_id, old_password, new_password, keep_token=None)` / `list_users()`。
   - 防呆约束：禁止禁用或降权系统中最后一个 `active` 的 `admin`。
4. **CLI 入口**：`python -m agentlens.auth create-admin --db ... --username ... --display-name ...`（交互或参数传入密码），方便无界面初始化。

### 阶段验证
```bash
.venv/bin/python -m unittest tests/test_auth_store.py
```

---

## 阶段二：服务端鉴权、角色拦截与身份绑定（`web_demo/server.py` + `agentlens/audit.py`）

### 改动文件
- 修改 `agentlens/audit.py`：`make_label()` 支持可选 `reviewer_id` 字段（兼容旧 `labels.jsonl`）。
- 修改 `web_demo/server.py`：接入 `AuthStore`、Cookie 鉴权中间件、认证与成员管理接口、身份自动注入。

### 关键实现点
1. **服务初始化与参数**：
   - 新增默认路径 `AUTH_DB = ROOT / ".local" / "auth.db"`。
   - `AgentLensHTTPServer.__init__` 增加 `auth_db: Path | None = None` 与 `secure_cookie: bool = False`，挂载 `self.auth = AuthStore(auth_db or AUTH_DB)`。
   - `main()` 增加 `--auth-db` 与 `--secure-cookie` CLI 参数。
2. **Cookie 与鉴权辅助方法**：
   - `_current_user()`：从 `Cookie: al_session=...` 读取会话并返回当前活跃用户（或 `None`）。
   - `_require_role(min_role)`：角色等级 `viewer(1) < reviewer(2) < admin(3)`；未登录返回 `401`，权限不足返回 `403`。
   - `_set_session_cookie(token)` / `_clear_session_cookie()`：固定 `HttpOnly; Path=/; SameSite=Lax`，在 `self.server.secure_cookie` 或请求头 `X-Forwarded-Proto: https` 时加 `Secure`。
3. **新增接口**：
   - 公开：`GET /api/auth/me`、`POST /api/auth/login`、`POST /api/auth/register`、`POST /api/auth/logout`。
   - 已登录（`viewer`+）：`POST /api/auth/password`。
   - 管理员（`admin`）：`GET /api/users`、`POST /api/users/<id>/approve`、`POST /api/users/<id>/reject`、`POST /api/users/<id>/role`、`POST /api/users/<id>/status`、`POST /api/users/<id>/reset-password`。
4. **现有接口权限收口与身份注入**：
   - `GET /api/health` 与静态资源保持公开。
   - `GET /api/settings`、`POST /api/settings`、`POST /api/settings/test` 收口为 `admin`。
   - 其他所有业务 `GET /api/*` 收口为 `viewer`。
   - `POST /api/reviews` 收口为 `reviewer`：遍历 `batch`，强制覆写 `item["reviewer"] = user["display_name"]` 与 `item["reviewer_id"] = user["username"]`。
   - `POST /api/queues*` 收口为 `reviewer`。
   - `POST /api/defects/<id>/approve` 收口为 `admin`：强制覆写 `payload["by"] = user["display_name"]` 并在 `approve_defect` 中记录可选 `by_username: user["username"]`。
   - `POST /api/run` 与 `POST /api/runs/<id>/name` 收口为 `admin`。

### 阶段验证
```bash
.venv/bin/python -m unittest tests/test_auth_api.py
```

---

## 阶段三：前端登录门禁、角色可见性与成员管理（`web_demo/static/`）

### 改动文件
- 修改 `web_demo/static/index.html`：增加未登录全屏挂载容器 `#authGate`、侧边栏「成员」导航项（含待审核徽标 `#usersBadge`，默认 hidden）、侧边栏底部当前用户卡片/操作区。
- 修改 `web_demo/static/app.js`：登录门禁、401 统一拦截、角色权限控制、成员管理页、表单去手填。
- 修改 `web_demo/static/app.css`：登录/注册卡片、账号状态标签与成员管理表样式（沿用现有设计语言）。

### 关键实现点
1. **启动门禁与 401 处理**：
   - 初始化前先请求 `GET /api/auth/me`；未登录时隐藏 `#shell` 并渲染 `#authGate`（登录 / 注册 Tab 切换；若 `needs_setup === true`，默认聚焦注册并提示首个注册即为管理员）。
   - 登录成功后隐藏 `#authGate`、显示 `#shell`，刷新权限 UI 并进入原 URL hash（保留 `peek=` 参数）。
   - `api()` / `post()` 收到 `401` 时清空 `S.user` 并切回 `#authGate` + toast 提示。
2. **权限可见性与只读身份展示**：
   - `viewer`：隐藏标注提交按钮与建队列入口；只读浏览。
   - `reviewer`：标注抽屉移除 `#reviewer` 输入框和 `al.reviewer` 本地存储，改为只读展示当前登录人姓名；隐藏缺陷审批表单、发起运行、重命名运行与 `#settingsBtn`；`#modeBtn` 改为只读模式指示。
   - `admin`：展示「成员」导航（`#/users`）及待审核数徽标；缺陷审批表单移除 `by` 输入框，改为只读展示当前审批人；保留 `#settingsBtn` 与全部写操作。
3. **成员管理页（`#/users`）与个人改密弹窗**：
   - 展示待审核队列（支持选择角色后点击“通过”，或“拒绝”）和全部成员表（改角色、启用/禁用、重置密码弹窗）。
   - 侧边栏底部提供“修改密码”弹窗和“退出登录”按钮。

---

## 阶段四：测试适配与全量回归验证

### 改动文件
- 新增 `tests/test_auth_api.py`：端到端 HTTP 鉴权测试（覆盖未登录 401、首个管理员引导、自助注册 pending 拦阻、管理员审核/拒绝/改角色/禁用/改密/重置密码、三角色权限矩阵、`/api/settings*` 非管理员 403、身份字段防伪造、禁用/改密即时踢下线、最后一个 admin 保护）。
- 修改 `tests/test_defects_api.py`：为测试 server 传入临时 `auth_db`，在 `setUp()` 中注册测试管理员并携带登录 Cookie；补充验证审批 `by` 字段由登录人自动写入而非前端手填。
- 修改 `tests/test_settings_api.py`：为测试 server 传入临时 `auth_db`，以管理员身份携带 Cookie 调用 `/api/settings*`，并补充非管理员返回 `403` 的断言。

### 回归验证命令
```bash
.venv/bin/python -m unittest discover -s tests -p "test_*.py"
```
并用临时目录启动审计台手工走查完整前端流程（首个管理员注册 → 退出 → 新成员注册 pending → 管理员审批为 reviewer → reviewer 标注并验证只读身份与无审批/设置权限 → 禁用账号验证即时下线）：
```bash
tmp=$(mktemp -d)
.venv/bin/python web_demo/server.py --labels "$tmp/labels.jsonl" --queues "$tmp/queues.json" --loops "$tmp/loops" --auth-db "$tmp/auth.db"
```
