# AgentLens 平台通用化与工程演进 PRD

- **文档版本**：v1.0
- **日期**：2026-12-18
- **适用分支 / 基线**：AgentLens `feat/agent`（Trace Schema v0.3）
- **关联技术规格**：[2026-12-18-platform-evolution-spec.md](./2026-12-18-platform-evolution-spec.md)

---

## 1. 背景与问题陈述

AgentLens 已经建立起区别于 LangSmith / Langfuse / DeepEval 等成熟平台的核心护城河：**物理证据驱动的 L0–L6 七层根因归因、基于故障注入与盲评 $\kappa$ 的裁判自校准、抗波动三臂配对验证与六步人机闭环、以及零网络依赖的确定性离线复跑**。

但在向更广泛的真实智能体团队推广时，当前版本暴露出三个结构性短板：

1. **业务耦合过重，迁移成本高**：
   - `agentlens/inject.py` 中的变异算子硬编码了校园助手（`onegzus`）的工具名、互换表与参数规则（`make_plan`、`get_grades`、`term/year/week`），接入新智能体后无法直接复用故障注入校准能力。
   - `agentlens/judge/llm.py` 中的 Prompt 规则内置了校园业务术语（学分、绩点、当前学期、教学周），且只支持单一忠实度裁判维度。
2. **接入门槛高，缺乏标准协议兼容**：
   - 新被测对象必须手工编写 `BaseAdapter` 并翻译为 AgentLens 专属强类型 Span；不暴露显式 `plan` 或 `guardrail` 的开源框架（LangGraph、OpenAI Agents SDK、CrewAI、Claude Code 等）无法零改代码接入，或因缺少 `plan` span 触发误归因。
3. **文件全扫架构在规模化下存在性能瓶颈**：
   - 审计台（`web_demo/server.py` + `agentlens/audit.py`）每次请求现扫 `results/*/traces.jsonl` 与 `reviews/labels.jsonl`；当样本量从百级增长到万级时，概览、走势、热力图与筛选接口响应延迟与内存占用会显著恶化。

---

## 2. 产品目标与成功指标

### 2.1 核心目标

| 目标 | 描述 | 衡量指标（验收基准） |
|---|---|---|
| **G1 通用解耦** | 故障注入与 LLM 裁判脱离特定业务硬编码，支持通过配置/插件适配任意工具型 Agent | 159 条 `onegzus` 校准集结果 100% 保持一致；`library` 等非校园套件不改源码即可生成并运行通用变异校准集 |
| **G2 零改造接入** | 支持通过 OpenTelemetry (OTLP) / OpenInference 标准导入外部 Agent Trace，并按可观测能力分级归因 | 任意符合 OpenInference 规范的 OTLP JSON 可通过一条 CLI 命令导入并产出 L0–L6 热力图；缺失 `plan` 时不误报 L1 |
| **G3 万级流畅审计** | 引入本地只读 SQLite 索引层，在不改变 Git 文件真相源的前提下大幅提升审计台查询性能 | 10,000 条模拟 Trace 规模下，概览/运行列表/热力图/筛选接口 P95 < 100ms；统计结果与原文件现算 100% 逐字段一致 |

### 2.2 不可破坏的产品红线（Non-Negotiables）

1. **纯文件真相源不变**：`results/`、`reviews/`、`recordings/`、`judgements/` 仍为唯一真相源；索引文件落在 `.local/` 且被 `.gitignore` 忽略，删除后可一键重建。
2. **极简依赖**：核心运行库不引入重型外部数据库（ClickHouse / Postgres）或重型 OTel Collector 进程；优先复用 Python 标准库（`sqlite3`、`http.server`）。
3. **离线确定性与向后兼容**：现有回放、冻结校验（`freeze.py`）、历史 `judgements/` 缓存与 `reviews/labels.jsonl` 指纹保持 100% 兼容。
4. **诚实归因**：当外部 Agent 缺少某类 Span（如无显式规划或无规则护栏）时，显式降级并在 UI/报告中标注未覆盖能力，**绝不伪造 Span，也绝不硬凑归因层**。

### 2.3 非目标（Out of Scope）

- 本期不做分布式任务队列、多机集群调度或 SaaS 多租户改造。
- 本期不做在线实时流式告警（Alerting）与生产计费系统。
- 本期不改造六步闭环引擎（`loop.py`）的多文件/容器化自动补丁能力（留待下一期独立规划）。

---

## 3. 目标用户与典型场景

