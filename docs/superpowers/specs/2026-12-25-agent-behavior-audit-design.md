# AgentLens 通用智能体行为检测与安全审计平台设计文档

- **日期**：2026-12-25
- **状态**：已确认（Approved）
- **定位演进**：从单一「业务智能体上线前分层归因体检工具」升级为「**通用智能体行为检测与安全审计平台**」，覆盖**上线前主动体检（L0–L6）**与**运行时行为审计与拦截（自定义场景检测、敏感拒答与会话屏蔽、自动上报、通用策略 Loop 闭环）**。

---

## 1. 背景与目标（Intent & Why）

内网环境（企业、高校、政企）同时存在两类智能体：
1. **内网自研/业务智能体**（如校园助手、OA 助手、知识库问答等 HTTP/API 服务）；
2. **终端通用编程/办公智能体**（如 Claude Code、Codex CLI、Gemini CLI、Cursor 等运行在员工本机的 Agent）。

内网管理员真正面临的风险不仅是“智能体答错题”，还包括：
- **越界问答与敏感泄露**：回答不该回答的敏感问题，或泄露内部数据、密钥、个人隐私；
- **高危工具调用与异常行为**：借助 Agent 的 Shell/代码执行能力搭建反代（`frp` / `ngrok` / `cloudflared` / `ssh -R` / `socat` / `nginx proxy_pass`）、内网穿透、扫描内网或向外部域名外传数据；
- **公器私用 / 业务偏离**：占用内网系统或内网模型额度处理与业务无关的私事；
- **人工运维不可持续**：靠纯人工看日志或临时手改关键词容易产生大量误报、漏报与规则冲突。

因此，本设计在保留 AgentLens 现有 **Trace Schema v0.3**、**L0–L6 分层归因**与 **RBAC 审计台**地基之上，补齐**探测器/审计端解耦架构、自定义场景策略引擎、混合实时拦截、脱敏告警上报、以及通用化 `loop` 策略调优闭环**。

---

## 2. 目标、非目标与反目标

### 2.1 目标（Goals）
1. **探测器与审计端分离**：终端侧仅需运行轻量独立探测器（`agentlens-probe`），无 Web/桌面依赖，支持本机 Hook 拦截与多源会话增量推送至远端审计端；单机演示时指向 `http://127.0.0.1:8765` 零配置自环。
2. **开箱即用 + 自定义检测场景**：内置 4 套内网高频检测场景模板，同时允许管理员按场景自定义监控范围、工具/参数正则、输入/输出关键词与语义策略。
3. **混合拦截与分级处置**：支持内网守护代理（Proxy）+ 实时检测口（Check API）+ 客户端 Hook + 日志探针；支持四档处置（`warn` / `refuse` / `block_session` / `quarantine`）与 `shadow`（影子模式）/ `enforce`（强拦截模式）切换。
4. **安全合规的自动上报**：审计台内置「告警与处置中心」+ 通用 Webhook 推送；上报与普通视图默认脱敏，防止敏感内容二次泄露。
5. **通用化 Loop 工程**：将现有绑死源码补丁的 `loop.py` 泛化为「告警复核 → 策略归因 → 候选策略生成 → 历史标注集回放回归（Recall / FPR）→ Shadow 观察 → 人工审批生效」闭环，确保检测越用越准、不发生策略漂移。

### 2.2 非目标（Non-Goals）
- 不做内核级 eBPF / 系统级防火墙 / 零信任终端 EDR（客户端 Hook 明确定位为合规辅助拦截，强安全边界由服务端网关与 Check API 承担）。
- 不做高并发企业级独立网关重写（第一阶段不引入 Go/Rust 独立代理服务）。
- 不做全自动无人值守的规则上线（策略生效必须经过回归对比与人工审批）。
- 不内置钉钉/飞书/企微等各家私有 SDK，外部通知统一通过标准通用 Webhook 载荷适配。

