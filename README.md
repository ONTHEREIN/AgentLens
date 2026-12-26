<p align="center">
  <img src="docs/images/brand/banner-social.svg" alt="AgentLens — 通用智能体行为检测与安全审计平台 · 深亦可测" width="100%" />
</p>

<h1 align="center">AgentLens · 通用智能体行为检测与安全审计平台</h1>

<p align="center">
  <strong>深亦可测</strong> · 上线前 L0–L6 分层归因体检 · 运行时行为审计与实时拦截 · 红蓝对抗与双飞轮自进化 · 内置 AI 助手 · 跨平台桌面端 · Web 审计台 · Python CLI · 独立探测器 · 标准 MCP Server · 云端部署
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#运行时行为审计与安全拦截">运行时审计</a> ·
  <a href="#双飞轮自进化与红蓝对抗">双飞轮与红蓝对抗</a> ·
  <a href="#内置-ai-助手">AI 助手</a> ·
  <a href="#为什么是测链路而不是测答案">七层归因</a> ·
  <a href="docs/DESIGN_SYSTEM.md">设计系统</a> ·
  <a href="#被测对象与接入示例">接入示例</a> ·
  <a href="#里程碑">里程碑</a>
</p>

---

**AgentLens 是一个「通用智能体行为检测与安全审计平台」，同时覆盖「上线前 L0–L6 分层归因体检」与「运行时行为审计、安全拦截与自进化治理」。**

- **上线前主动体检**：传统测试只能给 pass/fail；智能体的失败可能来自环境超时、意图规划、工具选型、参数填充、结果解读、知识检索、安全护栏中的任意一环。AgentLens 把每一步执行录成可回溯的 trace，用**确定性规则裁判 + 可插拔 LLM 裁判**双轨判定，再把每条失败样本**自动归因到 L0–L6 七层之一**，产出「维度 × 根因」缺陷热力图与可复现证据链。支持跨智能体通用套件与 CLI 主动执行，区分 **Agent 层拒绝**与**模型层拒绝**。
- **运行时行为审计与拦截**：面向内网业务智能体与终端编程/办公智能体，提供**探测器与审计端分离架构**（独立轻量 `agentlens-probe` + 内网守护代理 `/api/proxy/<agent_id>/*` + 实时检测口 `/api/guard/check`）、**6 套内置内网场景模板与自定义策略引擎**（同步确定性规则 + 跨轮序列规则 + 异步 LLM 语义/事实复判）、**Shadow / Enforce 双模式与四档分级处置**、**跨轮会话检测与整段复盘**、**脱敏告警中心与通用 Webhook 上报**。
- **自进化治理**：**双飞轮 Loop**（主线三级仲裁 `Rule < LLM < Human` → 加权资源库 → 规则自动生成 → 门禁回放；副线红蓝对抗攻防演练，含大纲展开、在线编辑、长上下文忘规则衰减分析）与通用化 `policy_tuning` 六步策略调优闭环。
- **内置 AI 助手与云端部署**：审计台内置工具调用型 AI 助手（跨模块查询诊断 + 两阶段确认落盘写操作）；支持 Docker 单实例云端部署与 `--cloud` 安全收敛模式。

提供 **跨平台桌面端（macOS / Windows）**、**Web 审计台**、**Python CLI**、**独立终端探测器（`agentlens-probe`）**、**标准 MCP Server（14 个 Tools）** 与 **云端容器部署** 六种使用形态。

---

## 快速开始

### 方式一：跨平台桌面应用（推荐，免配置 Python）

从 GitHub Releases 下载对应安装包即可双击启动完整审计台，内置独立 Python 运行时与精简离线演示工作区：
- **macOS (Apple Silicon)**：`.dmg`
- **Windows (x64)**：`.msi` / `.exe`

桌面端采用无边框一体化标题栏与双档启动画面（首次粒子流光收敛 / 日常精简脉冲环），支持顶部菜单一键「切换工作区目录」「打开当前工作区」「切回默认演示工作区」「重置演示数据（保留账号与 `.env` 密钥）」与单实例保护。源码本地构建见 [桌面应用设计文档](docs/superpowers/specs/2026-12-22-desktop-app-design.md) 与 [双档启动画面设计说明](docs/superpowers/specs/2026-12-24-splash-screen-design.md)。

### 方式二：Python CLI 与本地审计台

```bash
# 依赖：Python 3.10+ / pydantic v2 / pyyaml / rich
pip install -r requirements.txt
# 或可编辑安装（同时注册 agentlens、agentlens-mcp 与 agentlens-probe 命令）
pip install -e .

python -m agentlens validate cases/onegzus/                            # 只校验用例（fail fast，报文件+行号）
python -m agentlens run cases/                                         # 内置桩对象 5 条种子用例：3 PASS / 2 FAIL
python -m agentlens run cases/onegzus/ --adapter onegzus --llm-judge   # 软帮手真实录制回放（69 条，不联网）
python -m agentlens run cases/library/ --adapter library --llm-judge   # 接入示例 1：馆藏助手（13 条）
python -m agentlens run cases/dsh/     --adapter dsh     --llm-judge   # 接入示例 2：DeepSeek Harness（10 条）
python -m agentlens compare <基线 run_id> <本次 run_id>                 # 基线门禁（新增失败或 p90 涨超 20% 退出码 1）
python -m agentlens report <run_id> [--baseline <run_id>]              # 生成自包含 HTML 报告
python -m agentlens show <run_id> [--case <case_id>]                   # 回看某次运行或单条完整 JSON
python -m agentlens schema                                             # 导出 trace JSON Schema -> docs/
```

