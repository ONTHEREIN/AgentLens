# AgentLens 被测智能体注册表与管理（Agent Registry）技术规格

- **文档版本**：v1.0
- **日期**：2026-12-18
- **约束基线**：Python 3.10+、`pydantic v2`、`PyYAML`、`rich` + Python 标准库（**零新增第三方依赖**）
- **决策确认**：
  1. 配置按目录拆分：`agents/<id>.yaml`
  2. 新增通用 HTTP / OpenAI 兼容适配器（`adapter_type: http`）
  3. 删除默认只删注册配置，提供显式可选开关（需二次确认）清理磁盘关联文件

---

## 1. 目标与核心原则

将 AgentLens 的被测智能体从硬编码在 `cli.py`（`ADAPTERS` / `SUITE_ADAPTERS`）和 `web_demo/server.py`（`SUITES`）中解放出来，升级为**配置驱动、热加载、CLI / Web / MCP 三端统一管理**的注册表机制。

1. **纯文件真相源**：每个被测智能体对应一份 `agents/<id>.yaml`（入 Git）；敏感凭据（API Key）绝不入 Git，统一存在 `.local/agent_secrets.json`（`0600` 权限，已被 `.gitignore` 忽略）或通过 `env:<VAR_NAME>` 引用环境变量。
2. **热加载生效**：在 Web 审计台新增、编辑、停用或删除被测智能体后，立即刷新内存中的 `SUITES` / `case_index` / `suite_of` 并触发 `IndexStore.sync()`，**无需重启服务**。
3. **安全防误删**：默认推荐「停用（`enabled: false`）」；删除默认仅移除 `agents/<id>.yaml`；勾选清理磁盘文件时必须校验 `confirm_id == id` 且路径严格位于仓库子目录内。
4. **零破坏兼容**：现有内置对象（`onegzus`、`library`、`dsh`、`campus_copilot`）无缝迁移为标准配置（`campus_copilot` 标记 `protected: true`）；若 `agents/` 目录不存在，自动回退内置默认定义。

---

## 2. 配置目录与 Schema（`agents/<id>.yaml`）

### 2.1 目录结构

```text
AgentLens/
├── agents/
│   ├── campus_copilot.yaml      # 内置自检桩（protected: true）
│   ├── onegzus.yaml             # 软帮手
│   ├── library.yaml             # 馆藏助手
│   ├── dsh.yaml                 # DeepSeek Harness
│   └── <custom_id>.yaml         # 用户新增的 OTel / HTTP / 自定义对象
└── .local/
    └── agent_secrets.json       # 本地敏感凭据（0600，不入 Git）
```

### 2.2 YAML 示例

```yaml
# agents/customer_bot.yaml（HTTP / OpenAI 兼容示例）
version: "1"
id: customer_bot
name: 客服智能体
short: 客服
description: 基于 OpenAI 兼容接口的售后客服助手
enabled: true
protected: false
adapter_type: http               # builtin | otel | http
cases_dir: cases/customer_bot
recordings_dir: recordings/customer_bot
tools_yaml: cases/customer_bot/tools.yaml
capabilities:
  - generate
judge_profile: general
http:
  base_url: https://api.openai.com/v1
  model: gpt-4.1-mini
  system_prompt: 你是一名专业的售后客服助手。
  timeout_s: 60
  temperature: 0.0
  secret_ref: customer_bot_key   # 指向 .local/agent_secrets.json 或 env:MY_API_KEY
  extra_headers: {}
```

```yaml
# agents/langgraph_demo.yaml（OTel 零代码接入示例）
version: "1"
id: langgraph_demo
name: LangGraph 研报助手
short: 研报
enabled: true
adapter_type: otel
cases_dir: cases/langgraph_demo
recordings_dir: recordings/otel/langgraph_demo
capabilities:
  - tool_call
  - observation
  - retrieve
  - generate
judge_profile: general
otel:
  suite: langgraph_demo
  plan_tool: null
```

### 2.3 Pydantic 数据模型（`agentlens/registry.py`）

