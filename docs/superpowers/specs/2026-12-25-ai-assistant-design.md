# AgentLens 内置 AI 助手设计方案

**日期**：2026-12-25  
**状态**：待评审  
**适用范围**：`agentlens/assistant/`（新增）、`web_demo/server.py`、`web_demo/static/`、`tests/`

---

## 1. 背景与目标（Intent & Why）

AgentLens 目前已具备完整的评测运行、缺陷归因、人工复核、运行时告警、策略治理、系统设置和用例集管理能力，但这些信息分散在多个页面与接口中。操作人员在日常排查与迭代时，通常需要反复在「体检概览 → 评测记录 → 缺陷定位 → 用例集 → 设置」之间切换：先人工汇总失败原因与高危告警，再手动编写 YAML 用例、拆分用例集或调整系统设置。

引入内置 AI 助手的核心目的，是把**“信息汇总 → 问题诊断 → 落地变更”**串联成一条在审计台内完成的闭环工作流：
- 助手能够感知用户当前正在查看的页面与对象上下文，按需跨模块查询真实数据并给出有据可查的诊断结论；
- 当诊断出需要修改系统设置、新建子用例集或补充测试用例时，助手可以直接生成经过强校验的变更提案，经用户一键确认后安全落盘并立即生效。

---

## 2. 目标、非目标与反目标

### 目标（Goals）
1. **全局与上下文感知的信息汇总**：支持总结体检概览、对比历史评测、归纳失败归因分布、汇总缺陷闭环与未处置告警，所有结论均引用真实 `run_id` / `case_id` / `alert_id` / 指标数据。
2. **问题定位与建议**：能够结合 trace、规则/LLM 裁判结果、策略告警指出根因（如智能体缺陷、用例过严、策略误报或覆盖盲区）并给出可执行建议。
3. **受控的变更执行（核心聚焦：写用例集 + 调护栏策略）**：支持通过对话提议并执行：
   - **编写与迭代用例集**（核心）：新增子用例集（空建或从现有用例集拆分）、批量新增/更新测试用例（先过 `Case.model_validate` 强校验再呈给用户确认）；
   - **调整与回滚护栏策略**（核心）：查看单条策略完整定义与历史版本、新增或修改策略规则/动作/阈值/启用状态（先过 `Policy.model_validate` 与正则校验，展示规则/开关前后对比）、按版本号回滚策略；
   - 修改系统设置（运行模式、`judge`/`assistant` 模型名、Base URL、协议等非密钥项，1:1 对齐 `/api/settings`）；
   - 发起评测任务（复用现有异步任务机制）；
   - 处置告警状态。
4. **安全与权限对齐**：严格沿用 AgentLens 现有 RBAC（`viewer` / `reviewer` / `admin`），写操作全部走两阶段确认，不越权、不破坏本地文件、不泄露密钥。
5. **零新增依赖**：沿用 Python 标准库 + 现有 `pydantic`/`PyYAML` 与前端原生 JS/CSS，不引入外部构建链或重型 SDK。

### 非目标（Non-Goals）
- 不做完全无人值守的自动修改（所有写操作必须人工点击确认）。
- 不允许通过助手对话读取或修改明文 API Key（防止密钥进入会话日志或被发送给第三方 LLM）。
- 不在本期接入外部 Coding Agent CLI 或替代现有 MCP Server（但工具层设计保持解耦，方便后续按需暴露给 MCP）。
- 不在离线演示数据之外主动把含 `meta.account == "real"` 的本地真实账号 trace 自动发给外部模型。

### 反目标（Anti-Goals）
- **幻觉式汇总**：在未调用查询工具获取实时数据时，凭空编造通过率、失败数量或用例 ID。
- **写坏本地仓库**：绕过 `Case.model_validate` 或 `suite_ops` 路径边界校验直接写文件，导致 `reload_suites()` 失败。
- **干扰主界面**：助手面板与现有 trace 抽屉互相遮挡、破坏 URL 筛选状态或拖慢页面首屏加载。

---

## 3. 技术约束与安全红线