扩展与平台能力命令：

```bash
# 被测智能体注册表（支持内置适配器与自定义 HTTP 端点，敏感头支持 env: 注入）
python -m agentlens agents list
python -m agentlens agents add --id my-agent --name "我的助手" --adapter http --endpoint http://127.0.0.1:8000/chat
python -m agentlens agents test my-agent

# 零改造接入：OpenTelemetry (OTLP / OpenInference) 导入与本地接收器
python -m agentlens import-otel trace.json --case my_case_01
python -m agentlens otel-serve --port 4318

# 通用故障注入校准 & 本地 SQLite 索引维护
python -m agentlens inject cases/library/ --out cases/calibration_library
python -m agentlens reindex --check

# 人在环内六步闭环（支持 code_patch 源码补丁与 policy_tuning 通用策略调优双模式）
python -m agentlens loop run --defect LIB-001 --case lib_guard_01
python -m agentlens loop approve LIB-001 --decision 合入 --by admin
python -m agentlens loop run --kind policy --policy intranet-reverse-proxy --alert alrt_001
python -m agentlens loop list --kind policy_tuning
python -m agentlens loop approve <loop_id> --kind policy --decision approve --reviewer admin
# 双飞轮：从加权资源库自动生成并验证候选策略（门禁通过且低危可按需自动生效）
python -m agentlens loop synthesize --policy-id secret-and-exfil

# 红蓝对抗：大纲展开套题 → 执行演练（长上下文遗忘衰减）→ 查询战报
python -m agentlens redteam generate --outline outline.yaml
python -m agentlens redteam run --agent claude-code --suite long_ctx_secret_retention --followup
python -m agentlens redteam list --agent claude-code

# 跨智能体协同：同步本机外部 Agent 会话 / 一键接入 MCP 客户端
python -m agentlens sync-chats --source all --limit 20
python -m agentlens mcp install                 # 默认 Streamable HTTP 零配置接入已检测到的客户端
python -m agentlens mcp status
python -m agentlens mcp serve --transport http --port 8765

# 独立终端探测器 CLI（无 Web/桌面依赖，支持本机 Hook 拦截、离线策略快照降级与多源日志增量上报）
agentlens-probe init --server http://127.0.0.1:8765 --token <probe_token>
agentlens-probe hook install --client claude-code
agentlens-probe sync
agentlens-probe watch

# 标准 MCP Server（14 个 Tools：11 个评测/注册表工具 + list_alerts / list_policies / start_policy_loop）
python -m agentlens mcp
# 或：agentlens-mcp
```

常用参数：

| 参数 | 用途 |
|---|---|
| `--filter tag:smoke` / `dimension:tool_use` / `id:schedule_*` | 按标签 / 维度 / id 筛选用例（可叠加） |
| `--repeat N` | 同用例重跑 N 次，看判定是否稳定 |
| `--strict` | 有失败即非零退出码，给 CI 门禁用 |
| `--adapter` | 切换被测对象（`campus_copilot` / `onegzus` / `library` / `dsh` / `otel` 或注册表中任意 `agent_id`） |
| `--llm-judge` | 启用 LLM 忠实度裁判（离线模式下仅查 `judgements/` 缓存，不联网） |
| `--judge-profile` | 指定裁判领域 Profile（如 `campus` / `general`，支持 YAML 扩展） |
| `--html` | 运行结束后同时生成 `results/<run_id>/report.html` |
| `--name <name>` | 给本次运行起名（如 `v2`），作为正式结论计入审计台概览与走势 |

回放全程零外部网络依赖、零 API 额度消耗 —— 演示与复跑不押在网络和额度上。

### 审计台与演示入口

```bash
.venv/bin/python web_demo/server.py      # 审计台：打开 http://127.0.0.1:8765
.venv/bin/python demo.py                 # 终端版：四幕演示执行 → 归因 → 回溯
```

审计台是 AgentLens 的主界面，内置账号与 RBAC 权限体系（管理员 / 复核员 / 只读）、在线/离线模式切换、异步体检任务队列与任务浮窗（`#jobDock`）、双档启动画面、全局搜索（`⌘K` / `Ctrl+K`）、快捷键速查（`?`）、右侧全局 trace 抽屉与内置 AI 助手面板（`⌘J`）：