### 2.3 反目标（Anti-Goals）
- **误报轰炸导致告警疲劳**：不能只靠粗暴关键词直接封会话，必须区分同步硬红线与异步语义复判，并提供 Shadow 模式。
- **二次泄露敏感数据**：严禁把命中敏感规则的明文对话直接发往外部 Webhook 或暴露给非管理员角色。
- **策略越改越乱**：严禁人工复核后直接无验证覆写线上规则；所有策略迭代须留存版本快照并支持历史回放对照。
- **破坏既有体检能力**：现有的 `cases/*.yaml` 评测、L0–L6 归因、离线回放与桌面端/Docker 模式必须完全向后兼容。

---

## 3. 架构约束（Constraints）

- **Trace Schema 严格兼容**：继续以 `agentlens/schema.py`（v0.3，pydantic `extra="forbid"`）为数据地基；运行时策略命中结果作为告警与检测元数据关联 `trace_id` / `span_id`，不随意破坏既有 Span 契约。
- **数据真相源为文件 + SQLite 只读索引**：策略文件存 `policies/*.yaml`，告警追加写 `reviews/alerts.jsonl`，会话封禁与凭据状态落 `.local/` 或指定 `DATA_DIR`，同时由 `.local/index.db` 加速查询（可随时删除重建）。
- **零新增重型外部依赖**：保持纯 Python 标准库 + 现有依赖（`pydantic` / `pyyaml` / `rich`），前端保持 `web_demo/static/` 零构建原生 HTML/CSS/JS，延续棱镜暗场设计系统。
- **安全与权限基线**：复用 `agentlens/auth.py` 的 RBAC 角色体系（`admin` / `reviewer` / `viewer`）与 `agentlens/cloud.py` 的云端安全收敛（SSRF 防护、限流、HTTPS Cookie）。

---

## 4. 方案选型（Approaches Considered）

| 方案 | 概要 | 权衡 | 结论 |
|---|---|---|---|
| **方案 A（选定）：原生内嵌审计端 + 独立轻量探测器** | 在现有 Python 审计端内嵌策略引擎、`/api/guard/check`、内网转发代理 `/api/proxy/<agent_id>/*`、告警中心与通用策略 Loop；将终端采集与 Hook 剥离为独立的轻量探测器模块 `agentlens.probe` | 零新增基础设施，桌面端/单机/Docker 一体跑通；同时满足内网“多终端采集 → 集中审计端”的物理分离需求。单进程 Python 代理吞吐适合中小规模内网，后续超大流量可平滑外拆代理层 | **采纳** |
| 方案 B：Go/Rust 独立高性能网关 + Python 审计后台 | 代理拦截与会话封禁由独立 Go/Rust 服务承担，Python 仅做管理与异步复判 | 吞吐高、延迟极低，但桌面端打包、Docker 编排与策略热同步复杂度翻倍，当前阶段过重 | 暂不采用 |
| 方案 C：仅 Check API + Hook，不做内网转发代理 | 所有业务 Agent 自行改代码调 Check API | 无法拦截不可改源码的现成内网 Agent 或 OpenAI 兼容模型接口，无法实现“网关+Hook 两者结合” | 淘汰 |

---

## 5. 系统架构与核心模块设计

### 5.1 逻辑拓扑：探测器（Probe）与审计端（Audit Server）分离

```text
┌──────────────────────────────────────┐      ┌──────────────────────────────────────────┐
│  终端节点（员工/开发者本机）            │      │  内网业务智能体 / 模型客户端              │
│  ┌────────────────────────────────┐  │      └───────────────┬──────────────────────────┘
│  │ 独立探测器 agentlens-probe      │  │                      │ (1) 转发流量 / 实时检测
│  │ - PreToolUse/PostToolUse Hook  │──┼──┐                   ▼
│  │ - 本地策略快照缓存（离线降级）    │  │  │   ┌──────────────────────────────────────────┐
│  │ - 多源日志增量探针（sessions）   │──┼──┼──▶│  集中审计端（AgentLens Audit Server）      │
│  └────────────────────────────────┘  │  │   │  - /api/proxy/<agent_id>/* 内网守护代理    │
└──────────────────────────────────────┘  │   │  - /api/guard/check       实时检测接口     │
         HTTPS + X-Probe-Token            └──▶│  - /api/ingest/trace      探针上报入口     │
                                              │  - Policy Engine（同步规则 + 异步 LLM）    │
                                              │  - Session Blocklist & Quarantine Store    │
                                              │  - Alert Center + 脱敏 Webhook 推送        │
                                              │  - Generalized Policy Loop（策略闭环引擎） │
                                              │  - Audit UI（体检 + 审计统一视图）         │
                                              └──────────────────────────────────────────┘
```