1. **技术栈约束**：
   - 后端基于 `web_demo/server.py`（Python `ThreadingHTTPServer`），流式输出沿用已有的 SSE（`text/event-stream; charset=utf-8`）模式；
   - 前端基于 `web_demo/static/index.html`、`app.js`、`app.css`，无打包器、无 CDN，Markdown 渲染复用 `app.js` 中现有的 XSS 安全 `renderMd()`。
2. **模型与协议约束**：
   - 复用现有三协议体系（`completion` / `response` / `anthropic`）及 `cloud.validate_outbound_url` SSRF 防护；
   - 新增独立配置 `.env.assistant`（前缀 `AGENTLENS_ASSISTANT_`，已被 `.gitignore` 覆盖模式 `.env.*` 或需显式加入 `.gitignore`），未配置时自动回退复用 `.env.judge`（`AGENTLENS_JUDGE_`）。
- **权限与隐私约束**：
   - 助手所有接口均需登录；会话历史按 `user_id` 严格隔离；
   - 只读工具默认对 `viewer` / `reviewer` / `admin` 开放，但 `get_settings` 严格对齐 `GET /api/settings`，仅限 `admin` 调用（避免向非管理员暴露 `base_url` 或 `key_hint`）；
   - 写入提案按目标接口权限分级：告警状态处置需 `reviewer+`，改设置 / 建用例集 / 增改用例 / 触发评测需 `admin`；
   - 非 `admin` 用户即使在对话中要求改设置或建用例集，后端既不向模型暴露对应写入工具，也会在确认接口二次鉴权拒绝；
   - 工具层永不返回 API Key 明文；对 `meta.account == "real"` 的数据在所有只读工具（`get_run_detail` / `get_trace` / `list_defects` 等）中**硬性过滤跳过**，绝不外发至远端 LLM；对 `meta.sensitive_redacted` 标记的敏感内容，复用现有 `_redact_detail_for_user` / `_redact_row_for_user` 逻辑脱敏后再送给模型（包括 `admin` 发起的对话，防止敏感原始载荷外泄）。
4. **运行模式（`offline` / `live`）边界（设计决策）**：
   - `server.runtime_mode`（`offline` / `live`）控制的是**评测回放与裁判缓存策略**；AI 助手属于用户显式发起的对话请求，因此**在 `offline` 和 `live` 模式下均可调用已配置的助手/裁判模型**（否则默认离线启动时助手无法使用）。前端在 `offline` 模式下会在助手面板顶部轻提示「当前为离线回放模式，对话将调用已配置的模型接口」。

---

## 4. 方案选型（Approaches）

在确定设计前评估了三种落地路径：

| 方案 | 核心思路 | 优点 | 缺点 / 权衡 |
|---|---|---|---|
| **方案 A（已选）**：服务端 Tool-Calling 编排 + 写操作两阶段确认 | 在审计台新增侧边对话面板，后端 `agentlens/assistant/` 实现多协议 Tool-Calling 循环；只读工具自动调用，写入工具生成已校验的「确认卡片」，用户点击确认后落盘并热刷新。 | 支持跨页多步排查与“分析→建用例集”连贯闭环；零新增依赖；写入安全可控、与 RBAC 天然对齐。 | 需实现 OpenAI / Anthropic 多协议 Tool-Calling 适配，以及前端对话流与确认卡片组件。 |
| **方案 B**：单轮上下文注入 + 预设技能 | 不做多轮 Tool Loop，后端把当前页摘要塞入 Prompt，复用 `_call_llm_json` 单次返回分析与建议动作。 | 改动最小、延迟与 token 可控、无需 tool calling 适配。 | 无法按需下钻查具体 trace、对比历史运行或检查现有用例结构，跨页复杂问题容易答非所问。 |
| **方案 C**：扩展 MCP Server 并桥接外部 Agent 进程 | 扩展 `agentlens/mcp_server.py` 并由后端桥接外部 CLI Agent。 | 工具可同时复用给外部 IDE/CLI。 | Web 端流式状态、多用户 RBAC 隔离与“写前点确认”审批链路过重，引入外部进程依赖。 |