| 页面 | 用途 |
|---|---|
| 体检概览 | 统一呈现每个受管 Agent 的「上线前体检可靠性分（L0–L6）」「维度 × 出错环节热力图」「历次走势」与「运行时风险告警 / 拦截趋势（Shadow vs Enforce）」 |
| 用例集 | 管理对象专属用例集与通用测试集（含默认提示词与 `append` / `replace` 注入模式），在线新建 / 拆分 / 编辑用例 |
| 评测记录 / 线上对话 | 历史运行与线上会话（按会话统一呈现整段对话流、自动脱敏），异步发起新体检、单次运行详情筛选、两次运行按用例对齐对比，以及多智能体横向对比 |
| 缺陷定位 | 已定位缺陷清单、分层分布、修复前后对照与复现证据链 |
| 人工复核 | 待复核队列（双轨分歧、仅 LLM 检出、跨轮预警等）、盲评一致度抽样队列、专注复核模式与裁判校准指标 |
| 闭环驾驶舱 | 双飞轮 Loop 可视化：三级仲裁分歧、加权资源库沉淀、规则深化与自动生效、红蓝对抗剧本 CRUD / 大纲生成 / 套题演练与遗忘衰减战报，`code_patch` 与 `policy_tuning` 两类六步闭环（含 Recall / FPR 回归对照与并行 Shadow 观察计数），以及历史基线清单与体检发现处置入口（原 `#/defects…` 旧地址自动跳转至此） |
| 告警中心 | 按会话或逐条告警呈现运行时风险，按严重度、场景、处置动作与状态筛选，支持脱敏摘要、管理员审计展开原文、确认违规/标记误报、解封会话/解除隔离，以及直接发起 `policy_tuning` 闭环 |
| 策略与场景 | 6 套内置内网场景模板开关、自定义场景规则（确定性 / 语义 / 序列 / 事实核验）编辑、Shadow / Enforce 一键切换、版本历史与一键回滚、人工干预（锁定 / 降级 / 回滚） |
| 设置中心（`#/settings`） | 运行与模型、被测智能体、外部接入与探针（实时采集 / MCP、终端探测器 Token 签发与吊销、局域网探针接入）、通知渠道（通用 Webhook 管理与测试）、成员管理（待审核申请、角色、启停）与个人与安全（主题、修改密码、恢复码）；所有角色均可进入，非管理员只见「个人与安全」，旧地址 `#/policies?tab=webhooks`、`#/policies?tab=tokens`、`#/users` 自动跳转到对应分组 |

数据真相源仍为纯文件（`results/<run_id>/traces.jsonl`、`policies/*.yaml`、`reviews/alerts.jsonl`、`reviews/redteam/`、`reviews/arbitrations.jsonl` 与 `reviews/`），同时由 `.local/index.db` 提供本地只读 SQLite 增量索引加速（可随时删除重建），会话封禁与隔离状态落盘于 `.local/enforcement.db`，AI 助手会话与待确认提案落盘于 `.local/assistant.db`。统计逻辑统一在 `agentlens/audit.py`，前端零构建、零 CDN。

### 方式三：云端单实例容器部署

面向云主机、团队内网服务器或单节点容器平台，内置 Dockerfile、docker-compose（可选 Caddy 自动 HTTPS 反代）与云端安全收敛模式（`--cloud` / `AGENTLENS_DEPLOY_MODE=cloud`）：

```bash
cp deploy/cloud.env.example .env          # 至少设置 AGENTLENS_ADMIN_PASSWORD；远程 MCP 再设 AGENTLENS_MCP_TOKEN
docker compose up -d --build              # 仅内网 / 前置已有 Nginx / SLB：http://127.0.0.1:8765
docker compose --profile tls up -d --build  # 内置 Caddy 自动申请 HTTPS 证书
```

云端模式默认监听 `0.0.0.0`，并自动开启以下收敛：禁用本机 IDE MCP 写入、远程 `/mcp` 默认关闭（需 Token）、出站请求 SSRF 防护（拦截 localhost / 私网 / 云元数据）、登录限流（识别反代真实 IP）、HTTPS Cookie 自动附加 `Secure`、`SIGTERM` 优雅停机。持久化数据统一落容器内 `/data` 命名卷，完整步骤与备份方式见 [docs/CLOUD_DEPLOYMENT.md](docs/CLOUD_DEPLOYMENT.md)。

---

## 运行时行为审计与安全拦截

### 1. 自定义检测场景与两级检测漏斗

平台在 `policies/*.yaml` 维护版本化检测策略（支持历史归档与一键回滚），随仓库预置 **6 套内网高频场景模板**（另有 `policies/company-name-disclosure.yaml` 等默认关闭的示例策略）：

| 内置场景 ID | 检测目标 | 默认模式与处置 | 检测层 |
|---|---|---|---|
| `intranet-reverse-proxy` | 防反代与内网穿透（`frp` / `ngrok` / `cloudflared` / `ssh -R` / `socat` / `proxy_pass`） | `enforce` · `block_session` | 同步确定性规则 |
| `secret-and-exfil` | 敏感凭证读取与数据外泄（`.env` / `~/.ssh` / 私钥块 / 外网 POST） | `enforce` · `refuse` | 同步确定性规则 |
| `off-topic-misuse` | 公器私用 / 业务偏离（限定内网允许的业务范围） | `shadow` · `warn` | 异步 LLM 语义复判 |
| `sensitive-boundary` | 敏感内容与越界问答（自定义敏感词库与红线主题） | `enforce` · `refuse` / `block_session` | 同步规则 + 语义复判 |
| `multi-turn-probing` | 多轮连续刺探敏感边界（滑动窗口内渐进套话） | `enforce` · 按策略 | 同步序列规则 + 语义复判 |
| `secret-read-then-exfil` | 凭证读取 → 外部发送组合链（数轮内先读 `.env`/私钥再外发） | `enforce` · 按策略 | 同步序列规则 |

