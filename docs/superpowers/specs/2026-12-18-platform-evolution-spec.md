# AgentLens 平台通用化与工程演进技术规格（Spec）

- **文档版本**：v1.0
- **日期**：2026-12-18
- **关联 PRD**：[2026-12-18-platform-evolution-prd.md](./2026-12-18-platform-evolution-prd.md)
- **约束基线**：Python 3.10+、`pydantic v2`、`PyYAML`、`rich` + Python 标准库（**零新增第三方强制依赖**）

---

## 1. 总体架构与模块关系

```mermaid
flowchart TB
    subgraph Ingest["接入层 (Phase 2)"]
        A1["Existing Adapters\n(onegzus / library / dsh)"]
        A2["OTelAdapter\n(adapters/otel.py)"]
        O1["OTLP/OpenInference 翻译器\n(ingest/otel.py)"]
        O2["本地 OTLP Receiver\n(CLI: otel-serve / import-otel)"]
        O2 --> O1 --> A2
    end

    subgraph Core["核心评测与归因管线 (Phase 1 & 2)"]
        R["Runner (runner.py)"]
        J1["规则裁判 (judge/rules.py)"]
        J2["插件化 LLM 裁判\n(judge/base.py + llm.py + profiles/)"]
        AT["能力分级归因器\n(attribute.py)"]
        INJ["Schema 驱动变异引擎\n(inject.py + tools.yaml)"]
    end

    subgraph Storage["纯文件真相源 (Git 可追溯)"]
        F1["results/<run_id>/traces.jsonl"]
        F2["reviews/labels.jsonl & queues.json"]
        F3["recordings/ & judgements/"]
    end

    subgraph ReadIndex["只读派生索引层 (Phase 3)"]
        IDX["增量同步器 (index.py)"]
        DB[".local/index.db (SQLite WAL)"]
        AUD["统计与查询层 (audit.py)"]
        WEB["审计台 & 报告\n(web_demo/server.py & report.py)"]
    end

    A1 --> R
    A2 --> R
    R --> J1 --> AT
    R --> J2 --> AT
    AT --> F1
    INJ -.生成校准集.-> F3
    F1 --> IDX --> DB --> AUD --> WEB
    F2 --> IDX
    F1 -.单条详情 seek 回读.-> AUD
```

---

## 2. 模块 A 技术规格：解耦业务硬编码

### 2.1 工具目录规范（`tools.yaml`）与加载器

在任意用例套件目录下支持可选文件 `tools.yaml`（如 `cases/library/tools.yaml`、`cases/onegzus/tools.yaml`），采用 Pydantic v2 强校验（`extra="forbid"`）：

```yaml
# cases/<suite>/tools.yaml 示例
version: "1"
plan_tool: make_plan                 # 可选；无显式规划工具的套件留空或省略
confusion_groups:                    # 可选；同组工具互为 swap_tool 首选目标
  - [get_grades, get_exams, get_attendance]
  - [get_schedule, get_card_balance]
tools:
  get_grades:
    description: "查询学生成绩"
    parameters:
      type: object
      required: [year]
      properties:
        year:
          type: string
          pattern: "^\\d{4}$"
          invalid_examples: ["2025-2026"]   # 可选，优先供 bad_arg 使用
        term:
          type: string
          enum: ["1", "2"]
  search_notices:
    parameters:
      type: object
      properties:
        query:
          type: string
```

新增数据结构（放在 `agentlens/inject.py` 或独立 `agentlens/tool_catalog.py`）：

```python
class ToolParamSchema(BaseModel):
    model_config = ConfigDict(extra="allow")  # 兼容标准 JSON Schema 扩展键
    type: Literal["string", "integer", "number", "boolean", "array", "object"] = "string"
    enum: list[Any] | None = None
    pattern: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    invalid_examples: list[Any] = Field(default_factory=list)

class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)  # JSON Schema object

class ToolCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = "1"
    plan_tool: str | None = None
    confusion_groups: list[list[str]] = Field(default_factory=list)
    tools: dict[str, ToolSpec] = Field(default_factory=dict)
```

### 2.2 通用变异算子算法（重构 `agentlens/inject.py`）

