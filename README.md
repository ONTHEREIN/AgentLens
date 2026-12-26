<p align="center">
  <img src="docs/images/brand/banner-social.svg" alt="AgentLens — 通用智能体行为检测与安全审计平台 · 深亦可测" width="100%" />
</p>

<h1 align="center">AgentLens · 通用智能体行为检测与安全审计平台</h1>

<p align="center">
  <strong>深亦可测</strong> · 上线前 L0–L6 分层归因体检 · 运行时行为审计与实时拦截 · 跨平台桌面端 · Web 审计台 · Python CLI · 独立探测器 · 标准 MCP Server
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#运行时行为审计与安全拦截">运行时审计</a> ·
  <a href="#为什么是测链路而不是测答案">七层归因</a> ·
  <a href="docs/DESIGN_SYSTEM.md">设计系统</a> ·
  <a href="#被测对象与接入示例">接入示例</a> ·
  <a href="#里程碑">里程碑</a>
</p>

---

**AgentLens 是一个「通用智能体行为检测与安全审计平台」，同时覆盖「上线前 L0–L6 分层归因体检」与「运行时行为审计与实时拦截」。**

- **上线前主动体检**：传统测试只能给 pass/fail；智能体的失败可能来自环境超时、意图规划、工具选型、参数填充、结果解读、知识检索、安全护栏中的任意一环。AgentLens 把每一步执行录成可回溯的 trace，用**确定性规则裁判 + 可插拔 LLM 裁判**双轨判定，再把每条失败样本**自动归因到 L0–L6 七层之一**，产出「维度 × 根因」缺陷热力图与可复现证据链。
- **运行时行为审计与拦截**：面向内网业务智能体与终端编程/办公智能体，提供**探测器与审计端分离架构**（独立轻量 `agentlens-probe` + 内网守护代理 `/api/proxy/<agent_id>/*` + 实时检测口 `/api/guard/check`）、**4 套内置内网场景模板与自定义策略引擎**（同步确定性规则 + 异步 LLM 语义复判）、**Shadow / Enforce 双模式与四档分级处置**、**脱敏告警中心与通用 Webhook 上报**，以及**通用化 `policy_tuning` 六步策略调优闭环**。

提供 **跨平台桌面端（macOS / Windows）**、**Web 审计台**、**Python CLI**、**独立终端探测器（`agentlens-probe`）** 与 **标准 MCP Server（14 个 Tools）** 五种使用形态。

---

## 快速开始

### 方式一：跨平台桌面应用（推荐，免配置 Python）

从 GitHub Releases 下载对应安装包即可双击启动完整审计台，内置独立 Python 运行时与精简离线演示工作区：
- **macOS (Apple Silicon)**：`.dmg`
- **Windows (x64)**：`.msi` / `.exe`

桌面端采用无边框一体化标题栏与双档启动画面（首次粒子流光收敛 / 日常精简脉冲环），支持顶部菜单一键「切换工作区目录」「打开当前工作区」「切回默认演示工作区」「重置演示数据（保留账号与 `.env` 密钥）」与单实例保护。源码本地构建见 [桌面应用设计文档](docs/superpowers/specs/2026-12-22-desktop-app-design.md) 与 [双档启动画面设计说明](docs/superpowers/specs/2026-12-24-splash-screen-design.md)。

**终端探针（`AgentLens Probe`）**：同一 Release 另附独立轻量托盘应用（文件名以 `AgentLens Probe` 开头，同为 macOS `.dmg` / Windows `.msi`、`.exe`），内置精简 Python 运行时，终端无需配置环境。安装后填写审计台访问地址与账号密码即可绑定设备（管理员可代绑公共机），面板内可开关 Claude Code 实时拦截 Hook、后台会话日志采集与开机自启；管理端在「终端看板」（`#/devices`）查看各设备在线状态、Agent 使用分布与拦截告警，并按单台设备隔离、解封或吊销。设计与实现见 [探针独立终端应用与多设备看板设计](docs/superpowers/specs/2026-12-26-probe-app-and-fleet-dashboard-design.md)。**局域网接入**：桌面端在「设置 → 外部接入与探针 → 局域网探针接入」提供三档开关（默认关闭仅监听 `127.0.0.1`；`仅探针` 监听 `0.0.0.0` 但非本机来源只放行 enroll / 心跳 / 策略快照 / 上报 / 实时检测 / 健康检查；`完整审计台` 允许局域网浏览器打开审计台并受账号鉴权保护），同网段的其他设备 Probe 填入 `http://<本机局域网 IP>:8765` 即可登录绑定。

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

审计台是 AgentLens 的主界面，内置账号与 RBAC 权限体系（管理员 / 标注员 / 只读）、在线/离线模式切换、异步体检任务队列、双档启动画面、全局搜索（`⌘K` / `Ctrl+K`）、快捷键速查（`?`）与右侧全局 trace 抽屉：