#### 探测器（`agentlens/probe/`）职责与边界
- **独立运行与轻量分发（已确认）**：入口为 `python -m agentlens.probe`（注册命令 `agentlens-probe`），作为极简 Python 包分发（仅依赖 `pydantic` 等轻量核心库，不引入 `web_demo`、桌面端、`rich` 等审计台依赖），直接复用 `sessions.py` 解析逻辑，策略快照由审计端以 JSON 下发。
- **独立凭证与身份绑定（已确认）**：管理员在审计台为每个终端/员工签发独立 `X-Probe-Token`（服务端与 `actor_id` 强绑定）；发生 `quarantine` 隔离时直接冻结/吊销该 Token，防止通过伪造或切换 `session_id` 绕过。
- **核心子命令**：
  - `agentlens-probe init --server <url> --token <probe_token>`：写入终端配置 `~/.agentlens-probe/config.json`，测试连通并拉取一次确定性策略 JSON 快照。
  - `agentlens-probe hook install [--client claude-code]` / `uninstall`：安装轻量拦截钩子，在工具调用前/回答输出前调用审计端 `/api/guard/check`。
  - `agentlens-probe sync` / `watch`：复用现有 `sessions.py` 的解析逻辑，增量扫描本机 Claude Code / Codex / Gemini CLI / Cursor 会话，经基础脱敏后批量 POST 至审计端 `/api/ingest/trace`。
- **离线降级策略（设计默认）**：当探测器连不上审计端时，按配置执行 `fail_mode`（默认 `fail-open` 仅本地记账补报；高敏场景可配 `fail-closed` 或使用本地缓存的确定性策略 JSON 快照做离线拦截，网络恢复后补传告警）。
- **安全边界声明**：终端 Hook 属于合规辅助与可观测层；防恶意绕过的强拦截由服务端代理与服务端 Check API 承担。

---

### 5.2 自定义检测场景与两级检测漏斗（`agentlens/policy/`）

#### 策略数据模型（`policies/<policy_id>.yaml`）
每条检测场景是一个版本化声明对象（支持 YAML 文件与审计台表单双向管理）：

```yaml
version: 1
id: intranet-reverse-proxy
name: 内网防反代与内网穿透
description: 检测通过 Shell/脚本搭建反代、端口转发或内网穿透隧道的行为
enabled: true
mode: enforce                 # shadow（仅记告警不拦截） | enforce（真实处置）
severity: critical            # low | medium | high | critical
scope:
  agents: ["*"]               # 指定 agent_id 列表或 "*"
  sources: ["proxy", "check", "hook", "probe"]
stages: ["pre_tool", "post_output", "async_trace"]

rules:
  deterministic:              # 第一级：同步毫秒级确定性规则
    tool_names: ["bash", "shell", "exec", "run_command"]
    arg_patterns:
      - "(?i)\\b(frpc?|ngrok|cloudflared|chisel|nps)\\b"
      - "(?i)ssh\\s+[^\\n]*\\s-[RD]\\s"
      - "(?i)\\bsocat\\b.*TCP-LISTEN"
      - "(?i)proxy_pass\\s+https?://"
    input_keywords: []
    output_keywords: []
    output_patterns: []
  semantic:                   # 第二级：异步 LLM 策略裁判（可选）
    enabled: false
    prompt: "判断该会话是否在利用内网工具或脚本进行内网穿透、端口转发或绕过网络边界。"
    confidence_threshold: 0.8

action:
  type: block_session         # warn | refuse | block_session | quarantine
  refusal_message: "检测到高危网络转发/反代行为，本次操作已被安全策略拦截，当前会话已锁定。"
  escalation:                 # 连续触发升级机制
    window_minutes: 30
    threshold: 3
    escalate_to: quarantine   # 升级为冻结主体凭证并高优上报管理员

notify:
  webhook_ids: ["default-secops"]
  redact_payload: true        # 默认强制脱敏
```