**选型结论**：采用 **方案 A**。核心诉求包含跨模块信息汇总、问题定位以及受控的配置/用例变更，需要模型按需多步查询再提出精准变更；同时后端工具函数保持与 HTTP handler 解耦，未来有需要时可平滑复用到 MCP Server。

---

## 5. 架构与模块设计

### 5.1 后端模块划分：`agentlens/assistant/`

新增独立包 `agentlens/assistant/`，职责清晰分离：

1. **`agentlens/assistant/config.py`**
   - 解析助手模型配置：优先读取 `.env.assistant`（`AGENTLENS_ASSISTANT_API_KEY` / `MODEL` / `BASE_URL` / `PROTOCOL`），若未配置完整（缺 key 或 model）则自动回退读取 `.env.judge`（`AGENTLENS_JUDGE_*`）。
   - 返回当前生效来源标记：`source = "assistant" | "judge_fallback" | "unconfigured"`，供前端展示状态提示。
2. **`agentlens/assistant/llm_client.py`**
   - 纯标准库 HTTP 客户端，支持 `completion`（OpenAI `/chat/completions` + `tools`）、`response`（OpenAI `/responses` + `tools`）与 `anthropic`（`/messages` + `tools` / `tool_use` / `tool_result`）。
   - 统一封装为内部消息与响应结构：`AssistantTurn(text, tool_calls, usage, finish_reason)`，屏蔽三协议差异。
   - 支持流式输出文本增量（SSE 解析）或非流式回退（当上游不支持流式 tool call 时优雅降级）。
3. **`agentlens/assistant/store.py`**
   - 轻量 SQLite 存储，默认路径 `.local/assistant.db`（参考 `agentlens/auth.py` 的线程锁 + `safe_chmod` 规范，不入库）。
   - 三张表：
     - `assistant_sessions(id, user_id, title, created_at, updated_at)`
     - `assistant_messages(id, session_id, role, content, tool_events_json, action_ids_json, created_at)`
     - `assistant_pending_actions(id, session_id, user_id, action_type, title, summary, preview_json, payload_json, required_role, status, result_json, created_at, expires_at, resolved_at, resolved_by)`
   - `status` 状态机：`pending` → `executed` | `rejected` | `failed` | `expired`（默认 30 分钟过期）。
4. **`agentlens/assistant/tools.py`**
   - 定义所有内置工具的 JSON Schema、所需角色与执行函数，直接调用现有领域模块（`audit.py`、`suite_ops.py`、`registry.py`、`policy/`、settings 读写函数等），通过注入的 `AssistantContext`（持有 `server` 引用或服务适配器）访问当前运行时状态，便于单元测试 mock。
   - 统一做输出体积限制（单工具结果上限 12KB JSON，超长列表自动截断并附 `truncated: true, total: N` 提示）。
5. **`agentlens/assistant/engine.py`**
   - ReAct / Tool-Calling 编排循环：
     - 系统提示词注入：角色定位、严格基于工具数据的原则、引用真实 ID 规范、当前用户角色、以及前端传来的 `page_context`（当前路由、被测对象、run_id、case_id、suite_id、筛选条件等）。
     - 按当前用户角色过滤可见工具集合（非 `admin` 看不到 `admin` 写入提案工具）。
     - 最多执行 `MAX_TOOL_STEPS = 8` 轮工具调用，单次对话总超时 `180s`。
     - 当模型调用**只读工具**时，立即执行并将结果回填给模型继续推理；
     - 当模型调用**写入提案工具**时，不落盘，先执行业务与 Schema 预校验：
       - 若校验失败，将具体校验错误作为 `tool_result` 返回给模型，允许模型自我修正；
       - 若校验通过，写入 `assistant_pending_actions`（状态 `pending`），向前端发射 `action_proposal` 事件，并将 `{"status": "proposed", "action_id": "..."}` 返回给模型，由模型向用户解释变更内容并等待用户点击确认。

---

### 5.2 内置工具清单（MVP）