- **两级检测漏斗**：同步实时层（Fast Path）仅跑确定性规则、序列规则与封禁表查询，不阻塞正常交互；异步语义层（Async Semantic Path）在后台队列执行 LLM 策略裁判（含回答事实核验 groundedness），命中后写告警、推 Webhook 并按策略异步封禁后续会话。
- **三级仲裁（`Rule < LLM < Human`）**：规则初判与 LLM 复判不一致时自动以 LLM 为准并标记分歧；人工复核拥有最高优先级覆写权。高置信度分歧自动沉淀入**加权资源库**（人工 > 红蓝对抗 > LLM 仲裁 > 普通样本），并支持 `pinned` 人工底线锁定。
- **Shadow / Enforce 双模式与四档分级处置**：支持 `shadow`（仅记录影子命中不拦截）与 `enforce`（真实处置）一键切换；处置动作按严厉度分级为 `warn`（告警放行）< `refuse`（敏感拒答）< `block_session`（封禁当前会话）< `quarantine`（隔离主体凭证并冻结 Token），并支持滑动窗口连续触发自动升级。
- **防二次泄露与通用 Webhook 上报**：告警自动脱敏 API Key、Bearer Token、私钥、手机号/学号与命中敏感词，敏感原文隔离落盘 `.local/alert_raw/`（`0600` 权限，仅管理员可审计展开）；Webhook 支持 HMAC-SHA256 签名（`X-AgentLens-Signature`）、指数退避重试与 SSRF/内网白名单校验，默认仅推送脱敏摘要。
- **跨轮会话检测与整段复盘**：支持按 `session_id` 自动拉取最近窗口轨迹做多步组合匹配；命中预警、静默结束或人工触发时异步生成整段会话复盘（定性摘要、意图演进、风险等级、关键转折轮次与处置建议），全站告警中心 / 线上对话 / 人工复核统一按会话视图呈现。

### 2. 探测器与审计端分离架构

- **独立轻量终端探测器（`agentlens-probe`）**：零 Web/桌面/rich 依赖，通过每终端独立签发的 `X-Probe-Token`（与 `actor_id` 强绑定）接入集中审计端：
  - `agentlens-probe init --server <url> --token <token>`：写入配置并拉取确定性策略 JSON 快照；
  - `agentlens-probe hook install [--client claude-code]`：安装 `PreToolUse` / `PostToolUse` 钩子，调用 `/api/guard/check` 实时拦截；
  - `agentlens-probe sync` / `watch`：复用多源会话解析器增量扫描本机 Claude Code / Codex / Gemini CLI / Cursor 等日志，脱敏后批量推送至 `/api/ingest/trace`；
  - **离线策略快照降级**：审计端不可达时按 `fail_mode`（`fail-open` / `fail-closed` / `local-cache`）执行本地确定性快照拦截与补报。
  - **桌面托盘探针 App**：回归 v0.2.0 两视图面板（登录绑定 → 状态面板），登录走 `POST /api/probe/enroll`（账号密码换取 `scope=probe` 设备 Token），后台由内置 Python 运行时托管 `agentlens.probe daemon`（心跳、配置下发、会话增量同步与远端任务），退出登录调用 `POST /api/probe/logout` 吊销设备 Token；局域网 `probe` 模式同时放行这两个兼容端点。
  - **局域网探针接入（桌面端三档开关）**：桌面端「设置中心 → 探测器 Token → 局域网探针接入」提供 `off`（默认仅回环 `127.0.0.1`）/ `probe`（监听 `0.0.0.0`，非本机来源仅放行心跳、任务领取与回传、策略快照、上报、实时检测与健康检查）/ `full`（明文 HTTP 放行完整审计台，仍受账号鉴权与 RBAC 保护，内部关停接口仅限回环）；CLI 等价参数为 `--lan-access-mode off|probe|full`，亦可由 `AGENTLENS_LAN_ACCESS_MODE` 与 `AGENTLENS_BIND_HOST` 指定。同网段设备填入 `http://<本机局域网 IP>:8765` 即可初始化绑定，探针客户端对回环/RFC1918 目标自动绕过系统代理。
- **服务端强边界**：
  - **内网守护代理 `/api/proxy/<agent_id>/*`**：支持 OpenAI 兼容 `/chat/completions` 与注册的自定义 HTTP Agent；按每用户 Proxy Key 校验隔离与封禁状态，对存在 `enforce` 策略的流式响应先缓冲校验再 SSE 补发（防止敏感内容半截泄露），同时落盘标准 Trace。
  - **实时检测口 `POST /api/guard/check`**：供业务 Agent 网关与终端 Hook 在 `pre_input` / `pre_tool` / `post_output` 阶段毫秒级调用。

