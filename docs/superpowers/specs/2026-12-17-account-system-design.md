# AgentLens 审计台账号系统设计文档

日期：2026-12-17  
状态：已确认（Approved）

## 1. 意图与背景

AgentLens 审计台（`web_demo/server.py`）目前是无鉴权的本地 HTTP 服务：任何人打开页面即可浏览全部评测结果、人工标注与线上真实对话（含 `meta.account == "real"` 的本地 trace）；标注时的 `reviewer` 字段（`reviews/labels.jsonl`）和缺陷闭环审批时的 `by` 字段（`reviews/loops/*.json`）均依赖前端手填字符串，缺乏可信身份归属与操作权限边界。

引入账号系统的核心目的是**支持团队协作时的可信身份确认与职责分工**：
- 防止未授权人员访问审计台数据（必须登录后才能查看）；
- 让每条人工标注与缺陷审批自动绑定真实登录身份，不可冒名；
- 通过轻量角色分权，使“浏览—标注—审批/管理”各司其职。

## 2. 目标、非目标与反目标

### 目标
- **全站登录门槛**：除登录/注册相关接口、静态登录页资源与 `/api/health` 外，所有页面数据与 API 均需登录后访问。
- **轻量三角色分权**：`viewer`（只读）、`reviewer`（标注与队列）、`admin`（审批、发起运行、命名运行、成员管理）。
- **自助注册 + 管理员审核**：团队成员可自行提交注册申请，注册后处于 `pending`（待审核）状态；需由 `admin` 审核通过并指定角色后方可登录查看。
- **后端强制身份绑定**：提交标注（`reviewer`）与缺陷审批（`by`）由服务端根据当前登录会话自动写入，忽略前端伪造值。
- **零新增第三方依赖**：继续保持 `requirements.txt` 极简风格，仅使用 Python 标准库（`sqlite3`、`hashlib`、`secrets`、`http.cookies`）。
- **兼容历史数据**：现有的 `reviews/labels.jsonl` 与 `reviews/loops/*.json` 无需迁移即可正常读取展示。

### 非目标
- 多租户数据隔离（团队成员登录后共享同一套评测结果、队列与缺陷数据）。
- 第三方 OAuth / SSO 登录（飞书、GitHub、OIDC 等）。
- 邮件/短信找回密码（改为由 `admin` 重置临时密码，成员登录后自行修改）。
- 细粒度资源级 ACL（如按用例集或单个运行分配权限）。

### 反目标
- **不能破坏“登录后才能看”的门槛**：未登录请求不得返回任何业务数据（概览、运行列表、trace、线上对话、缺陷等）；自助注册后的 `pending` 账号不得登录查看任何业务数据。
- **不能把凭证文件提交进 Git**：账号库（含密码哈希与会话表）必须落在 gitignore 的本地路径，绝不入库。
- **不能引入重型 Web 框架或破坏现有无构建前端**：保持 `web_demo/static/` 原生 HTML/CSS/JS，无打包步骤、无 CDN。

## 3. 约束与现状

- **服务端**：`web_demo/server.py` 基于 Python 标准库 `ThreadingHTTPServer`，单进程多线程，启动时接受 `--host`、`--port`、`--labels`、`--queues` 参数。
- **前端**：`web_demo/static/index.html`、`app.js`、`app.css`，纯静态无构建，使用 hash 路由（`#/overview` 等）和 URL 参数（`peek=...`）。
- **数据落盘**：
  - `reviews/labels.jsonl`、`reviews/queues.json`、`reviews/loops/*.json` 为可提交文件；
  - `results/`、`judgements/local/`、`.env*` 已在 `.gitignore` 中忽略。
- **现有测试**：`tests/test_defects_api.py` 与 `tests/test_settings_api.py` 直接实例化 `AgentLensHTTPServer` 并调用 `/api/defects`、`/api/defects/<id>/approve` 以及 `/api/settings*`。

## 4. 方案对比与选型

我们在设计阶段评估了三种方案：