#### A. 只读工具（自动执行；除标注 `admin` 外，`viewer` 及以上均可用）
| 工具名 | 最低角色 | 作用 | 复用底层 |
|---|---|---|---|
| `get_overview` | `viewer` | 获取指定被测对象的体检概览、通过率走势、门禁结论、维度热力图 | `audit` / `server._overview_payload` |
| `list_runs` | `viewer` | 列出最近评测运行（支持按 `target`、正式/临时过滤） | `server._runs_payload` |
| `get_run_detail` | `viewer` | 获取单次运行的指标、失败用例列表、归因层分布与各维度统计（过滤 `meta.account == "real"` 并脱敏敏感行） | `audit.run_detail` + `_redact_row_for_user` |
| `get_trace` | `viewer` | 查看单条 trace 的工具调用、观测摘要、规则与 LLM 裁判结论（硬性跳过 `meta.account == "real"`，脱敏 `sensitive_redacted`） | `server._trace_payload` + `_redact_detail_for_user` |
| `list_defects` | `viewer` | 获取缺陷清单及闭环进度（过滤 `meta.account == "real"`） | `server._defects_payload` |
| `list_alerts` | `viewer` | 查询运行时安全告警统计与明细（支持按状态/严重级别过滤） | `AlertStore` |
| `list_suites` | `viewer` | 列出所有用例集与子用例集（含 `agent_id`、目录、用例数量） | `server.suite_specs` |
| `list_suite_cases` | `viewer` | 查看指定用例集的用例摘要列表或单条用例 YAML | `suite_ops.list_suite_cases` |
| `list_policies` | `viewer` | 列出所有安全策略摘要、规则数、动作与开关状态 | `PolicyStore.list_policies` |
| `get_policy` | `viewer` | 查看单条护栏策略的完整 YAML/JSON 定义与历史版本列表 | `PolicyStore.get_policy` / `list_versions` |
| `get_settings` | `admin` | 获取脱敏后的当前全局设置（运行模式 + `judge`/`assistant` 配置状态/模型名/协议，不含 API Key） | `settings_payload` |

#### B. 写入提案工具（两阶段确认，不直接落盘）
| 工具名 | 最低角色 | 预校验与预览内容 | 确认后执行动作 |
|---|---|---|---|
| `propose_update_settings` | `admin` | 1:1 对齐 `/api/settings`（遵循 `test_settings_api.py` 约束，不含 `agent`）：校验 `mode`（`offline`/`live`）以及 `target`（`judge`→`.env.judge` / `assistant`→`.env.assistant`）的 `model`/`base_url`/`protocol`（`base_url` 过 SSRF 校验）；**拒绝任何 `api_key` 字段**。预览展示「变更前 → 变更后」字段对比。 | 加 `SETTINGS_LOCK` 写入对应 `.env.*` 或更新 `runtime_mode`。 |
| `propose_upsert_policy` | `admin` | 校验策略 JSON/YAML 符合 `Policy.model_validate`（含 `policy_id` 格式、正则编译校验、动作/严重级别合法性），标明「新建策略」还是「更新策略（版本号 +1）」。预览展示策略摘要、启用状态/规则增删/动作变更对比及可折叠完整 YAML。 | 调用 `PolicyStore.save_policy(..., actor=...)` 原子落盘并刷新策略引擎 snapshot。 |
| `propose_rollback_policy` | `admin` | 校验 `policy_id` 与目标 `version` 均存在。预览展示当前版本与目标版本的规则/动作/开关差异。 | 调用 `PolicyStore.rollback(policy_id, version)` 落盘并刷新策略引擎 snapshot。 |
| `propose_create_suite` | `admin` | 校验 `agent_id` 存在、`id` 合法且未冲突、`cases_dir` 在仓库目录内；若附带 `source_suite_id` + `case_ids`，校验源用例均存在；若附带初始 `cases`，逐条过 `parse_case_payload` 强校验。预览展示新用例集元数据与用例清单。 | 调用 `registry.add_sub_suite`，可选 `transfer_cases` / `create_case_in_suite`，随后 `server.reload_suites()`。 |
| `propose_upsert_cases` | `admin` | 校验目标 `suite_id` 存在，所有待新增/更新的用例逐条过 `parse_case_payload`（`Case.model_validate` + `CASE_ID_RE`），标明每条是「新增」还是「覆盖更新」。预览展示用例摘要与可折叠 YAML。 | 逐条调用 `create_case_in_suite` / `update_case_in_suite`，随后 `server.reload_suites()`。 |
| `propose_trigger_run` | `admin` | 1:1 对齐 `POST /api/run`：校验 `suite_id`、共享用例集必填 `agent_id`、可选 `case_ids`、`llm_judge`、`record`、`name`；**沿用当前全局 `server.runtime_mode`**（不引入独立 per-run mode，若需切换模式先提议 `propose_update_settings`）。预览明确标注当前运行模式与评测范围。 | 复用现有异步任务队列启动 `/api/run` 逻辑并返回 `job_id`。 |
| `propose_update_alerts` | `reviewer` | 校验 `alert_ids` 均存在、目标状态在 `ALERT_STATUSES` 内。预览展示受影响告警列表与目标状态。 | 批量更新告警状态并记录操作人。 |