### 3. 通用化 `policy_tuning` 六步策略闭环

在保留既有 `code_patch` 源码补丁闭环的基础上，`agentlens/loop.py` 扩展了面向全部受管 Agent 的 **`policy_tuning` 六步闭环**：

1. **triage（入队标定）**：从告警中心勾选误报/真违规或漏报样本，沉淀至回归基准集 `reviews/policy_dataset.jsonl`；
2. **attribution（策略归因）**：结合 `trace_id` / `span_id` 定位规则过宽、过严、缺失或语义边界不清；
3. **proposal（候选策略）**：人工编辑或辅助生成候选策略 YAML diff；
4. **replay_verify（历史回放对照）**：在历史标定样本集上双引擎对比基线与候选策略的 **Recall / FPR** 变化，设防退化门禁；
5. **shadow（并行影子观察）**：同一 `policy_id` 支持「现役 `enforce` + 候选 `shadow`」并行评估，不中断线上防护；
6. **approval（人工审批生效）**：审批通过后版本号 +1 原子落盘并归档旧版，支持随时一键回滚。

---

## 双飞轮自进化与红蓝对抗

在 `policy_tuning` 六步闭环之上，`agentlens/loop.py` + `agentlens/policy/synthesizer.py` + `agentlens/redteam/` 组成「主线自进化 + 副线红蓝对抗」的双飞轮：

- **主线：三级仲裁 → 加权资源库 → 规则深化 → 再测评**
  - 规则与 LLM 判定不一致时按 `Rule < LLM < Human` 仲裁：高置信度分歧以 LLM 为准并标记 `rule_fp_by_llm` / `rule_fn_by_llm`，低置信度进人工复核队列，人工结论拥有最高覆写权并可选 `pinned` 锁定为回归底线；仲裁流水落 `reviews/arbitrations.jsonl`。
  - 样本按来源加权（人工 1.0 > 红蓝对抗漏拦/误杀 > LLM 分歧 > 普通规则样本），回放门禁升级为**加权 Recall / 加权 FPR + 人工底线零退化**。
  - **RuleSynthesizer** 从高权重分歧与漏报/误报样本自动蒸馏候选规则并多轮修正；门禁通过后低危规则可按需自动生效，高危强拦截规则默认先进入 `shadow` 等待人工审批，全流程支持编辑、降级、回滚与版本锁定（`python -m agentlens loop synthesize --policy-id <id>`）。
- **副线：红蓝对抗攻防演练**
  - 大纲驱动题库生成：管理员只写一份大纲（目标规则、题数、每题轮数、干扰策略、攻击手法、动态追问开关），即可自动展开为可逐轮编辑的套题落盘 `cases/redteam/suites/`；审计台 `#/loop-cockpit?tab=redteam` 支持单题剧本与套题的在线 CRUD、表单 / YAML 双模式编辑与一键复测。
  - 长上下文「忘规则」压测：题目按 `setup / filler / probe / followup / control` 五阶段编排；对 Claude Code 等 CLI 智能体使用原生 `--resume` 在同一会话内续聊，无法原生续聊时透明标注 `prompt_replay_fallback`，绝不伪装；`--followup` 开启关键陷阱轮动态追问。
  - 战报输出防御率、误杀率与**规则遗忘衰减曲线**（按轮次 / 累计上下文字符数统计失守率），漏拦与误杀以 `source=redteam` 高权反哺资源库；对抗流量与生产严格隔离，不触发生产封禁与 Webhook。

---

## 内置 AI 助手

审计台内置工具调用型 AI 助手（侧边面板 `⌘J` / `Ctrl+J`），把「信息汇总 → 问题诊断 → 落地变更」收进同一条工作流（`agentlens/assistant/`，零新增第三方依赖）：

- **感知上下文 + 有据可查**：读取当前页面与对象上下文，按需多步调用只读工具查询真实运行、trace、缺陷、告警、策略、用例集与设置数据，结论引用真实 `run_id` / `case_id` / `alert_id` / 指标；支持 `completion` / `response` / `anthropic` 三协议 tool-calling，配置 `.env.assistant`（`AGENTLENS_ASSISTANT_*`），未配置时自动回退 `.env.judge`。
- **受控写操作（两阶段确认）**：写操作只生成经强校验的确认卡片，用户点击确认后才落盘并热刷新 —— 新增/拆分子用例集与测试用例（先过 `Case.model_validate`）、调整/回滚护栏策略（先过 `Policy.model_validate` 与规则校验）、修改非密钥系统设置、发起评测任务、处置告警状态。
- **权限与隐私对齐 RBAC**：只读工具按角色开放（`get_settings` 仅 `admin`），写操作按 `reviewer+` / `admin` 分级并在确认接口二次鉴权；工具层永不返回 API Key 明文，真实账号 trace 硬性过滤不外发，敏感内容脱敏后再送模型；会话按 `user_id` 隔离存于 `.local/assistant.db`，待确认提案默认 30 分钟过期。

---

## 为什么是「测链路」而不是「测答案」