1. **AI 测试 / 评测工程师**
   - 接入一个新业务智能体（如客服、法务、研发助手）时，只需提供一份 `tools.yaml` 和领域裁判 Profile，即可在 10 分钟内启用“双轨裁判 + 故障注入自校准”。
2. **Agent 框架开发者（LangGraph / OpenAI Agents SDK / MCP 用户）**
   - 不想为评测重写一套 Adapter；开启框架自带的 OTel 导出，将 OTLP JSON 喂给 AgentLens，直接获得分层归因热力图与基线门禁，且系统明确提示“由于未上报 `plan` span，L1 仅覆盖不收敛与规划冗余”。
3. **质量负责人 / 审计台重度用户**
   - 仓库积累了数十次正式运行、上万条 Trace 与数千条人工盲评标注；打开审计台概览、切换对象、对比两次运行、查看趋势图时保持毫秒级响应，同时点开任意单条抽屉仍能看到 100% 原始 Span 证据链。

---

## 4. 功能需求详述

### 模块 A：通用故障注入与可插拔裁判（Phase 1）

#### A1. 工具目录配置与通用变异引擎（P0）
- **套件级工具声明**：支持在套件目录放置 `tools.yaml`（如 `cases/library/tools.yaml`），或由 Adapter 声明工具 Schema，包含：
  - 工具名称与参数 JSON Schema（类型、枚举、格式/正则约束）
  - 业务邻近分组 `confusion_groups`（用于指导 `swap_tool` 挑选易混淆目标）
  - 可选的 `plan_tool` 名称（未配置时自动跳过 `drop_plan` / `plan_drift`）
- **通用变异算子**：
  - `swap_tool`（L2）：优先在同 `confusion_groups` 内替换；未配置分组时按参数名重合度自动挑选相邻工具。
  - `wrong_arg`（L3）：读取参数 Schema，针对 `enum`（换项）、`integer/number`（边界内偏移）、`string` 日期/模式生成**合法但错误**的取值。
  - `bad_arg`（L3）：读取参数 Schema，构造**违反 Schema** 的非法类型或格式（如整数填非数字字符串、破坏正则或必填项）。
  - `drop_plan` / `plan_drift`（L1）、`answer_tamper`（L4）、`truncate`（L0）：保持通用逻辑，仅当录制满足前置条件时生成。
- **向后兼容 Profile**：内置 `onegzus` 兼容配置，保障现有 159 条校准集结果完全一致。
- **CLI 扩展**：`python -m agentlens inject <cases_dir> [--tools <tools.yaml>] [--out <dir>]`。

#### A2. 可插拔裁判插件与 Domain Profile（P0）
- **裁判插件抽象**：将双轨裁判中的 LLM 裁判升级为可注册插件机制（`JudgePlugin`），每个插件独立声明名称、版本号、适用条件与判定输出（`CheckResult`）。
- **忠实度裁判解耦**：
  - 拆分出**通用忠实度底座 Prompt**（只关注事实出处、数值复算、空观测不编造、rubric 满足度，不含校园业务词）。
  - 支持通过 YAML Domain Profile（如 `profiles/campus.yaml`、`profiles/general.yaml`）注入业务上下文解释规则与额外评判条款。
  - 缓存隔离与兼容：当使用默认 `campus` Profile（等价于当前 `faithfulness-v2`）时，`cache_key` 保持与历史 `judgements/*.json` 逐字节一致，不触发重复调用。
- **配置入口**：支持在套件配置、CLI 参数（`--judge-profile <name>` / `--judges faithfulness,...`）中指定启用的裁判插件与 Profile。

---

### 模块 B：OTel / OpenInference 转换层与归因能力分级（Phase 2）

#### B1. OTLP / OpenInference 导入与本地接收（P0）
- **离线文件导入**：新增 `python -m agentlens import-otel <input.json|dir> --suite <name> [--out recordings/otel/]`，将标准 OTLP JSON（支持 OpenInference 语义约定与 OpenTelemetry GenAI 语义约定）转换为 AgentLens 标准录制与 Span。
- **轻量本地接收器（P1）**：新增 `python -m agentlens otel-serve [--port 4318] [--out recordings/otel/]`，基于标准库 `http.server` 监听 `/v1/traces`（JSON），接收开发态 Agent 实时上报并落盘为离线录制文件，供后续回放、冻结与门禁对比。
- **OTel Adapter**：新增 `otel` 适配器（`--adapter otel`），从 `recordings/otel/<case_id>.json` 回放翻译后的 `AgentOutput`，无缝接入 `run / compare / report / audit` 全管线。