---

### 5.3 HTTP API 与 SSE 协议（`web_demo/server.py`）

#### 新增接口
- `GET /api/assistant/config`（需登录）
  - 返回：`{ enabled, configured, model_source, model_name, can_propose_admin_actions, can_propose_review_actions }`。
- `GET /api/assistant/sessions`（需登录）
  - 返回当前用户的会话列表（按 `updated_at` 倒序，含 `id`, `title`, `updated_at`, `pending_action_count`）。
- `POST /api/assistant/sessions`（需登录）
  - 创建新会话，返回会话对象。
- `GET /api/assistant/sessions/{session_id}`（需登录且为会话所有者）
  - 返回会话详情、历史消息与关联的 `actions` 当前状态。
- `DELETE /api/assistant/sessions/{session_id}`（需登录且为会话所有者）
  - 删除会话及关联消息/待确认提案。
- `POST /api/assistant/sessions/{session_id}/messages`（需登录且为会话所有者）
  - 请求体：`{ "content": "...", "page_context": { "route": "runs", "target": "dsh", "run_id": "...", "case_id": "...", "suite_id": "...", "attach": true } }`
  - 响应：`Content-Type: text/event-stream; charset=utf-8`，事件类型：
    - `event: status` — `{"text": "正在查询最近评测记录..."}`
    - `event: tool_call` — `{"step": 1, "name": "get_run_detail", "label": "读取运行详情"}`
    - `event: tool_result` — `{"step": 1, "name": "get_run_detail", "ok": true, "summary": "共 24 条用例，失败 4 条"}`
    - `event: delta` — `{"text": "..."}`（文本流式增量）
    - `event: action_proposal` — `{ action 完整预览对象 }`
    - `event: done` — `{"message_id": "...", "title": "会话标题"}`
    - `event: error` — `{"message": "..."}`
- `POST /api/assistant/actions/{action_id}/confirm`（需登录 + 会话所有者 + 满足 `action.required_role`）
  - 校验 `status == "pending"` 且未过期 → 二次校验目标状态无冲突 → 执行动作 → 更新状态为 `executed`（或 `failed`）→ 向会话追加一条系统执行回执消息 → 返回 `{ ok, action, result }`。
- `POST /api/assistant/actions/{action_id}/reject`（需登录 + 会话所有者）
  - 标记提案为 `rejected`，向会话追加一条简短取消记录，返回 `{ ok, action }`。

#### 现有接口扩展
- `GET /api/settings` & `POST /api/settings`：新增 `assistant` 配置段（对应 `.env.assistant`，前缀 `AGENTLENS_ASSISTANT_`），并同步扩展 `/api/settings/test` 与 `/api/settings/models` 支持 `target="assistant"`。

---

### 5.4 前端交互设计（`web_demo/static/`）