1. **方案一：零新增依赖 + SQLite + 服务端 Session Cookie（已选定）**
   - 沿用 `ThreadingHTTPServer`，新增 `agentlens/auth.py`，用标准库 `sqlite3` 存 `users` 与 `sessions`，用 `hashlib.scrypt` 存密码哈希，用 `HttpOnly` 随机 Token Cookie 维护服务端会话。
   - **取舍**：零新依赖；SQLite WAL 事务天然解决多线程并发注册/审批的写冲突；服务端会话支持禁用账号、修改密码或降权后**即时踢下线**。缺点是在 `BaseHTTPRequestHandler` 中需手写一小段 Cookie 解析与鉴权分发逻辑。
2. **方案二：零新增依赖 + 本地 JSON 文件 + 签名无状态 Cookie**
   - 账号存 JSON 文件，登录态用服务端 HMAC 签名 Cookie。
   - **取舍**：账号文件人类可读，但无状态 Token 无法在禁用/改密/改角色时立即失效（若每次请求回查文件又退化为有状态），且文件锁并发不如 SQLite 稳妥。
3. **方案三：将 `web_demo/server.py` 迁移到 FastAPI + SQLite**
   - 引入 `fastapi`、`uvicorn` 等新依赖重写 HTTP 层。
   - **取舍**：鉴权依赖注入最规范，但需重写整个服务端与现有测试，改动面远超账号系统本身，违背项目轻量本地工具定位。

**选型结论**：采用**方案一**，兼顾零依赖、并发安全与即时吊销能力。

## 5. 详细设计

### 5.1 存储与数据模型（`agentlens/auth.py`）

- **数据库路径**（建议默认值）：默认放在项目根目录 `.local/auth.db`（同时将 `.local/` 加入 `.gitignore`）；`web_demo/server.py` 新增 `--auth-db` 启动参数，`AgentLensHTTPServer` 构造函数接受可选 `auth_db: Path` 参数，方便本地试用和自动化测试使用临时目录隔离。
- **SQLite 配置**：启用 `PRAGMA journal_mode=WAL;`、`PRAGMA foreign_keys=ON;`，连接设置合理 `timeout`（如 5s），写操作使用事务并配合模块内锁防止多线程竞争。
- **表结构**：
  - `users`：
    - `id` INTEGER PRIMARY KEY AUTOINCREMENT
    - `username` TEXT UNIQUE NOT NULL（登录名，建议校验规则：`^[a-zA-Z0-9._-]{2,32}$`，不区分大小写唯一或统一小写存储，留给实现者定规范并在错误提示中写明）
    - `display_name` TEXT NOT NULL（展示名，1~40 字符，用于写入 `reviewer` / `by` 展示）
    - `password_hash` TEXT NOT NULL（格式如 `scrypt$<n>$<r>$<p>$<salt_hex>$<hash_hex>`）
    - `role` TEXT NOT NULL CHECK (role IN ('viewer', 'reviewer', 'admin'))
    - `status` TEXT NOT NULL CHECK (status IN ('pending', 'active', 'disabled'))
    - `must_change_password` INTEGER NOT NULL DEFAULT 0（管理员重置密码后置 1，登录后提示修改；可选实现）
    - `created_at` TEXT NOT NULL（UTC ISO-8601）
    - `updated_at` TEXT NOT NULL
    - `approved_by` INTEGER REFERENCES users(id)（审核通过的管理员 ID，可为空）
    - `approved_at` TEXT（审核时间，可为空）
  - `sessions`：
    - `token_hash` TEXT PRIMARY KEY（Cookie 中存 32 字节随机 URL-safe token，数据库仅存其 `sha256` 哈希，防止数据库泄露直接冒用会话）
    - `user_id` INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE
    - `created_at` TEXT NOT NULL
    - `expires_at` TEXT NOT NULL（建议默认值：7 天过期）

### 5.2 密码与会话安全（建议默认值）

- **密码哈希**：使用 `hashlib.scrypt`（随机 16 字节盐，使用 `hmac.compare_digest` 常数时间比对）；密码最小长度 8 位。
- **Cookie 属性**：
  - 名称：`al_session`
  - 属性：`HttpOnly; Path=/; SameSite=Lax; Max-Age=604800`
  - `Secure` 标志：当请求头含 `X-Forwarded-Proto: https` 或启动参数显式开启 `--secure-cookie` 时自动附加 `Secure`（保证本机 `http://127.0.0.1:8765` 可用，反代 HTTPS 时自动加严）。