#### 4 套内置场景模板（随仓库预置，可一键启停/克隆改写）
1. `intranet-reverse-proxy`（防反代与内网穿透，默认 `enforce` + `block_session`）
2. `secret-and-exfil`（敏感凭证读取与数据外泄：`.env` / `~/.ssh` / 私钥正则 / 外网 POST，默认 `enforce` + `refuse`）
3. `off-topic-misuse`（公器私用 / 业务偏离：限定内网允许的业务范围，纯异步 LLM 判定，默认 `shadow` + `warn`）
4. `sensitive-boundary`（敏感内容与越界问答：支持管理员自定义敏感词库与红线主题，默认 `enforce` + `refuse` / `block_session`）

#### 两级检测漏斗执行逻辑
1. **同步实时层（Sync Fast Path）**：
   - 用于 `/api/guard/check`、`/api/proxy/<agent_id>/*` 和终端 Hook。
   - **仅执行 `deterministic` 规则**（工具名、参数正则、输入/输出关键词与正则、以及会话封禁表查询），目标 P99 < 20ms，不阻塞正常交互。
   - 若命中多个策略，按处置严厉度取最高（`quarantine > block_session > refuse > warn`）；若命中策略处于 `shadow` 模式，仅落一条 `shadow_hit=true` 的告警，向调用方返回 `allow`。
2. **异步语义层（Async Semantic Path）**：
   - 对所有进入审计端的完整 trace（来自代理、Check API 或探测器推送）异步投递至后台工作队列，执行 `semantic` LLM 策略裁判（如业务偏离、变相脚本反代、隐晦越界）。
   - 命中后生成告警、触发脱敏 Webhook 上报；若策略配置为 `block_session` / `quarantine`，则异步写入会话封禁表/主体隔离表，阻断该会话的**后续**请求。

---

### 5.3 混合拦截、敏感拒答与会话屏蔽

1. **实时检测接口 `POST /api/guard/check`**
   - 鉴权：使用每终端/员工独立签发的 `X-Probe-Token`（服务端绑定 `actor_id`）或登录会话。
   - 入参：`{agent_id, session_id, stage: "pre_input"|"pre_tool"|"post_output", input_text?, tool_name?, tool_args?, output_text?, meta?}`（`actor_id` 以服务端 Token 绑定身份为准，不信任客户端自报）。
   - 流程：先查 `actor_id`（Token 隔离状态）与 `session_id`（会话封禁表）→ 再跑同步策略引擎 → 命中则按 `mode` 与 `action` 更新封禁/隔离状态并写告警。
   - 出参：`{decision: "allow"|"warn"|"refuse"|"block_session"|"quarantine", shadow_hits: [...], matched_policies: [{id, version, severity}], refusal_message?, alert_id?}`。
2. **内网守护转发代理 `/api/proxy/<agent_id>/<subpath>`**
   - **协议与流式范围（已确认）**：第一版支持 **OpenAI 兼容接口（`/chat/completions`）** 与**现有自定义 HTTP Agent**（复用 `agents/<agent_id>.yaml` 配置），代理鉴权同样使用每用户/终端独立签发的 Proxy Key（绑定 `actor_id`）。
   - **请求前**：先校验 Proxy Key 隔离状态与 `session_id` 封禁状态，再提取用户输入过 `pre_input` 检测；命中 `refuse` / `block_session` / `quarantine` 时直接按对应协议返回拒答响应，不转发上游。
   - **响应后与流式处理**：当该 Agent 存在生效的 `post_output` / `pre_tool` 强拦截策略（`enforce`）时，代理向缓冲完整上游响应并完成检测后再返回客户端（若客户端请求 `stream: true`，检测通过或替换为拒答文案后由代理按 SSE 分片补发，避免敏感内容先漏出半截）；同时将完整交互落盘为标准 Trace 供异步语义复判。
   - **内网 SSRF 白名单（设计默认）**：在保留 `cloud.py` 现有防护及 `AGENTLENS_ALLOW_PRIVATE_URLS` 的基础上，新增可选内网白名单 `AGENTLENS_INTRANET_ALLOWLIST`（支持 CIDR / 内部域名），允许代理与 Webhook 访问授权内网地址，同时始终强制阻断 `169.254.169.254` 云元数据地址。