- `AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")`（禁止 `chat`、`all` 等保留名）。
- `HttpAdapterConfig(BaseModel, extra="forbid")`：`base_url`、`model`、`system_prompt`、`timeout_s`、`temperature`、`secret_ref`、`extra_headers`。
- `OtelAdapterConfig(BaseModel, extra="forbid")`：`suite`、`plan_tool`。
- `AgentSpec(BaseModel, extra="forbid")`：
  - `version: Literal["1"] = "1"`
  - `id: str`、`name: str`、`short: str = ""`、`description: str = ""`
  - `enabled: bool = True`、`protected: bool = False`、`injected: bool = False`
  - `adapter_type: Literal["builtin", "otel", "http"]`
  - `builtin_adapter: str | None = None`（仅 `builtin` 类型必填，如 `onegzus` / `library` / `dsh` / `campus_copilot`）
  - `cases_dir: str`、`recordings_dir: str | None = None`、`tools_yaml: str | None = None`
  - `capabilities: list[str] = list(ALL_CAPABILITIES)`
  - `judge_profile: str = "general"`
  - `http: HttpAdapterConfig | None = None`
  - `otel: OtelAdapterConfig | None = None`

---

## 3. 核心模块设计

### 3.1 注册表管理器（`agentlens/registry.py`）

`AgentRegistry(root: Path, *, agents_dir: Path | None = None, secrets_path: Path | None = None)`：

- **读接口**：
  - `list_agents(*, include_disabled: bool = False) -> list[AgentSpec]`
  - `get_agent(agent_id: str) -> AgentSpec | None`
  - `resolve_secret(secret_ref: str | None) -> str | None`（`env:VAR` 读环境变量，否则读 `.local/agent_secrets.json`）
  - `has_secret(spec: AgentSpec) -> bool`（只返回布尔值，API 永不回传明文 Key）
  - `build_adapter(agent_id: str, **overrides) -> BaseAdapter`
- **写接口**（线程锁 + 临时文件原子 `os.replace` 落盘）：
  - `create_agent(spec: AgentSpec, *, api_key: str | None = None, init_scaffold: bool = False) -> AgentSpec`
    - 当 `init_scaffold=True` 时，若 `cases_dir` 为空，自动创建最小可运行的示例用例 `cases/<id>/smoke_001.yaml` 与 `cases/<id>/tools.yaml` 模板。
  - `update_agent(agent_id: str, patch: dict[str, Any], *, api_key: str | None = None) -> AgentSpec`
    - 不可修改 `id`；`api_key` 为 `None` 或空串时保留原密钥，显式传新值时更新 `.local/agent_secrets.json`。
  - `set_enabled(agent_id: str, enabled: bool) -> AgentSpec`
  - `delete_agent(agent_id: str, *, confirm_id: str | None = None, delete_cases: bool = False, delete_recordings: bool = False, delete_results: bool = False) -> dict[str, Any]`
    - `protected=True` 的内置自检桩禁止删除（抛 `RegistryError(400)`）。
    - 若任一 `delete_*` 开关为 `True`，强制要求 `confirm_id == agent_id`，且所有待删路径必须通过 `_safe_subpath(root, target)` 校验（禁止越出仓库目录、禁止删除 `cases/` / `recordings/` / `results/` 根目录本身）。
    - `delete_results=True` 仅删除 `results/<run_id>/` 中 `summary.json` 或首条 trace 的 `adapter == agent_id` 的运行目录。

### 3.2 通用 HTTP / OpenAI 兼容适配器（`agentlens/adapters/http_agent.py`）

`HttpAgentAdapter(BaseAdapter)`：
- 纯标准库 `urllib.request`，支持 OpenAI Chat Completions 协议（`POST {base_url}/chat/completions`）。
- **离线录制 / 回放双模式**：
  - `record=False`（默认）：从 `recordings_dir/<case_id>.json` 读取已录制响应并还原 `AgentOutput`（含 `GenerateSpan`、`TokenUsage`、`latency_ms` 与 `capabilities`）；缺失录制时返回 `status="error"` 并提示开启录制。
  - `record=True`：向目标 `base_url` 发送真实请求，原子保存 `{"format": "agentlens-http-v1", "model": ..., "request": ..., "response": ..., "latency_ms": ...}` 到 `recordings_dir/<case_id>.json` 并返回 `AgentOutput`。
- **连通性测试**：`test_http_connection(config: HttpAdapterConfig, api_key: str | None) -> dict[str, Any]`，发送极简测试请求（`max_tokens=8`）或 `/models` 探活，返回 `{"ok", "latency_ms", "model", "detail"}`。

---

## 4. 三端接入规范（Web + CLI + MCP）

### 4.1 Web 审计台（`web_demo/server.py` + `web_demo/static/app.js`）

**服务端热加载**：
- `AgentLensHTTPServer` 持有 `self.registry = AgentRegistry(ROOT)` 与 `self.reload_suites()` 方法：每次通过 API 增删改智能体后，原子重建 `self.suites`、`self.case_index`、`self.suite_of` 并调用 `self.index_store.sync()`。