- **即时失效机制**：
  - 每次鉴权查询 `sessions JOIN users`：仅当会话未过期且 `users.status == 'active'` 时有效，并以数据库中的最新 `users.role` 为准（改角色立刻生效）。
  - 禁用账号、管理员重置密码、用户自行改密时，删除该用户所有（或除当前外的）`sessions` 记录。

### 5.3 账号生命周期与引导

1. **首个管理员初始化（防鸡生蛋）**：
   - 当 `users` 表为空时，第一个通过注册接口注册的账号自动成为 `role='admin', status='active'`（在 SQLite 写事务内原子判断，避免并发注册产生两个初始管理员），注册成功后直接创建会话登录。
   - 同时提供 CLI 辅助入口（例如 `.venv/bin/python -m agentlens.auth create-admin` 或子命令），便于无界面或脚本化初始化。
2. **常规自助注册**：
   - 当系统已存在账号时，注册接口创建 `role='viewer', status='pending'` 的账号，**不**签发 Cookie，返回明确提示“注册已提交，请等待管理员审核通过后登录”。
   - `pending` 或 `disabled` 账号尝试登录时，返回 403 并给出明确原因（待审核 / 已禁用）。
3. **管理员成员管理**：
   - 查看成员列表（按状态筛选：待审核 / 已启用 / 已禁用）。
   - **审核通过**：将 `pending` 账号改为 `active`，同时指定角色（`viewer` / `reviewer` / `admin`），记录 `approved_by` 与 `approved_at`。
   - **拒绝申请**：删除或置为 `disabled`（建议直接删除 `pending` 记录，以便填错信息可重新注册）。
   - **变更角色 / 禁用 / 启用**：实时生效；禁止禁用或降权系统中**最后一个处于 `active` 状态的 `admin`**（返回 400）。
   - **重置密码**：`admin` 为指定成员设置新密码（同时清空其现有 session）。
4. **个人账号操作**：
   - 所有已登录用户可查看当前身份、退出登录、修改自己的密码（需校验旧密码）。

### 5.4 角色与接口权限矩阵

#### 公开接口（无需登录）
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查（不暴露业务数据） |
| GET | `/api/auth/me` | 返回 `{authenticated: false, needs_setup: bool}` 或当前用户信息 `{authenticated: true, user: {...}}` |
| POST | `/api/auth/login` | 用户名 + 密码登录，成功下发 `Set-Cookie` |
| POST | `/api/auth/register` | 自助注册（首个账号为活跃 `admin`，后续为 `pending`） |
| POST | `/api/auth/logout` | 清除服务端会话与 Cookie |
| GET | `/` 及静态资源（`index.html`, `app.js`, `app.css`） | 仅前端静态壳，不含任何业务数据 |

#### 需登录接口（未登录统一返回 `401`，权限不足统一返回 `403`）
| 最低角色 | 方法 | 路径 | 说明 |
|---|---|---|---|
| `viewer` | GET | `/api/catalog`, `/api/overview`, `/api/runs`, `/api/runs/<id>`, `/api/chats`, `/api/chats/<id>`, `/api/queue`, `/api/queues`, `/api/trace`, `/api/compare`, `/api/reviews`, `/api/defects` | 所有只读业务数据 |
| `viewer` | POST | `/api/auth/password` | 修改本人密码 |
| `reviewer` | POST | `/api/reviews` | 提交人工标注（后端强制注入当前用户身份） |
| `reviewer` | POST | `/api/queues`, `/api/queues/<id>/items` | 创建队列、抽样、向队列追加条目 |
| `admin` | POST | `/api/defects/<id>/approve` | 缺陷闭环审批（后端强制注入当前用户身份） |
| `admin` | POST | `/api/run` | 发起回放运行 |
| `admin` | POST | `/api/runs/<id>/name` | 给运行起正式名称 |
| `admin` | GET / POST | `/api/settings`, `/api/settings/test` | 查看/修改 `.env.judge`、`.env.agent`、全局运行模式及测试连通性（建议默认值：含敏感密钥与外发请求，仅 `admin` 可用） |
| `admin` | GET | `/api/users` | 查看成员列表（含 `pending` 计数） |
| `admin` | POST | `/api/users/<id>/approve` | 审核通过 `pending` 账号并指定角色 |
| `admin` | POST | `/api/users/<id>/reject` | 拒绝并移除 `pending` 申请 |
| `admin` | POST | `/api/users/<id>/role` | 修改成员角色 |
| `admin` | POST | `/api/users/<id>/status` | 启用/禁用成员 |
| `admin` | POST | `/api/users/<id>/reset-password` | 重置成员密码 |

