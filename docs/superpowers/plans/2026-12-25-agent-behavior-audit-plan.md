# AgentLens 通用智能体行为检测与安全审计平台实施计划

关联设计文档：`docs/superpowers/specs/2026-12-25-agent-behavior-audit-design.md`  
日期：2026-12-25

## 实施总览

按「Phase 1 策略引擎、告警中心与实时检测口 → Phase 2 独立探测器与内网守护代理 → Phase 3 异步 LLM 语义复判与通用 Policy Loop → Phase 4 审计台 UI 融合与端到端回归」四个阶段推进。每个阶段均有独立单元测试与验收命令，全程**零新增第三方依赖**（`requirements.txt` 保持不变）。

---

## Phase 1：策略引擎、脱敏告警中心、Webhook 与 `/api/guard/check`

### 改动文件
- 新增 `agentlens/policy/__init__.py`
- 新增 `agentlens/policy/schema.py`：`Policy`、`DeterministicRule`、`SemanticRule`、`PolicyAction`、`EscalationRule`、`AlertRecord`、`WebhookTarget` 等 pydantic 严格模型。
- 新增 `agentlens/policy/store.py`：加载/校验/保存 `policies/*.yaml`，支持版本号递增与历史快照归档（`policies/.history/<id>/v<N>.yaml`）及一键回滚，导出给探测器的 JSON 确定性快照。
- 新增 `agentlens/policy/presets/`（4 套内置场景模板 YAML）：
  - `intranet-reverse-proxy.yaml`
  - `secret-and-exfil.yaml`
  - `off-topic-misuse.yaml`
  - `sensitive-boundary.yaml`
- 新增 `agentlens/policy/engine.py`：同步毫秒级确定性规则引擎（支持同一 `policy_id` 并行评估 `active (enforce)` 与 `candidate (shadow)`，按严重度合并处置决策）。
- 新增 `agentlens/policy/redaction.py`：敏感内容脱敏管线（API Key、Bearer Token、私钥块、学号/手机号、命中敏感词掩码）与 `.local/alert_raw/`（`0600` 权限）隔离原文读写。
- 新增 `agentlens/policy/enforcement.py`：SQLite（`.local/enforcement.db`）存储会话封禁（`session_id`）、主体隔离（`actor_id` / `token_id`）、滑动窗口升级计数与管理员解封审计日志。
- 新增 `agentlens/policy/alerts.py`：追加写 `reviews/alerts.jsonl`、状态更新（`open` / `confirmed_violation` / `false_positive` / `resolved`）与筛选查询。
- 新增 `agentlens/policy/notifier.py`：异步通用 Webhook 上报器（脱敏载荷 + `X-AgentLens-Signature` HMAC-SHA256 签名 + 最多 3 次指数退避重试 + SSRF 校验）。
- 修改 `agentlens/cloud.py`：新增可选内网白名单 `AGENTLENS_INTRANET_ALLOWLIST`（CIDR / 内部域名），同时始终强制阻断 `169.254.169.254`。
- 修改 `agentlens/auth.py`：扩展每终端/员工独立 Token（`probe_tokens` 表：`token_id`、`token_hash`、`actor_id`、`label`、`scope`、`status`、`created_at`、`revoked_at`），支持签发、校验、吊销与隔离联动。
- 修改 `web_demo/server.py`：
  - 新增 `POST /api/guard/check`（`X-Probe-Token` 或登录会话鉴权，绑定 `actor_id`）
  - 新增 `GET /api/policies`、`POST /api/policies`、`PUT /api/policies/<id>`、`POST /api/policies/<id>/rollback`、`GET /api/policies/snapshot`
  - 新增 `GET /api/alerts`、`POST /api/alerts/<id>/status`、`GET /api/alerts/<id>/raw`（仅 `admin` 且记审计日志）
  - 新增 `GET /api/enforcement/blocks`、`POST /api/enforcement/unblock`
  - 新增 `GET/POST/DELETE /api/webhooks`、`POST /api/webhooks/<id>/test`
  - 新增 `GET/POST/DELETE /api/probe-tokens`
- 新增测试：
  - `tests/test_policy_engine.py`
  - `tests/test_enforcement_and_alerts.py`
  - `tests/test_guard_check_api.py`

### 阶段验证
```bash
.venv/bin/python -m unittest tests/test_policy_engine.py tests/test_enforcement_and_alerts.py tests/test_guard_check_api.py
```

---

## Phase 2：探测器分离（`agentlens-probe`）与内网守护代理（`/api/proxy/`）

### 改动文件
- 修改 `pyproject.toml`：注册独立命令行入口 `agentlens-probe = "agentlens.probe.cli:main"`，打包 `agentlens/policy/presets/*.yaml`。
- 新增 `agentlens/probe/__init__.py`、`agentlens/probe/config.py`、`agentlens/probe/client.py`：
  - 独立配置 `~/.agentlens-probe/config.json`（`server_url`、`token`、`fail_mode`: `fail-open|fail-closed|local-cache`、`sources`）。
  - 轻量 HTTP 客户端（仅 `urllib.request`），支持 `X-Probe-Token` 认证、拉取 `/api/policies/snapshot` JSON 本地缓存、调用 `/api/guard/check`、批量推送 `/api/ingest/trace`。
- 新增 `agentlens/probe/hooks.py`：
  - 为 Claude Code 等终端 Agent 生成并安装/卸载 `PreToolUse` / `PostToolUse` 钩子脚本（调用 `agentlens-probe check` → 远端 `/api/guard/check` 或离线缓存降级，返回非零退出码与拒答提示阻断工具执行）。