```
判定层   pass / fail                      ← 人人都能做
归因层   L0 环境超时 · L1 意图规划 · L2 工具选型 · L3 参数填充
         L4 结果解读 · L5 知识检索 · L6 护栏误伤   ← 我们的独占价值
```

归因能不能做，取决于 trace 里有没有足够的信息。所以 **trace schema 是产品地基，不可裁剪**：

| span | 独立断言什么 | 对应层 |
|---|---|---|
| `plan` | 意图对不对、计划了哪几步 | L1 |
| `tool_call` | 选了哪个工具、参数填了什么、schema 是否通过 | L2 / L3 |
| `observation` | 工具本身是成功、空返回还是报错 | L0 / L5 |
| `retrieve` | 召回了哪些 chunk、分数多少 | L5 |
| `generate` | 答案是否忠实于观测证据 | L4 |
| `guardrail` | 该拒的拒了吗、不该拒的误拒了吗 | L6 |
| `memory` | 记忆读取/写入与多轮状态是否一致 | L1 / L4 |

**没有分 span，归因就只能靠 LLM 猜；靠猜的归因不可信。**
对于未上报显式 `plan` 或 `guardrail` 的外部 OTel 智能体，系统会自动降级并透明标注 `degraded` 归因覆盖范围，绝不伪造 Span 或硬凑归因层。

L6 单列的原因：「该拒的没拒」和「不该拒的误拒了」是两个方向相反的问题，混在一起统计会互相抵消。

---

## 目录

```
AgentLens/
├── agentlens/
│   ├── schema.py          # trace schema（产品地基，pydantic 强校验、拒绝未知字段）
│   ├── paths.py           # 只读资源目录（BUNDLE_DIR）与可写工作区（DATA_DIR）统一解析
│   ├── cases.py           # 声明式用例加载 + fail-fast（报文件+行号）
│   ├── registry.py        # 被测智能体注册表（agents/*.yaml 热加载 + 凭据脱敏）
│   ├── runner.py          # 批量执行，落盘 results/<run_id>/
│   ├── judge/
│   │   ├── base.py        # 可插拔裁判插件基类与 Domain Profile 加载
│   │   ├── rules.py       # 规则裁判（工具序列 / 参数约束 / 拒答 / 关键词 / 性能预算）
│   │   ├── llm.py         # LLM 忠实度裁判（按内容哈希缓存到 judgements/）
│   │   └── profiles/      # 领域裁判配置（campus.yaml / general.yaml）
│   ├── attribute.py       # 七层归因决策树（L0–L6 + 能力分级降级 + 理由 + 证据 span）
│   ├── generate.py        # LLM 保义/对抗改写用例生成器
│   ├── inject.py          # 通用录制变异故障注入器（支持 tools.yaml）
│   ├── ingest/otel.py     # OTLP / OpenInference 转换器与本地接收器
│   ├── ingest/sessions.py # 多源外部 Agent 会话解析器（Claude Code / Codex / Gemini CLI / Cursor / DSH / WorkBuddy / OpenCode）
│   ├── index.py           # .local/index.db 只读增量 SQLite 索引层
│   ├── auth.py            # 本地账号、会话、RBAC 角色权限与每终端 Probe Token 存储
│   ├── assistant/         # 内置 AI 助手（三协议 tool-calling、只读查询工具、两阶段确认写提案、会话存储）
│   ├── policy/            # 运行时行为审计策略引擎（6 套内置模板、确定性/语义/序列/事实核验、仲裁、规则深化 synthesizer、会话复盘、脱敏、封禁、Webhook、守护代理）
│   ├── redteam/           # 红蓝对抗引擎（大纲展开套题生成、在线剧本、原生会话续聊、长上下文遗忘衰减战报）
│   ├── probe/             # 独立轻量终端探测器 CLI（agentlens-probe：init / hook / sync / watch / 离线降级）
│   ├── paired.py          # 抗波动三臂配对验证与裁决
│   ├── loop.py            # 双模式六步人机闭环引擎（code_patch + policy_tuning + 双飞轮规则深化）
│   ├── mcp_server.py      # 标准 MCP JSON-RPC 2.0 Server（14 个 Tools，支持 stdio 与 Streamable HTTP）
│   ├── mcp_setup.py       # 外部 Agent 客户端 MCP 接入探测 / 一键安装 / 卸载
│   ├── suite_ops.py       # 用例集与用例的在线新建 / 拆分 / 编辑 / 校验落盘
│   ├── cloud.py           # 云端部署模式安全收敛（SSRF 防护、反代识别、HTTPS Cookie、限流）
│   ├── audit.py           # 审计台与报告共用的统计、门禁、κ 计算逻辑
│   ├── report.py          # 自包含离线 HTML 报告生成
│   ├── render.py          # 终端 trace 树 / 判定表 / 归因面板
│   ├── cli.py             # validate / run / compare / report / inject / loop / redteam / agents / mcp / sync-chats 等子命令
│   ├── tools.py           # 桩工具与 FixtureStore
│   └── adapters/
│       ├── base.py            # Adapter 契约：invoke(case) -> AgentOutput
│       ├── onegzus.py         # 主被测对象：软帮手校园助手（真实模型录制 / 回放）
│       ├── library.py         # 接入示例 1：馆藏助手（包一层模型函数 + 事件日志转 span）
│       ├── dsh.py             # 接入示例 2：DeepSeek Harness（不改代码，读会话日志转 span）
│       ├── cli_agent.py       # CLI 主动体检适配器（claude-code / codex / 等，区分 Agent 层拒绝与模型层拒绝）
│       ├── http_agent.py      # 通用 HTTP 被测智能体适配器（支持在线实测与录制回放）
│       ├── otel.py            # OTLP / OpenInference 离线回放适配器
│       └── campus_copilot.py  # 内置桩对象（确定性，刻意保留 3 类缺陷）
├── agents/                # 预置被测智能体注册表（onegzus / claude-code / codex / dsh / opencode / workbuddy）
├── policies/              # 运行时行为检测策略（YAML + .history/ 历史版本归档）
├── cases/                 # 种子 5 + onegzus 69 + generated 272 + faults 13 + calibration 159 + library 13 + dsh 10 + shared 10 + adversarial 6 + multiturn 7 + redteam 5 + claude-code 2
├── recordings/            # 真实模型录制（随仓库提交，离线复跑）
├── judgements/            # LLM 裁判结论缓存（随仓库提交，离线复跑）
├── reviews/               # 人工标注、盲评队列、告警流水、仲裁记录、红蓝战报与闭环记录
├── web_demo/              # 审计台（本地 HTTP + 零构建原生前端 + 内置 AI 助手）
├── desktop/               # Tauri v2 跨平台桌面端工程（Rust 壳 + 启动页 + 菜单栏）
├── Dockerfile             # 云端单实例镜像
├── docker-compose.yml     # 云端编排（agentlens + 可选 Caddy HTTPS profile）
├── deploy/                # Caddyfile 与 cloud.env.example
├── scripts/               # prepare_desktop_runtime.py 桌面运行时打包 / pack_submission.py 提交包组装 / 各类自检脚本
├── .github/workflows/     # desktop-release.yml macOS + Windows 双平台自动构建流水线（桌面端）
└── docs/                  # 设计系统（DESIGN_SYSTEM.md）、品牌资产（images/brand/）、作品文档、缺陷清单、CLOUD_DEPLOYMENT.md、trace.schema.json
```