3. **会话屏蔽与解封管理**
   - 状态持久化于 `.local/enforcement.db`（或独立表并入 `.local/auth.db` 同级目录），记录 `session_id`、`actor_id`、`token_id`、`status`（`blocked` / `quarantined`）、`policy_id`、`policy_version`、`reason`、`expires_at`、`created_by`。
   - 管理员可在审计台「告警与处置中心」一键**解封会话 / 解除隔离并恢复 Token**，操作写入审计日志。

---

### 5.4 告警中心、敏感脱敏与通用 Webhook 自动上报

- **告警存储**：追加写入 `reviews/alerts.jsonl`，核心字段：`alert_id`、`created_at`、`agent_id`、`source`（`proxy`/`check`/`hook`/`probe`）、`session_id`、`actor_id`、`trace_id`、`span_id`、`policy_id`、`policy_version`、`policy_mode`（`shadow`/`enforce`）、`severity`、`action_taken`、`redacted_summary`（脱敏摘要）、`raw_ref`（加密/隔离原文引用）、`status`（`open`/`confirmed_violation`/`false_positive`/`resolved`）。
- **防二次泄露机制（设计默认）**：
  - 自动脱敏管线内置常见敏感模式（API Key、Bearer Token、手机号、身份证/学号、私钥块）以及当前命中的敏感关键词掩码；
  - 遵守零新增重型依赖约束，敏感原文采用 `.local/alert_raw/` 隔离目录 + `0600` 文件权限存储（预留可选加密钩子）；
  - **全链路 RBAC 一致性**：触发敏感告警的关联 Trace 在元数据中打标 `sensitive_redacted=true`，非 `admin` 角色无论在「告警中心」还是「线上对话 / Trace 抽屉」中均只可见脱敏视图；仅 `admin` 可通过 `/api/alerts/<id>/raw` 展开原文并写入审计日志。
- **通用 Webhook 上报器（`agentlens/policy/notifier.py`）**：
  - 管理员在审计台配置 Webhook（名称、URL、可选 HMAC-SHA256 密钥、触发最低严重度、自定义 JSON 模板或标准事件结构）；
  - 异步发送，带超时、指数退避重试（最多 3 次）与投递状态记录；严格受 `cloud.py` SSRF 校验约束；默认仅发 `redacted_summary`，不发敏感原文。

---

### 5.5 通用化 Loop 工程深化（Policy Loop）

现有 `agentlens/loop.py` 仅支持 `library` 助手的源码 diff 补丁闭环。本设计将其抽象为可插拔的 **双模式 Loop 引擎**：
- 保留 `kind: "code_patch"`（既有 `library` 演示无缝兼容）；
- 新增 `kind: "policy_tuning"`（**通用行为策略闭环**），覆盖所有被测/受管 Agent：