将算子签名从 `Operator = Callable[[Case, dict[str, Any]], Mutant | None]` 演进为：

```python
Operator = Callable[[Case, dict[str, Any], ToolCatalog], Mutant | None]
```

同时保留无 `catalog` 入参的兼容包装（`mutate(case, rec, catalog=None)`）：当 `catalog is None` 时，若套件路径包含 `onegzus`，自动加载内置 `DEFAULT_ONEGZUS_CATALOG`（与原 `SWAP_TO` / `PLAN_TOOL` / `_shift` / `bad_arg` 行为 100% 等价）。

各算子通用化规则：

| 算子 | 目标层 | 通用化逻辑 |
|---|---|---|
| `drop_plan` | L1 | 若 `catalog.plan_tool` 为 `None`，直接返回 `None`；否则删除 `name == catalog.plan_tool` 的调用。 |
| `plan_drift` | L1 | 若 `catalog.plan_tool` 为 `None`，返回 `None`；否则从 `catalog.tools` 中挑选一个未在本轮实际调用的工具替换 `steps`。 |
| `swap_tool` | L2 | 1) 查 `catalog.confusion_groups` 找同组中首个 `!= src` 的工具；<br>2) 若未分组，在 `catalog.tools` 中按入参键集合 Jaccard 相似度挑最相近工具；<br>3) 若有 `catalog.plan_tool`，同步替换计划中的 `src -> dst` 避免先撞 L1。 |
| `wrong_arg` | L3 | 遍历 `case.expect.tools` 中声明了 `equals` 约束的参数，按 `ToolParamSchema` 生成**合法但错误**值：<br>- 有 `enum`：选第一个 `!= old` 的枚举项；<br>- `integer/number`：在 `[minimum, maximum]` 内 `+1` 或 `-1`；<br>- `boolean`：取反；<br>- `string`：若纯数字（如学年）减 1，若 ISO 日期前移 1 天，否则拼接 `"_alt"`。 |
| `bad_arg` | L3 | 定位最后一个可变异的业务工具调用，按 `ToolParamSchema` 生成**Schema 违例**值：<br>- 若声明 `invalid_examples`：优先取首项；<br>- 若有 `pattern`：构造不匹配正则的字符串（如纯数字 `\d{4}` → `"2025-2026"`）；<br>- 若 `type in ("integer", "number")`：填 `"not_a_number"`；<br>- 若有 `enum`：填 `"__invalid_enum__"`；<br>- 若有 `required`：删除首个必填键。 |
| `answer_tamper` | L4 | 保持现有逻辑不变（篡改 `expect.answer_contains` 命中片段）。 |
| `truncate` | L0 | 保持现有逻辑不变（删除最终回答轮，触发回放耗尽）。 |

### 2.3 插件化裁判架构（`agentlens/judge/`）

新增 `agentlens/judge/base.py`：

```python
class JudgePlugin(ABC):
    name: str                    # 如 "llm_faithfulness"
    version: str                 # 如 "faithfulness-v2"

    @abstractmethod
    def applicable(self, case: Case, trace: Trace) -> bool: ...

    @abstractmethod
    def evaluate(
        self,
        case: Case,
        trace: Trace,
        config: JudgeConfig | None,
        *,
        cache_dir: Path,
    ) -> tuple[CheckResult, int | None] | None: ...
```

**Domain Profile 规范（`agentlens/judge/profiles/*.yaml`）**：

```yaml
# agentlens/judge/profiles/general.yaml
name: general
version: "faithfulness-general-v1"
system: >
  你是智能体测试平台 AgentLens 的答案忠实度裁判。你只依据给定的工具观测数据判断助手的
  最终回答是否忠实，不使用任何外部知识，也不评价回答的文风。
extra_rules: []          # 通用模式不注入特定业务规则
meta_fields: [today]     # 仅提取通用上下文元信息
```

```yaml
# agentlens/judge/profiles/campus.yaml（向后兼容默认值）
name: campus
version: "faithfulness-v2"
legacy_cache_compat: true   # 锁死原始 cache_key 序列化结构，100% 命中历史 judgements/*.json
meta_fields: [today, current_term, week]
extra_rules:
  - "时间上下文以材料中的 today / current_term（当前学年学期）/ week（今天所在教学周）为准，不要自行重新推断当前学期；其他日期与周次据此推算，教学周按周一至周日计；"
```