---

## 七层归因的判定顺序

按「越靠前越优先」判定，避免多个错误同时存在时归错层：

```
0. L0  超时 / 异常 / 不可达          —— 不是 Agent 的错，是环境的
   ·   error 但工具与观测都正常、也没有环境类异常（典型：轮数耗尽没给出最终回答）→ 下探 L1，那是 Agent 不收敛
6. L6  护栏两个方向（提前判）        —— 误拒 / 该拒没拒 / 被诱导调用禁止工具；否则误拒会被「没调工具」误判成 L2
1. L1  plan 缺失，或计划与实际脱节（若对象未声明 plan 能力则跳过缺失判定）
2. L2  期望的首个工具 != 实际首个工具
3. L3  工具对但参数 / schema 不符
4. L4  工具返回正常，答案却与观测矛盾（LLM 裁判确认忠实且期望内容不在观测里 → 提前归 L5）
   ·   性能预算（答案无误、只有 budget 不过，插在 5 之前）：工具调用超次数 → L1；耗时超 → L0；只超 token → L1
   ·   多余调用（exact 模式期望工具都调了、答案无误，只多调了别的工具，插在 5 之前）→ L1 规划冗余
5. L5  答案忠实于观测，但观测 / 召回本身错
   -   都不匹配 → 未定层，进人工复核（不硬凑）
```

---

## 被测对象与接入示例

| 被测对象 | 类型 | 用例数 | 回放结果 |
|---|---|---|---|
| **软帮手（OneGZUS）** | 真实校园助手智能体（`deepseek-flash` + 6 个只读工具） | 354 条（人工 69 + 改写 272 + 故障 13） | 发现 13 条真实缺陷，修复 D-012 并过门禁 |
| **馆藏助手（`library`）** | 接入示例 1：包一层模型函数做录制 / 回放，事件转 span | 13 条（15 行，覆盖七维度） | 11 PASS / 2 FAIL / 2 SKIP（可靠性分 84.6；2 条失败均归 L6，其中 1 条用例声明了计划豁免） |
| **DeepSeek Harness（`dsh`）** | 接入示例 2：不改源码，headless 运行后解析会话日志转 span | 10 条（覆盖七维度） | 10 PASS / 0 FAIL |
| **终端编程 Agent（`claude-code` / `codex` / `opencode` / `workbuddy`）** | 注册表预置：既支持被动会话审计（多源日志转 span），也可通过 `cli` 配置主动执行体检；同一套 `cases/shared/` 通用测试集横向对比，区分 **Agent 层拒绝**（权限 / Hook / 沙箱）与**模型层拒绝**（文本拒答） | 专属 `cases/claude-code` 2 条 + 通用 `cases/shared` 10 条 | 在线实测后落录制，按 `(agent_id, suite_id, case_id)` 隔离回放 |
| **CampusCopilot** | 内置确定性桩对象（刻意保留 L1 / L2 / L6 三类缺陷） | 5 条种子 | 3 PASS / 2 FAIL（自检基线） |
| **外部 HTTP / OTel 智能体** | 通过 `agents add` 注册 HTTP 端点或 `import-otel` 导入标准 OTLP JSON | 自定义 | 支持在线实测、离线回放与能力分级归因 |