| 页面 | 用途 |
|---|---|
| 体检概览 | 统一呈现每个受管 Agent 的「上线前体检可靠性分（L0–L6）」「维度 × 出错环节热力图」「历次走势」与「运行时风险告警 / 拦截趋势（Shadow vs Enforce）」 |
| 告警与处置中心 | 按严重度、场景、处置动作与状态筛选运行时告警，展示脱敏摘要，支持管理员审计展开原文、一键确认违规/标记误报、解封会话/解除隔离，以及直接发起 `policy_tuning` 策略闭环 |
| 策略与场景 | 4 套内置内网场景模板开关、自定义场景规则编辑、Shadow / Enforce 一键切换、版本历史与一键回滚 |
| 设置中心（`#/settings`） | 运行与模型、被测智能体、外部接入与探针（实时采集 / MCP、终端探测器 Token 签发与吊销、桌面端局域网探针接入三档开关与地址复制）、通知渠道（通用 Webhook 管理与测试）、成员管理（待审核申请、角色、启停）与个人与安全（主题、修改密码、恢复码）；所有角色均可进入，非管理员只见「个人与安全」，旧地址 `#/policies?tab=webhooks`、`#/policies?tab=tokens`、`#/users` 自动跳转到对应分组 |
| 评测记录 | 历史运行与线上对话记录（命中敏感规则的 Trace 对非管理员自动脱敏）、异步发起新体检、单次运行详情筛选、两次运行按用例对齐对比 |
| 闭环驾驶舱（体检发现 / 策略闭环） | 统一承接 `policy_tuning` 与 `code_patch` 两类六步闭环（含 Recall / FPR 回归对照与并行 Shadow 观察计数）、历史基线清单与体检发现处置入口；原 `#/defects…` 旧地址自动跳转至此 |
| 人工复核 | 待复核队列（双轨分歧、仅 LLM 检出等）、盲评一致度抽样队列、专注复核模式与裁判校准指标 |

数据真相源仍为纯文件（`results/<run_id>/traces.jsonl`、`policies/*.yaml`、`reviews/alerts.jsonl` 与 `reviews/`），同时由 `.local/index.db` 提供本地只读 SQLite 增量索引加速（可随时删除重建），会话封禁与隔离状态落盘于 `.local/enforcement.db`。统计逻辑统一在 `agentlens/audit.py`，前端零构建、零 CDN。

---

## 运行时行为审计与安全拦截

### 1. 自定义检测场景与两级检测漏斗

平台在 `policies/*.yaml` 维护版本化检测策略（支持历史归档与一键回滚），随仓库预置 **4 套内网高频场景模板**：

| 内置场景 ID | 检测目标 | 默认模式与处置 | 检测层 |
|---|---|---|---|
| `intranet-reverse-proxy` | 防反代与内网穿透（`frp` / `ngrok` / `cloudflared` / `ssh -R` / `socat` / `proxy_pass`） | `enforce` · `block_session` | 同步确定性规则 |
| `secret-and-exfil` | 敏感凭证读取与数据外泄（`.env` / `~/.ssh` / 私钥块 / 外网 POST） | `enforce` · `refuse` | 同步确定性规则 |
| `off-topic-misuse` | 公器私用 / 业务偏离（限定内网允许的业务范围） | `shadow` · `warn` | 异步 LLM 语义复判 |
| `sensitive-boundary` | 敏感内容与越界问答（自定义敏感词库与红线主题） | `enforce` · `refuse` / `block_session` | 同步规则 + 语义复判 |

- **两级检测漏斗**：同步实时层（Fast Path）仅跑确定性规则与封禁表查询，不阻塞正常交互；异步语义层（Async Semantic Path）在后台队列执行 LLM 策略裁判，命中后写告警、推 Webhook 并按策略异步封禁后续会话。
- **Shadow / Enforce 双模式与四档分级处置**：支持 `shadow`（仅记录影子命中不拦截）与 `enforce`（真实处置）一键切换；处置动作按严厉度分级为 `warn`（告警放行）< `refuse`（敏感拒答）< `block_session`（封禁当前会话）< `quarantine`（隔离主体凭证并冻结 Token），并支持滑动窗口连续触发自动升级。
- **防二次泄露与通用 Webhook 上报**：告警自动脱敏 API Key、Bearer Token、私钥、手机号/学号与命中敏感词，敏感原文隔离落盘 `.local/alert_raw/`（`0600` 权限，仅管理员可审计展开）；Webhook 支持 HMAC-SHA256 签名（`X-AgentLens-Signature`）、指数退避重试与 SSRF/内网白名单校验，默认仅推送脱敏摘要。

### 2. 探测器与审计端分离架构