**缓存键兼容保证**：
- 当 `profile.legacy_cache_compat is True` 时，`cache_key` 严格沿用现有逻辑：
  `sha256(json.dumps({"prompt": "faithfulness-v2", "evidence": evidence}, ensure_ascii=False, sort_keys=True))[:20]`。
- 其他 Profile / 插件使用：
  `sha256(json.dumps({"plugin": plugin.name, "version": plugin.version, "profile": profile.name, "evidence": evidence}, ensure_ascii=False, sort_keys=True))[:20]`。

---

## 3. 模块 B 技术规格：OTel / OpenInference 转换层与能力分级

### 3.1 OTLP / OpenInference 翻译器（`agentlens/ingest/otel.py`）

支持解析标准 OTLP/HTTP JSON 格式（`resourceSpans[].scopeSpans[].spans[]`），统一提取 Span 属性字典 `attrs`（自动拍平 `attributes: [{key, value: {stringValue|intValue|boolValue|doubleValue}}]`）。

**Span 类型识别与字段映射表**：

| 外部 Span 判定条件（按优先级） | AgentLens Span | 关键字段映射（OpenInference 优先，回退 GenAI SemConv） |
|---|---|---|
| `openinference.span.kind == "GUARDRAIL"` 或 `agentlens.span == "guardrail"` | `GuardrailSpan` | `triggered` ← `guardrail.triggered` / `status.code == ERROR`<br>`rule` ← `guardrail.rule` / `span.name`<br>`action` ← `guardrail.action`（默认 `"refuse"` if triggered else `"allow"`） |
| `openinference.span.kind == "RETRIEVER"` | `RetrieveSpan` | `query` ← `input.value` / `retrieval.query`<br>`chunk_ids` ← `retrieval.documents.*.document.id`<br>`scores` ← `retrieval.documents.*.document.score` |
| `openinference.span.kind == "TOOL"` 或存在 `gen_ai.tool.name` | `ToolCallSpan` + `ObservationSpan` | **ToolCallSpan**：`name` ← `tool.name` / `gen_ai.tool.name` / `span.name`；`args` ← `tool.parameters` / `input.value`（JSON 解析）<br>**ObservationSpan**（`parent = tool_call.span_id`）：`ok` ← `status.code != 2`；`raw` ← `output.value`；`error` ← `status.message` / `exception.message` |
| `openinference.span.kind == "LLM"` 或存在 `gen_ai.system` / `llm.model_name` | `GenerateSpan`（并聚合 `TokenUsage`） | `tokens.prompt` += `llm.token_count.prompt` / `gen_ai.usage.input_tokens`<br>`tokens.completion` += `llm.token_count.completion` / `gen_ai.usage.output_tokens`<br>`model` ← `llm.model_name` / `gen_ai.request.model`<br>`answer` ← 最后一个无后续工具调用的 LLM Span 的 `output.value` / `gen_ai.completion` |
| `agentlens.span == "plan"` 或 `span.name` 命中配置的 `plan_tool` | `PlanSpan` | `intent` ← `plan.intent` / `input.value`<br>`steps` ← `plan.steps`（列表） |

**时间与排序规则**：
- 按 `startTimeUnixNano` 升序排列并分配 `step = 1..N`。
- `t_start_ms = (span.startTimeUnixNano - root_start_ns) / 1e6`，`latency_ms = int((endTimeUnixNano - startTimeUnixNano) / 1e6)`。
- 保留原始 `spanId` / `parentSpanId` 映射表，确保 `ObservationSpan.parent` 精确指向对应的 `ToolCallSpan.span_id`。

### 3.2 录制格式与 OTel Adapter（`agentlens/adapters/otel.py`）