**新增 REST API**：

| 路由 | 权限 | 说明 |
|---|---|---|
| `GET /api/agents` | 登录用户（无鉴权时开放） | 返回全部注册智能体（含 `enabled`、`capabilities`、`cases_count`、`has_secret`、最新正式运行分） |
| `POST /api/agents` | `admin` | 新增智能体（支持 `init_scaffold: true` 与 `api_key` 单独写 `.local/agent_secrets.json`） |
| `PATCH /api/agents/<id>` | `admin` | 修改配置、能力、裁判 Profile、HTTP 参数或切换 `enabled` |
| `DELETE /api/agents/<id>` | `admin` | 默认仅删 `agents/<id>.yaml`；可选 `delete_cases` / `delete_recordings` / `delete_results`（需 `confirm_id == id`） |
| `POST /api/agents/test` | `admin` | 测试 HTTP 端点连通性，或校验 OTel / 用例目录有效性 |

**前端 UI（零构建、零 CDN）**：
- 在「设置」页新增「被测智能体管理」区块（或在顶部对象选择旁提供管理入口）：
  - 列表卡片：显示名称、类型徽章（`OTel` / `HTTP` / `内置`）、能力标签、用例数、启用/停用开关、编辑与删除按钮；
  - 新增/编辑弹窗：按 `adapter_type` 动态展示字段（OTel 填录制目录与 `plan_tool`，HTTP 填 `base_url` / `model` / `api_key` / `system_prompt` 并提供「测试连通性」按钮），可选勾选「自动生成示例用例与 `tools.yaml`」；
  - 删除确认弹窗：默认仅删注册配置；折叠/列出三个可选清理勾选框（用例目录 / 录制目录 / 历史运行），勾选任一项时要求手动输入智能体 `id` 方可确认提交。

### 4.2 CLI（`agentlens/cli.py`）

- 新增 `agents` 子命令组：
  - `python -m agentlens agents list [--all]`
  - `python -m agentlens agents show <id>`
  - `python -m agentlens agents add <id> --name ... --type otel|http|builtin [--cases ...] [--base-url ...] [--model ...] [--api-key-env ...] [--init]`
  - `python -m agentlens agents update <id> [--name ...] [--profile ...] [--capabilities ...] [--enable|--disable]`
  - `python -m agentlens agents remove <id> [--delete-cases] [--delete-recordings] [--delete-results] [--yes]`
  - `python -m agentlens agents test <id>`
- `run` 子命令的 `--adapter` 除内置适配器外，自动接受注册表中已启用的任意 `<agent_id>`（并默认带入其 `cases_dir`、`recordings_dir` 与 `judge_profile`）。

### 4.3 MCP Server（`agentlens/mcp_server.py`）

- 新增第 11 个工具 `agentlens_manage_agent(action, agent_id=None, spec=None, confirm_id=None, delete_cases=False, delete_recordings=False, delete_results=False)`，支持 `list / get / add / update / enable / disable / remove`，敏感密钥不回传。

---

## 5. 文件变更清单与验证策略

| 类型 | 文件 |
|---|---|
| **新增** | `agentlens/registry.py`、`agentlens/adapters/http_agent.py`、`agents/campus_copilot.yaml`、`agents/onegzus.yaml`、`agents/library.yaml`、`agents/dsh.yaml`、`tests/test_registry.py`、`tests/test_http_adapter.py`、`tests/test_agents_api.py` |
| **修改** | `agentlens/cli.py`、`agentlens/mcp_server.py`、`web_demo/server.py`、`web_demo/static/app.js`、`web_demo/static/app.css`、`web_demo/static/index.html` |

**验证要点**：
1. 路径安全与防误删测试：验证越界路径被拒绝、`protected` 对象不可删、勾选磁盘清理但 `confirm_id` 不匹配时返回 400。
2. 密钥隔离测试：验证 `agents/<id>.yaml` 不含明文 `api_key`，`GET /api/agents` 只返回 `has_secret: true` 不泄露密钥。
3. HTTP 适配器端到端测试：本地起 mock HTTP server 验证 `record=True` 录制落盘、`record=False` 离线回放与 `test_http_connection` 连通性探活。
4. 热加载测试：通过 Web API 新增/修改/停用/删除被测对象后，不重启服务即可在 `/api/overview` 与 `/api/runs` 中立即生效。
5. 全量回归测试：现有 112 条单元测试（108 + 4 MCP）全部保持通过。