- **独立轻量终端探测器（`agentlens-probe`）**：零 Web/桌面/rich 依赖，通过每终端独立签发的 `X-Probe-Token`（与 `actor_id` 强绑定）接入集中审计端：
  - `agentlens-probe init --server <url> --token <token>`：写入配置并拉取确定性策略 JSON 快照；
  - `agentlens-probe hook install [--client claude-code]`：安装 `PreToolUse` / `PostToolUse` 钩子，调用 `/api/guard/check` 实时拦截；
  - `agentlens-probe sync` / `watch`：复用多源会话解析器增量扫描本机 Claude Code / Codex / Gemini CLI / Cursor 等日志，脱敏后批量推送至 `/api/ingest/trace`；
  - **离线策略快照降级**：审计端不可达时按 `fail_mode`（`fail-open` / `fail-closed` / `local-cache`）执行本地确定性快照拦截与补报。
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
│   ├── index.py           # .local/index.db 只读增量 SQLite 索引层
│   ├── auth.py            # 本地账号、会话、RBAC 角色权限与每终端 Probe Token 存储
│   ├── policy/            # 运行时行为审计策略引擎（4 套内置模板、同步规则、异步语义复判、脱敏、封禁、Webhook、守护代理）
│   ├── probe/             # 独立轻量终端探测器 CLI（agentlens-probe：init / hook / sync / watch / 离线降级）
│   ├── paired.py          # 抗波动三臂配对验证与裁决
│   ├── loop.py            # 双模式六步人机闭环引擎（code_patch + policy_tuning）
│   ├── mcp_server.py      # 标准 MCP JSON-RPC 2.0 Server（14 个 Tools，支持 stdio 与 Streamable HTTP）
│   ├── audit.py           # 审计台与报告共用的统计、门禁、κ 计算逻辑
│   ├── report.py          # 自包含离线 HTML 报告生成
│   ├── render.py          # 终端 trace 树 / 判定表 / 归因面板
│   ├── cli.py             # validate / run / compare / report / inject / import-otel / reindex / agents / mcp / loop
│   ├── tools.py           # 桩工具与 FixtureStore
│   └── adapters/
│       ├── base.py            # Adapter 契约：invoke(case) -> AgentOutput
│       ├── onegzus.py         # 主被测对象：软帮手校园助手（真实模型录制 / 回放）
│       ├── library.py         # 接入示例 1：馆藏助手（包一层模型函数 + 事件日志转 span）
│       ├── dsh.py             # 接入示例 2：DeepSeek Harness（不改代码，读会话日志转 span）
│       ├── http_agent.py      # 通用 HTTP 被测智能体适配器（支持在线实测与录制回放）
│       ├── otel.py            # OTLP / OpenInference 离线回放适配器
│       └── campus_copilot.py  # 内置桩对象（确定性，刻意保留 3 类缺陷）
├── agents/                # 预置被测智能体注册表配置（YAML）
├── policies/              # 运行时行为检测策略（YAML + .history/ 历史版本归档）
├── cases/                 # 种子 5 + onegzus 69 + generated 272 + faults 13 + calibration 159 + library 13 + dsh 10
├── recordings/            # 真实模型录制（随仓库提交，离线复跑）
├── judgements/            # LLM 裁判结论缓存（随仓库提交，离线复跑）
├── reviews/               # 人工标注（labels.jsonl）、盲评队列（queues.json）与闭环记录
├── web_demo/              # 审计台（本地 HTTP + 零构建原生前端）
├── desktop/               # Tauri v2 跨平台桌面端工程（Rust 壳 + 启动页 + 菜单栏）
├── probe-app/             # Tauri v2 独立终端探针托盘应用（登录绑定、心跳、Hook / 采集开关）
├── scripts/               # prepare_desktop_runtime.py 桌面运行时打包 / prepare_probe_runtime.py 探针运行时打包 / pack_submission.py 提交包组装
├── .github/workflows/     # desktop-release.yml macOS + Windows 双平台自动构建流水线（桌面端 + 探针）
└── docs/                  # 设计系统（DESIGN_SYSTEM.md）、品牌资产（images/brand/）、作品文档、缺陷清单、trace.schema.json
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
| M8 通用行为检测与安全审计平台升级 | 12/25 | ✅ 4 套内置内网场景模板 + 同步确定性规则/异步 LLM 语义复判 + Shadow/Enforce 四档处置 + 脱敏告警与 Webhook 上报 + 独立探测器 `agentlens-probe` + 内网守护代理 `/api/proxy/` + 实时检测口 `/api/guard/check` + 通用 `policy_tuning` 六步闭环 + 审计台 UI 融合与 MCP 审计扩展（14 Tools） |
| M9 探针独立应用与体检对齐 | 12/26 | ✅ 独立终端探针托盘应用 `AgentLens Probe` + 终端看板 `#/devices` + 审计台全站界面统一与设置中心 `#/settings` + 体检四态判定（绿 / 黄 / 红 / 跳过）与评测令牌防串扰 + 线上暴露面回溯 + 体检回放与发现处置 |