- 新增 `agentlens/probe/cli.py`：
  - 子命令：`init`、`status`、`check`、`sync`、`watch`、`hook install|uninstall`。
  - 复用 `agentlens/ingest/sessions.py` 的解析器，不导入 `web_demo`、`rich` 等审计台重模块。
- 新增 `agentlens/policy/proxy.py`：
  - 内网守护转发代理逻辑：支持 OpenAI 兼容 `/chat/completions` 与 `agents/<id>.yaml` 注册的自定义 HTTP Agent；
  - 校验每用户 Proxy Key（绑定 `actor_id`）与 `session_id` 封禁状态；
  - `pre_input` 同步拦截；当存在 `post_output` / `pre_tool` `enforce` 策略时，缓冲完整上游响应并检测，若客户端要求 `stream: true` 则检测通过或替换为拒答文案后按 SSE 补发；
  - 自动落盘完整交互为标准 Trace（命中敏感告警时打标 `sensitive_redacted=true`）。
- 修改 `web_demo/server.py` 与 `agentlens/audit.py`：
  - 挂载 `/api/proxy/<agent_id>/<subpath>`；
  - 升级 `/api/ingest/trace` 支持 `X-Probe-Token` 鉴权并自动触发策略检测；
  - 全链路 RBAC 一致性：对打标 `sensitive_redacted=true` 的 Trace，在 `/api/chats`、`/api/trace` 等既有接口中对非 `admin` 角色返回脱敏视图。
- 新增测试：
  - `tests/test_probe_cli.py`
  - `tests/test_proxy_gateway.py`
  - `tests/test_trace_redaction_rbac.py`

### 阶段验证
```bash
.venv/bin/python -m unittest tests/test_probe_cli.py tests/test_proxy_gateway.py tests/test_trace_redaction_rbac.py
```

---

## Phase 3：异步 LLM 语义复判与通用化 Policy Loop 工程

### 改动文件
- 新增 `agentlens/policy/semantic.py`：
  - 复用 `agentlens/judge/llm.py` 的 `JudgeConfig` 与缓存机制，实现针对 `semantic` 策略（公器私用/业务偏离、变相反代、隐晦越界）的 LLM 策略裁判与后台异步工作队列；
  - 命中后写告警、推 Webhook，并按策略异步更新会话封禁或主体隔离表。
- 重构扩展 `agentlens/loop.py`：
  - 保留既有 `kind="code_patch"`（`library` 演示完全兼容，现有测试不破）；
  - 新增 `kind="policy_tuning"` 六步闭环：
    1. `triage`（收集关联的告警/误报/漏报样本，写入回归基准集 `reviews/policy_dataset.jsonl`）
    2. `attribution`（基于 trace/span 定位规则过宽/过严/缺失或语义边界问题）
    3. `proposal`（人工或 LLM 生成候选策略 YAML diff）
    4. `replay_verify`（在历史标注样本集上同时回放基线策略与候选策略，计算 Recall、FPR、精确变更明细并做防退化门禁裁决）
    5. `shadow`（将候选策略以并行 `shadow` 版本挂入现役策略，采集实时流量对比指标，不中断线上 `enforce` 防护）
    6. `approval`（管理员审批通过后递增策略版本号并原子落盘，旧版归档支持回滚）
- 修改 `agentlens/cli.py` 与 `web_demo/server.py`：
  - CLI 扩展 `agentlens loop run --kind policy --policy <id> --alert <alert_id>` 等命令；
  - Server 新增 `/api/loops`、`POST /api/loops/policy`、`POST /api/loops/<id>/advance`、`POST /api/loops/<id>/approve`。
- 新增测试：
  - `tests/test_semantic_policy.py`
  - `tests/test_policy_loop.py`

### 阶段验证
```bash
.venv/bin/python -m unittest tests/test_semantic_policy.py tests/test_policy_loop.py
```

---

## Phase 4：审计台 UI 融合、MCP 扩展与全链路回归

### 改动文件
- 修改 `web_demo/static/index.html`、`web_demo/static/app.js`、`web_demo/static/app.css`（保持零构建原生前端与棱镜暗场设计系统）：
  - **概览页融合**：每个受管 Agent 卡片/视图同时展示「上线前体检分（L0–L6）」与「运行时告警与拦截趋势（Shadow vs Enforce）」；
  - **告警与处置中心**：筛选（严重度/场景/动作/状态）、脱敏摘要展示、管理员受控展开原文、一键确认违规/标记误报、解封会话/解除隔离、一键发起 `policy_tuning` Loop；
  - **策略与场景管理页**：4 套内置模板开关、自定义场景编辑器（工具/参数正则/关键词/语义提示词/四档动作/升级阈值）、Shadow/Enforce 切换、版本历史与回滚、Webhook 管理与测试发送、终端探测器 Token 签发/吊销与一键复制初始化命令；
  - **闭环页升级**：支持查看 `policy_tuning` Loop 的六步进度、Recall/FPR 回归对照表、并行 Shadow 观察计数与审批按钮。
- 修改 `agentlens/mcp_server.py`：补充查询告警、查看策略与发起策略闭环的 MCP Tool（供开发者在 IDE 中按需调用，明确区分“调用方”与“被测/受管对象”）。
- 更新 `README.md`：同步新定位、探测器独立部署方式、代理/Check API/Hook 接入说明与策略 Loop 文档。
- 全量回归测试：跑通全部既有单测与新增测试，确保原有体检、桌面端打包与 Docker 云端模式无退化。

### 阶段验证
```bash
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```