1. **入口与布局**
   - 左侧导航底栏（`settingsBtn` 上方）新增「AI 助手」按钮，支持快捷键 `⌘J` / `Ctrl+J` 开关；移动端顶栏增加图标入口。
   - 右侧独立面板 `#assistantPanel`（默认宽 `420px`，桌面端可拖动或固定宽度滑出），与现有 `#drawer`（trace 抽屉）互斥：打开 trace 抽屉时自动收起助手（保留会话状态不丢失），点击助手内引用的 `run_id` / `case_id` 链接可直接跳转对应视图或打开 trace 抽屉。
2. **上下文感知与快捷入口**
   - 输入框上方展示「上下文胶囊」（如 `附带上下文：评测记录 · dsh · run-20261225`），可点击 `×` 临时取消附带。
   - 新会话空白页按当前页面路由展示 2~3 个一键提示词芯片（突出写用例集与调护栏策略）：
     - 体检概览：`汇总当前健康度与主要风险` / `根据薄弱维度补写测试用例子集`
     - 评测记录 / 缺陷定位：`归纳失败根因分布` / `针对当前失败生成补充用例集`
     - 用例集：`帮我编写一组新的边界测试用例子集` / `检查用例覆盖盲区并补齐用例`
     - 告警中心：`汇总未处置高危告警` / `根据最近误报或漏报调整护栏策略`
     - 策略与场景：`检查当前护栏策略并建议规则优化` / `新增一条敏感操作拦截护栏策略`
3. **消息流与确认卡片**
   - 每条助手回复包含三部分：
     1. 折叠式「查询过程」条（展示调用了哪些只读工具及耗时/状态，默认折叠，出错或进行中展开）；
     2. 回答正文（复用 `renderMd()` 渲染表格、列表与代码块）；
     3. 若包含写入提案，在正文下方渲染「待确认操作卡片」：明确标示操作类型、影响范围、变更 diff 或可折叠 YAML 预览，底部提供「确认执行」「取消」按钮。
   - 点击「确认执行」后：卡片展示执行中状态 → 成功后变为绿色「已执行」徽标，并按动作类型给出直达按钮（如「查看用例集」「查看评测进度」「打开设置」）并触发当前页面数据刷新。
   - 若模型未配置，面板顶部显示引导横幅，提供「去设置配置模型」按钮（`admin` 可直接打开设置弹窗并切到「助手模型」Tab）。
4. **设置弹窗扩展**
   - 在现有设置弹窗中新增「助手模型」配置区域，注明「留空时自动复用裁判模型配置」，支持「测试连接」与「拉取模型列表」。

---

## 6. 异常处理与边界情况

1. **状态漂移与重复确认**：`confirm` 接口在事务/锁内检查 `status == "pending"` 并先原子置为 `executing`（防止前端双击重复执行）；若目标用例 ID 已在等待期间被他人创建，则失败并返回清晰原因，不静默覆盖。
2. **上下文窗口控制**：历史消息发送给模型时保留最近 12 条消息（过早的 `tool_result` 仅保留摘要），单条工具返回严格裁剪至 12KB，防止长对话触发上游 token 上限。
3. **上游不支持原生 Tool Calling 或流式中断**：若请求失败或流中途断开，保留已生成的工具状态并向前端发射 `error` 事件，支持用户直接点「重试」。
4. **首轮自动命名**：首轮对话完成后，用用户首条消息截取/提炼作为会话标题（无需额外消耗一次 LLM 调用）。
5. **`.gitignore` 保护**：确认 `.env.assistant` 与 `.local/assistant.db` 均不被 Git 追踪。

---

## 7. 留给实现者决定的事项（Left to the Builder）

以下实现细节可由开发阶段按代码风格自行确定，无需再回溯确认：
- `agentlens/assistant/` 内部具体的辅助函数拆分与类型注解方式；
- SQLite 表索引与建表迁移细节；
- 工具返回 JSON 裁剪时各字段的具体截断优先级；
- 前端 `#assistantPanel` 的 CSS 样式细节、过渡动画与空态图标（遵循 `app.css` 现有设计 token）；
- 单元测试（含 Mock 多协议 LLM 响应、RBAC 权限拒绝、提案过期/重入防护、`Case.model_validate` 自修正闭环）的组织方式。