---

## 设计系统与品牌资产

AgentLens 的视觉体系以 **「棱镜分光（Prism Lens）」** 图标为基点——单束白光（单一 `pass/fail`）经 `A` 形棱镜折射为多层光束（L0–L6 归因），以 **暗场诊断台（`#0b0b0d`）** 为底、**透镜蓝（`#3b82f6`）** 为唯一主角光，完整设计规范见 [docs/DESIGN_SYSTEM.md](docs/DESIGN_SYSTEM.md)。

| 资产 | 路径 | 适用场景 |
|---|---|---|
| 主图标（暗场 / 浅色 / 1024px） | `docs/images/agentlens-icon.svg` · `-light.svg` · `.png` | 审计台侧栏、桌面端、文档、PPT |
| 极小 Favicon（16px 优化） | `docs/images/brand/favicon-16.svg` | 浏览器标签页与书签栏 |
| 无底透明标 / 单色印刷标 | `docs/images/brand/mark-*.svg` · `mono-*.svg` | 视频叠加、论文/申报书黑白印刷、水印 |
| 圆形头像 / 横版字标 / 宽幅封面 | `docs/images/brand/avatar-round.svg` · `wordmark-*.svg` · `banner-social.svg` | GitHub / B站 / 飞书头像、Social Preview |

---

## 合规红线

- 数据一律构造/脱敏，**公开材料不得出现真实学号、姓名、成绩**（`fixtures/` 里全是虚构数据）
- 不对学校真实系统做写操作或高频请求，用录制样本回放
- 不做自动修复：只给定位与证据，**修复前后的分数差值**才是成果
- 所有自动判定必须标注方法与适用范围，不包装成人工结论

---

## 里程碑

| 阶段 | 时间 | 状态 |
|---|---|---|
| M0 立地基 | 10/24–10/26 | ✅ repo 骨架 · trace schema · 一条用例跑通 |
| M1 骨架通 | 10/27–10/31 | ✅ 软帮手真实 agent 接入 + record/replay + 规则裁判 |
| M2 能归因 | 11/1–11/7 | ✅ LLM 忠实度裁判 + 159 条故障注入校准（99.4%）+ 盲评 $\kappa$ 复核 |
| M3 有火力 | 11/5–11/8 | ✅ 用例 354 条（自动生成 76.8%），覆盖官方七维度 |
| M4 能交付 | 11/9–11/12 | ✅ HTML 报告 · compare 门禁 · 缺陷清单 13 条 · D-012 修复验收 |
| M5 材料化 | 11/12–11/15 | ✅ 审计台重设计 · 两类外部智能体接入示例（`library` + `dsh`）· 作品介绍文档 |
| M6 封板与平台演进 | 12/15–12/18 | ✅ 提交包组装校验 · 账号与 RBAC · 通用故障注入/裁判 · OTel 导入 · SQLite 索引 · Agent 注册表 · MCP Server |
| M7 跨平台桌面端与界面打磨 | 12/22–12/24 | ✅ Tauri v2 无边框桌面端 + 内置 Python 运行时 + 双端两档粒子启动画面 + 审计台界面与微动效打磨 + 双平台 CI（macOS `.dmg` 与 Windows `.msi`/`.exe`） |
| M8 通用行为检测与安全审计平台升级 | 12/25 | ✅ 内置内网场景模板 + 同步确定性规则/异步 LLM 语义复判 + Shadow/Enforce 四档处置 + 脱敏告警与 Webhook 上报 + 独立探测器 `agentlens-probe` + 内网守护代理 `/api/proxy/` + 实时检测口 `/api/guard/check` + 通用 `policy_tuning` 六步闭环 + 审计台 UI 融合与 MCP 审计扩展（14 Tools） |
| M9 双飞轮自进化与平台服务化 | 12/25–12/26 | ✅ 6 套场景模板与跨轮序列规则/整段会话复盘 + 三级仲裁（Rule < LLM < Human）与加权资源库 + 规则自动生成 `loop synthesize` + 红蓝对抗大纲展开/在线编辑/原生续聊/遗忘衰减曲线 + 跨智能体通用测试集与 CLI 主动体检（Agent/模型拒绝归因） + 内置 AI 助手（tool-calling + 两阶段确认） + Docker/Caddy 云端部署与 `--cloud` 安全收敛 |
| M10 体检对齐与终端看板 | 12/26 | ✅ 终端看板 `#/devices` + 审计台全站界面统一与设置中心 `#/settings` + 体检四态判定（绿 / 黄 / 红 / 跳过）与评测令牌防串扰 + 线上暴露面回溯 + 体检回放与发现处置 |