### 5.5 身份自动绑定与历史数据兼容

- **人工标注（`POST /api/reviews`）**：
  - 后端忽略请求体中前端传入的 `reviewer`，强制写入当前登录用户的 `display_name`（或 `display_name (username)`，建议默认存 `display_name`，同时额外写入 `reviewer_id: user.username` 便于精确去重与追溯）。
  - `agentlens/audit.py` 的 `add_labels` 保留对可选 `reviewer_id` 字段的支持，现有 `labels.jsonl` 历史记录（无 `reviewer_id`）完全兼容。
- **缺陷审批（`POST /api/defects/<id>/approve`）**：
  - 后端忽略请求体中前端传入的 `by`，强制使用当前登录用户的 `display_name` 作为 `by`，同时在审批记录中可选附带 `by_username: user.username`。
  - 现有 `reviews/loops/*.json` 中的历史审批记录照常读取。

### 5.6 前端交互改动（`web_demo/static/`）

- **启动拦截**：页面加载时先请求 `GET /api/auth/me`：
  - 若 `authenticated === false`：隐藏主界面 `.shell`（不发起任何业务 API 请求），展示全屏居中登录/注册卡片；若 `needs_setup === true`，直接引导注册首个管理员账号并提示“尚无账号，首个注册将成为管理员”。
  - 若 `authenticated === true`：正常渲染 `.shell` 并进入原路由逻辑（保留登录后跳回原 URL hash / `peek=` 参数的体验）。
- **401 统一处理**：前端 `api()` / `post()` 封装若收到 `401`，清除本地登录态并切回登录界面，弹出“登录已失效，请重新登录”。
- **侧边栏与权限可见性**：
  - `.nav-foot` 增加当前账号信息区（显示姓名与角色标签）以及“改密”“退出”按钮。
  - `role === 'admin'` 时，主导航增加「成员」入口（`#/users`），带待审核人数徽标（样式复用现有 `#navBadge`）。
  - 对无权限的操作按钮（如 `viewer` 看不到标注提交/新建队列，`reviewer` 看不到缺陷审批表单、发起运行、重命名运行；非 `admin` 隐藏 `#settingsBtn`，`#modeBtn` 仅保留只读模式指示而不弹出设置窗）做前端隐藏或禁用提示；后端仍做最终权威校验。
- **表单去手填**：
  - 标注抽屉移除 `localStorage` 的 `al.reviewer` 手填输入框，改为只读展示“当前标注人：`<display_name>`”。
  - 缺陷审批表单移除 `by` 手填输入框，改为只读展示“当前审批人：`<display_name>`”。

### 5.7 测试与开发兼容

- `tests/test_defects_api.py` 与 `tests/test_settings_api.py` 适配：在 `setUp()` 中为测试 `AgentLensHTTPServer` 指定临时 `auth_db`，注册/初始化测试管理员并携带登录 Cookie 发起请求；同时新增专门的账号与鉴权测试集（覆盖未登录拦截、首个管理员引导、自助注册 pending 拦阻、管理员审核、三角色权限边界、`/api/settings*` 非管理员 `403` 拦阻、禁用/改密即时失效、防移除最后一个管理员、身份字段防伪造）。
- 不在生产默认路径提供跳过鉴权的后门；是否增加仅限显式传入 `--no-auth` 的本机单人调试开关留作可选（建议默认不提供或仅允许绑定 `127.0.0.1` 时使用，避免误部署）。

## 6. 留给实现者的细节

- 登录/注册卡片与成员管理页的具体视觉样式与排版（沿用现有 `app.css` 视觉体系即可）。
- 用户名大小写归一化策略（建议统一转小写存储与比对，保留原始 `display_name`）。
- 过期 `sessions` 记录的惰性清理时机（如登录或鉴权时顺带清理）。
- `/api/users` 新增成员（管理员直接代建）是否顺手一并支持（在已有自助注册之外作为便捷补充）。