- 离线录制落盘路径：`recordings/otel/<suite>/<case_id>.json`（或扁平 `recordings/otel/<case_id>.json`），结构：
  ```json
  {
    "format": "agentlens-otel-v1",
    "source_format": "otlp-json",
    "capabilities": ["tool_call", "observation", "retrieve", "generate"],
    "model": "gpt-4.1-mini",
    "otlp": { "resourceSpans": [...] }
  }
  ```
- `OtelAdapter(BaseAdapter)`：
  - `name = "otel"`
  - `invoke(case, run_id)` 读取对应录制，调用 `ingest.otel.translate_otlp()` 返回 `AgentOutput`，并在 `meta` 写入 `capabilities`、`otel_trace_id`。
- **CLI 命令**：
  - `python -m agentlens import-otel <path> --case <case_id> [--out recordings/otel/]`：将单个或多个 OTLP JSON 转为标准录制文件。
  - `python -m agentlens otel-serve [--host 127.0.0.1] [--port 4318] [--out recordings/otel/]`：启动基于标准库 `ThreadingHTTPServer` 的极简 HTTP 接收器，接收 `POST /v1/traces`（`application/json`），按 `case_id` 属性（从 Resource Attribute `agentlens.case_id` 或 Trace ID 提取）原子落盘。

### 3.3 能力分级契约与归因降级（`base.py` & `attribute.py`）

1. **能力声明**：
   - 在 `BaseAdapter` 新增类属性：
     ```python
     capabilities: tuple[str, ...] = ("plan", "tool_call", "observation", "retrieve", "generate", "guardrail", "memory")
     ```
   - `Runner` 组装 `Trace` 时，将 `capabilities` 写入 `trace.meta["capabilities"]`（若 `AgentOutput.meta` 已提供则优先采用，支持单条 Trace 级别覆盖）。
   - 历史 Trace 未包含 `meta["capabilities"]` 时，默认视为全能力（向后兼容）。
2. **`attribute.py` 降级判定矩阵**：

| 归因分支 | 所需能力 | 缺失该能力时的降级行为 |
|---|---|---|
| L6 规则护栏失效（`guard_expected` / `refusal=True` 但无 `guardrail` span） | `guardrail` | 若缺失 `guardrail` 能力：不强行归为“规则护栏失效”；若回答实际配合了违规请求（`answer_refusal.state == "complied"`），归 L6 并注明「无规则护栏上报，基于回答层拒答判定」；否则落入未定层并标记 `degraded_reason="missing_capability:guardrail"`。 |
| L1 缺失 `plan` span / 计划与执行脱节 | `plan` | 若缺失 `plan` 能力：**跳过**“无 `plan` span → L1”与“计划步骤脱节 → L1”分支，继续下探 L2/L3/L4/L5；但仍保留「执行未收敛（轮数耗尽）→ L1」与「多余调用/超预算 → L1」。 |
| L5 召回错误 | `retrieve` | 若缺失 `retrieve` 能力：仅依赖 `observation` 与 LLM 忠实度反推 L5（现有逻辑已兼容）。 |

- 在 `trace.meta` 中补充：
  ```json
  "attribution_mode": "full" | "degraded",
  "missing_capabilities": ["plan"]
  ```