#### B2. 能力分级与归因降级（P0）
- **能力声明**：每个 Adapter 与每条 Trace 在 `meta.capabilities` 中显式声明具备的观测能力集合（如 `plan`、`tool_call`、`observation`、`retrieve`、`generate`、`guardrail`、`memory`）。
- **归因器分级行为**：
  - 若 `plan` 不在 `capabilities` 中：`attribute.py` 不触发“缺少 `plan` span → L1”的规则，L1 仅用于判定「未收敛（轮数耗尽）」与「规划冗余（多调工具/超预算）」。
  - 若 `guardrail` 不在 `capabilities` 中：不把“缺失 `guardrail` span”当成规则护栏失效，仅在用例显式声明拒答期望时结合 `answer_refusal` 给出提示并标记受限归因。
- **透明化呈现**：
  - 归因理由（`layer_reason`）与 Trace `meta.attribution_mode` 明确记录当前为 `full` 还是 `degraded`（以及缺失的能力列表）。
  - 审计台概览热力图与离线 HTML 报告中，对当前被测对象未覆盖的归因层给出清晰标识（提示“未上报对应 Span，该层仅部分覆盖”）。

---

### 模块 C：只读 SQLite 索引层（Phase 3）

#### C1. 单向派生索引与增量同步（P0）
- 在 `.local/index.db` 维护 `runs`、`traces`、`labels` 与 `file_watermarks` 表。
- 每次查询或启动时按文件 `mtime_ns + size` 检测变更，仅增量解析新增或修改的 `traces.jsonl` / `labels.jsonl` / `summary.json` / `names.json`。
- 索引记录每条 Trace 在原始 `traces.jsonl` 中的字节偏移（`file_offset`, `file_len`），列表与统计走 SQLite，单条详情 `seek` 读原文件，确保原始证据链 100% 保真且索引体积可控。

#### C2. 审计台透明加速与自愈（P0）
- `audit.py` 的高频聚合接口（概览统计、历史走势、热力图矩阵、运行列表、按维度/归因层/状态筛选、盲评一致性统计）优先走 SQLite 索引。
- 索引版本不匹配或文件损坏时，自动重建；极端异常时静默回退到原文件扫描逻辑并记录警告，不中断服务。
- 提供维护命令：`python -m agentlens reindex [--rebuild] [--check]`（`--check` 校验索引与原文件统计一致性）。

---

## 5. 里程碑与交付节奏

| 阶段 | 包含模块 | 核心交付物 | 验收门禁 |
|---|---|---|---|
| **Phase 1** | 模块 A（解耦硬编码） | `tools.yaml` 规范、通用 `inject.py`、`JudgePlugin` + Domain Profile | 1. 现有全部单测与自检通过<br>2. `onegzus` 159 条校准集结果 0 差异<br>3. `library` 套件生成并跑通通用变异校准集 |
| **Phase 2** | 模块 B（OTel + 能力分级） | `ingest/otel.py`、`adapters/otel.py`、`import-otel` / `otel-serve`、`capabilities` 降级逻辑 | 1. 构造/录制一份 OpenInference OTLP JSON，零代码导入并跑出归因报告<br>2. 无 `plan` span 的 OTel Trace 不误报 L1<br>3. 审计台与 HTML 报告正确显示能力覆盖提示 |
| **Phase 3** | 模块 C（只读 SQLite 索引） | `agentlens/index.py`、`audit.py` 索引路由、`reindex` CLI | 1. 10,000 条模拟 Trace 压测：概览/热力图/筛选 P95 < 100ms<br>2. `reindex --check` 校验索引统计与原文件现算 100% 逐字段一致<br>3. 删除 `.local/index.db` 后自动重建，原功能无感知 |

---

## 6. 风险与应对

| 风险 | 影响 | 应对措施 |
|---|---|---|
| `judge/llm.py` 重构导致历史 `judgements/*.json` 哈希变化 | 离线回放命中率下降，需重新联网调用裁判 | 默认 `campus` Profile 保持 `PROMPT_VERSION = "faithfulness-v2"` 与原始 `cache_key` 序列化结构逐字节一致，并用单元测试锁定哈希值 |
| 不同框架导出的 OTel 属性命名不统一（OpenInference vs GenAI SemConv） | Span 字段提取不全 | 翻译层采用多别名优先表（先查 OpenInference，再回退 GenAI SemConv），未识别属性保留在 `meta.otel_attrs` 供排查 |
| SQLite 并发读写锁冲突（Web 多线程 + CLI 同时运行） | 审计台偶发 `database is locked` | 启用 SQLite `WAL` 模式 + `busy_timeout=5000` + 同步写操作串行锁；读失败自动回退文件扫描 |