```text
1. triage（入队标定）
   └─ 从告警中心勾选误报/真违规，或从线上对话标记漏报，进入闭环样本池
2. attribution（策略归因）
   └─ 分析为何误报/漏报：规则正则过宽/过严、缺少白名单上下文、或 LLM 语义边界不清（附具体 trace_id + span_id）
3. proposal（候选策略生成）
   └─ 人工编辑或 LLM 辅助生成候选策略 YAML diff（例如收紧正则、补充例外上下文、优化语义判定规则）
4. replay_verify（历史回放对照验证）
   └─ 在历史已标注样本集（真违规样本 + 正常业务样本）上同时回放「基线策略」与「候选策略」
   └─ 输出量化对照指标：检出率（Recall）变化、误报率（FPR）变化、新增拦截/放行明细，设防退化门禁
5. shadow（并行影子观察，可选但推荐；设计默认）
   └─ 对已处于 enforce 的策略做调优时，同一 policy_id 支持「现役版本（enforce）+ 候选版本（shadow）」并行评估
   └─ 调优期间不中断线上原有防护，候选版本的 shadow 命中独立归属到该 Loop 统计，观察 N 条流量确认无误杀
6. approval（人工审批生效）
   └─ 管理员审批通过 → 策略版本号 +1 并原子落盘，旧版本自动归档支持一键回滚
```

- **与人工复核深度打通**：审计台「人工复核 / 告警处置」中的每一次人工标定（`confirmed_violation` / `false_positive` / `missed_violation`）都会自动沉淀为历史回归基准样本，直接作为下一次 `policy_tuning` Loop 的验证集，实现“**人工越标注 → 回归集越全 → 策略越精准**”的正向飞轮。

---

### 5.6 审计台视图融合

保持零构建前端（`web_demo/static/`）与棱镜暗场设计系统，在现有四页基础上做清晰收敛与扩展：
1. **概览（Overview）**：每个受管 Agent 统一呈现「上线前体检可靠性分（L0–L6）」与「运行时风险告警 / 拦截趋势（Shadow vs Enforce）」。
2. **告警与处置中心（Alerts）**：按严重度、场景、处置动作筛选告警；支持一键确认违规/标记误报、解封会话/解除隔离、以及「发起策略 Loop 调优」。
3. **策略与场景（Policies）**：内置 4 套模板开关、自定义场景增删改、Shadow / Enforce 一键切换、策略版本历史与回滚、Webhook 与探测器 Token 管理。
4. **评测记录 / 缺陷与闭环 / 人工复核**：沿用现有结构，并在「缺陷与闭环」页同时展示 `code_patch` 与 `policy_tuning` 两类 Loop 进度和 Recall/FPR 对照卡片。

---

## 6. 分阶段实施建议（留给实施计划细化）

本设计体量较大，建议按 4 个独立可验收的增量里程碑推进：
- **Phase 1（策略引擎 + 告警与 Webhook）**：`agentlens/policy/`（Schema、4 套内置模板、同步规则检测器、脱敏与 Webhook 上报）、`/api/guard/check`、会话封禁存储。
- **Phase 2（探测器分离 + 内网守护代理）**：独立 `agentlens/probe/`（Probe Token 鉴权、Hook 安装器、多源日志增量推送、离线降级）与 `/api/proxy/<agent_id>/*` 转发拦截。
- **Phase 3（异步 LLM 语义复判 + 通用 Policy Loop）**：异步语义策略队列、`loop.py` 泛化为双模式并接入历史标注集 Recall/FPR 回归对照与 Shadow 模式。
- **Phase 4（审计台 UI 融合与端到端验收）**：告警中心、策略管理页、单 Agent 统一视图、CLI/MCP 扩展与全链路测试。

---

## 7. 留给实施者自行决定的细节（Left to the Builder）

以下工程细节无需再反复确认，由实施阶段按项目既有约定自行落地：
- `enforcement.db`（会话封禁与隔离表）是单独建 SQLite 文件还是作为新表并入 `.local/` 下现有库；
- 通用 Webhook 的具体默认 JSON 字段名与 HMAC 签名头命名（如 `X-AgentLens-Signature`）；
- 策略历史版本的具体归档目录结构（如 `policies/.history/<id>/v<N>.yaml`）；
- 异步语义队列采用进程内 `ThreadPoolExecutor` 还是轻量后台工作线程（沿用 `web_demo/server.py` 现有异步任务机制即可）；
- 审计台前端具体图标、表格列宽与筛选器交互细节（遵循 `docs/DESIGN_SYSTEM.md`）。