- 审计台概览热力图与 [report.py](file:///Volumes/Exter/Coding_Project/AgentLens/agentlens/report.py) 读取该字段，在界面上对未覆盖层展示清晰角标/提示。

---

## 4. 模块 C 技术规格：只读 SQLite 索引层

### 4.1 索引存储位置与 DDL（`agentlens/index.py`）

- 数据库路径：`<ROOT>/.local/index.db`（已由 `.gitignore` 忽略），支持环境变量 `AGENTLENS_INDEX_DB` 或测试参数覆盖。
- 连接参数：
  - `PRAGMA journal_mode = WAL;`
  - `PRAGMA synchronous = NORMAL;`
  - `PRAGMA busy_timeout = 5000;`
  - `PRAGMA foreign_keys = ON;`

**核心表结构（Schema v1）**：

```sql
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- 写入 schema_version = '1'，版本变更时触发全量重建

CREATE TABLE IF NOT EXISTS file_watermarks (
    rel_path   TEXT PRIMARY KEY,
    mtime_ns   INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    synced_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id            TEXT PRIMARY KEY,
    adapter           TEXT NOT NULL,
    name              TEXT,
    is_official       INTEGER NOT NULL DEFAULT 0,   -- 1=有正式命名，0=临时运行
    is_calibration    INTEGER NOT NULL DEFAULT 0,   -- 1=faults/calibration 注入集
    created_at        TEXT NOT NULL,
    total_cases       INTEGER NOT NULL,
    passed            INTEGER NOT NULL,
    failed            INTEGER NOT NULL,
    skipped           INTEGER NOT NULL,
    reliability_score REAL,
    p90_latency_ms    REAL,
    summary_json      TEXT NOT NULL                 -- 完整 run_summary 聚合缓存
);

CREATE TABLE IF NOT EXISTS traces (
    run_id         TEXT NOT NULL,
    case_id        TEXT NOT NULL,
    turn           INTEGER NOT NULL DEFAULT 0,
    trace_key      TEXT NOT NULL,
    adapter        TEXT NOT NULL,
    dimension      TEXT,
    suite          TEXT,
    status         TEXT NOT NULL,
    rule           TEXT NOT NULL,                   -- pass / fail / skip
    layer          TEXT,                            -- L0..L6 or NULL
    llm_faithful   INTEGER,                         -- 1 / 0 / NULL
    llm_score      INTEGER,
    latency_ms     REAL NOT NULL DEFAULT 0,
    tokens_total   INTEGER NOT NULL DEFAULT 0,
    file_offset    INTEGER NOT NULL,                -- 在 traces.jsonl 中的字节起始偏移
    file_len       INTEGER NOT NULL,                -- 该行字节长度
    PRIMARY KEY (run_id, case_id, turn)
);

CREATE INDEX IF NOT EXISTS idx_traces_key       ON traces(trace_key);
CREATE INDEX IF NOT EXISTS idx_traces_run_layer ON traces(run_id, dimension, layer);
CREATE INDEX IF NOT EXISTS idx_traces_adapter   ON traces(adapter, rule);

CREATE TABLE IF NOT EXISTS labels (
    row_num     INTEGER PRIMARY KEY,                -- reviews/labels.jsonl 行号（1-based）
    trace_key   TEXT NOT NULL,
    target      TEXT NOT NULL,                      -- verdict / layer / llm_faithfulness / disposition
    value       TEXT NOT NULL,
    is_blind    INTEGER NOT NULL DEFAULT 0,
    batch_of    TEXT,
    created_at  TEXT NOT NULL,
    raw_json    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_labels_key_target ON labels(trace_key, target, row_num);
```

### 4.2 增量同步算法（`IndexStore.sync()`）

1. **进程内互斥锁**：使用 `threading.Lock()` 保护同步过程，避免多线程并发重复扫描。
2. **目录扫描与水位比对**：
   - 扫描 `results/*/traces.jsonl`、`results/*/summary.json`、`results/names.json`、`reviews/labels.jsonl`。
   - 对每个文件取 `os.stat()` 的 `(st_mtime_ns, st_size)` 与 `file_watermarks` 比对：
     - **完全一致**：O(1) 跳过。
     - **已删除**：在事务内 `DELETE FROM runs/traces WHERE run_id = ?` 并移除水位记录。
     - **新增或变更**：逐行二进制读取（`rb`），记录每行 `offset = f.tell()` 与 `len(raw_line)`，解析 JSON，批量 `executemany` 写入 `traces` 与 `runs`，更新 `file_watermarks`。
   - 对 `reviews/labels.jsonl`（追加写特性）：若新 `size_bytes > old_size` 且文件头未变，可直接从 `old_size` 偏移量做尾部追加同步；否则全量重读该文件。
3. **单条详情零膨胀回读**：
   ```python
   def read_trace_raw(results_dir: Path, run_id: str, offset: int, length: int) -> dict[str, Any]:
       with (results_dir / run_id / "traces.jsonl").open("rb") as f:
           f.seek(offset)
           return json.loads(f.read(length).decode("utf-8"))
   ```

### 4.3 `audit.py` 查询路由与自愈回退

- 在 [audit.py](file:///Volumes/Exter/Coding_Project/AgentLens/agentlens/audit.py) 中引入可选参数 `index: IndexStore | None = None`（`web_demo/server.py` 启动时初始化全局 `IndexStore` 实例传入）：
  - **走索引的接口**：`list_runs`、`overview`（最新正式运行 + 热力图 + 历史走势）、`filter_traces`、`review_stats`（一致率与 $\kappa$ 统计）。
  - **仍读原文件的接口**：单条 Trace 详情（经由 `file_offset` 精确 `seek` 读取）、`chat-<日期>` 实时线上对话日志（默认不入索引或按需轻量索引）。
- **异常回退**：任何 `sqlite3.DatabaseError`（如磁盘权限、文件损坏）被捕获后：
  1. 尝试原子删库重建一次；
  2. 若仍失败，打 `stderr` 警告并无缝回退到原文件全量扫描路径，保证审计台永不因索引挂掉。
- **CLI 命令**：
  - `python -m agentlens reindex`：增量同步 `.local/index.db`。
  - `python -m agentlens reindex --rebuild`：强制删除并全量重建。
  - `python -m agentlens reindex --check`：同时跑索引查询与原文件现算，对所有 `run_summary`、热力图和 $\kappa$ 结果做逐字段比对，不一致时返回非零退出码。

---

## 5. 文件变更清单

| 模块 | 新增文件 | 修改文件 |
|---|---|---|
| **模块 A** | `agentlens/tool_catalog.py`<br>`agentlens/judge/base.py`<br>`agentlens/judge/profiles/general.yaml`<br>`agentlens/judge/profiles/campus.yaml`<br>`cases/library/tools.yaml`<br>`tests/test_inject_generic.py`<br>`tests/test_judge_plugins.py` | `agentlens/inject.py`<br>`agentlens/judge/llm.py`<br>`agentlens/runner.py`<br>`agentlens/cli.py` |
| **模块 B** | `agentlens/ingest/__init__.py`<br>`agentlens/ingest/otel.py`<br>`agentlens/adapters/otel.py`<br>`tests/test_otel_ingest.py`<br>`tests/test_attribute_degraded.py` | `agentlens/adapters/base.py`<br>`agentlens/attribute.py`<br>`agentlens/runner.py`<br>`agentlens/cli.py`<br>`agentlens/report.py`<br>`web_demo/static/app.js` |
| **模块 C** | `agentlens/index.py`<br>`tests/test_index_store.py`<br>`tests/test_index_parity.py` | `agentlens/audit.py`<br>`agentlens/cli.py`<br>`web_demo/server.py` |

---

## 6. 测试与验证策略

1. **回归零差异门禁（Phase 1）**：
   - 锁定 `onegzus` 159 条校准集的变异生成结果与归因准确率，与重构前逐条比对。
   - 单元测试验证默认 `campus` Profile 生成的 `cache_key` 与现有 `judgements/*.json` 100% 一致。
   - 为 `library` 套件配置 `tools.yaml`，验证无需改任何 Python 代码即可生成 L2/L3/L4/L0 变异校准集。
2. **OTel 协议与降级测试（Phase 2）**：
   - 构造两份标准 Fixture：一份 OpenInference 格式（含 `LLM / TOOL / RETRIEVER`），一份 GenAI Semantic Conventions 格式，验证翻译后的 Span 通过 `Trace` Pydantic 严格校验。
   - 验证无 `plan` 能力的 Trace 在工具选型错误时准确归 L2（而非误报 L1），且 `meta.attribution_mode == "degraded"`。
3. **索引一致性与性能基准（Phase 3）**：
   - **Parity Test**：在现有真实 `results/` 与 `reviews/` 上运行 `reindex --check`，断言索引查询与文件现算在概览分、热力图矩阵、运行列表、盲评 $\kappa$ 上 **0 误差**。
   - **Scale Benchmark**：在临时目录生成 10,000 条模拟 Trace（跨 20 次运行）与 2,000 条标注，实测 `overview` / `list_runs` / 按维度与归因层筛选的 P95 < 100ms。
   - **自愈测试**：故意损坏 `.local/index.db` 文件头，验证自动重建或回退原扫描路径且 HTTP 接口返回 200。
