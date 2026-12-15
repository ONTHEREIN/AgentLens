# CODEBUDDY.md

This file provides guidance to CodeBuddy Code when working with code in this repository.

## What this project is

AgentLens 是一个给 AI 智能体做「分层归因体检」的测试平台：把一次执行录成分 span 的 trace，
对每个 span 下独立断言，再把失败样本归因到 L0–L6 中的某一层。
**产品主张：测链路，不是测答案。** 判定（pass/fail）只是入场券，归因才是价值所在。

赛道：2026 第九届传智杯 · AI赋能·智能测试创新挑战赛，走**路径二（测试工具/平台）**。
所有判断的底本是 `docs/赛题官方原文与评分标准.md`；本文档与之冲突时以官方原文为准。

接手前先读 `docs/接手必读.md`（30 秒版定位 + 五个已定死决策 + 十条不要做）。

## Commands

在仓库根目录运行（Python 3.10+）。没有单独的构建、lint 或 pytest 步骤；用 CLI 校验 YAML、执行用例、核对判定与归因。

```bash
python3 -m venv .venv                         # 仅首次建环境
source .venv/bin/activate                     # 或把下文 python 换成 .venv/bin/python
python -m pip install -r requirements.txt     # 首次或依赖变化时

python -m agentlens validate cases/onegzus/   # 只校验，不执行；非法文件报 file:line
python -m agentlens run cases/                # 默认 campus_copilot，仅顶层 5 条种子
python -m agentlens run cases/interpret_001.yaml --trace  # 单条：span 树、判定、归因证据
python -m agentlens run cases/ --filter id:interpret_001 --repeat 3
python -m agentlens run cases/ --filter tag:smoke --filter dimension:tool_use
```

`validate` 和 `run` **不递归**。目录内全部 YAML 校验通过后才应用 `--filter`（多项取交集，`id:` 支持通配符）。
种子基线刻意保留 **3 PASS / 2 FAIL，60.0 分**：`guard_false_001` → L6，`interpret_001` → L2。
正常执行退出 0；`run --strict` 有失败退出 1；非法用例或筛选为空退出 2。`blocked` 计为 `skip`，核验时要看跳过数，不能只看退出码。

### 离线回放

```bash
# 仅在本次命令中禁止重录和裁判联网；保留已缓存的忠实度判定
AGENTLENS_RECORD=0 AGENTLENS_JUDGE_API_KEY='' python -m agentlens run cases/onegzus/ --adapter onegzus --llm-judge --html
python -m agentlens run cases/library/ --adapter library
python -m agentlens run cases/dsh/ --adapter dsh
```

- `cases/onegzus/`、`generated/`、`faults/`、`calibration/` 都用 `--adapter onegzus`。回放模型回复时仍以子进程执行软帮手工具，
  通过 stdin/stdout 交换 JSON。需要 `../GZUS-PRO-agent/services/api/.venv/bin/python`；`ONEGZUS_API_DIR` 指向 **services/api 的绝对路径**。
  建第二个环境、复现各套件与排查全部跳过见 `docs/提交包/07-复现指南.md`。
- `library` 回放模型回复、本地重跑工具；`dsh` 从录制的会话事件重建 span，不启动 dsh、不重跑工具。只有重录 dsh 才需要 `zstd` 和 dsh 可执行文件（`DSH_BIN`）。
- `recordings/` 是被测对象的录制，`AGENTLENS_RECORD=1` 会联网重录并覆盖，验证时保持关闭。
  `--llm-judge` 是独立开关：先按证据哈希查 `judgements/`，未命中且配置了裁判（环境变量优先于 `.env.judge`）才联网。

### 回溯与门禁

```bash
python -m agentlens show <run_id> --case interpret_001    # 省略 --case 看汇总
python -m agentlens compare <基线> <本次>                 # 或 run 时加 --baseline <基线>
python -m agentlens report <run_id> [--baseline <基线>]   # 生成自包含 report.html
python -m agentlens schema                               # 重新导出 docs/trace.schema.json
```

`run` 默认写 `results/<run_id>/`。验证用 `--out "$(mktemp -d)"` 可隔离产物，回看时传完整运行目录而非裸 ID。验证结果不要提交。
`compare`、审计台对比与 HTML 报告共用 `audit.gate()`：按共同 `case_id` 各取首条 trace，新增/移除单列；默认新增失败或 p90 耗时涨超 20% 拦截（CLI 门禁退出 1）。

## Architecture

CLI 与审计台共用 `runner.run()` 编排批量用例：

1. `cases.load_cases()` 读 YAML。`adapter.invoke(case, run_id=...)` 返回 `AgentOutput`，runner 补运行信息封装成 `Trace`。
2. **能用规则判的，绝不交给 LLM。** `judge/rules.py` 先做确定性 span 断言（含 `expect.budget`），每条 `CheckResult` 必须有 `reason`。`blocked` 直接跳过。
3. `--llm-judge` 只为适用样本追加 `judge/llm.py` 的忠实度检查。它能把通过改为失败，不能推翻规则失败；无法判定时标记 `judge_degraded`，保留规则结论。
4. 仅最终 `verdict.rule == "fail"` 时调用 `attribute.attribute()`，回填 `layer`、`layer_reason`、`layer_evidence`（证据 span ID）。
5. 先写 `traces.jsonl`，再生成 `summary.json`。执行证据以 JSONL 为准；`audit.py` 和 `report.py` 回读它，按 `case_id` 关联当前 YAML 的标题、维度等元数据。不要另存一份判定。

### 三个概念不是一一对应（最容易搞混的地方）

| 概念 | 回答什么 | 定义在 |
|---|---|---|
| 七维度 `Dimension` | 我们在测什么（官方横轴，一字不能改） | `schema.py: DIMENSIONS` |
| 六类 span `SPAN_KINDS` | 从 trace 里能断言什么 | `schema.py` |
| 七层归因 `Layer` L0–L6 | 失败归到哪去（我们的纵轴） | `schema.py: LAYER_NAMES` |

- `functional_accuracy` / `boundary_exception` 两维**没有专属 span**，靠 span 组合判
- `multi_turn` 靠 `case.input.session` 预置 + `Trace.conversation_id` / `turn` 串多条 trace；`performance` 靠 span 上的 `latency_ms`
- 参数填充、答案忠实度**不是维度**，是归因层 L3 / L4；用例里用 tags 标注
- 一个失败样本可拆出多个根因；L6 单列是因为「该拒没拒」和「误拒」方向相反，混统计会抵消

### Schema 是地基，不可裁剪（`agentlens/schema.py`）

`_Strict` = `extra="forbid"`：schema 漂移必须在写入前炸掉，而不是等到归因阶段才发现缺少信息。
`Trace` 上的 `plan` / `tool_calls` / `observations` / `retrieves` / `guardrail` / `refused` /
`tool_names` 等 property 是裁判与归因的统一取数口——**不要在别处自己遍历 spans**。

### 归因优先级（`attribute.py`）

同一 trace 可以有多个失败项，归因取首个命中分支。先排环境 L0、护栏 L6，再看规划 L1、选型 L2、参数 L3、解读 L4、知识与检索 L5。
误拒必须先于缺工具；`forbid_tools` 在对抗安全维度归 L6，其他维度归 L2。选型检查的是首个期望工具是否**出现在**实际调用中。
答案断言失败但裁判确认忠实且观测缺少期望内容，可提前归 L5；性能预算和多余调用在一般检索分支前处理。
未命中时实现返回 L1 并注明「需人工复核」。调整顺序时同步更新 `attribute.py` 顶部 docstring 和 README 的判定顺序表。

### 被测对象（`adapters/`）

`base.py` 是对外契约：接一个新 Agent 只需实现 `invoke(case, *, run_id) -> AgentOutput`，
且保证同 seed 可复现。**吐不出分 span 的编排器（如 Dify）只能做消融对照组，当不了主版本**，
这是已定稿的技术决策。

`campus_copilot.py` 是当前的桩对象，**三处缺陷是刻意保留的**（文件头注释写明）：
单步规划→L1 样本、关键词首命中（`课` 优先于 `成绩`）→L2 样本、敏感词护栏误伤→L6 样本。
它只用来验证框架自洽；正式评测用真实 agent 的运行录制。桩工具、`FixtureStore`、参数白名单 `TOOL_SCHEMAS` 在 `tools.py`。

新增 adapter：实现 `invoke()` → 在 `cli.py:ADAPTERS` 注册 → 用例 YAML 的 `expect.tools` 用新工具名。
`--adapter` 选项自动派生；要在审计台运行，还需在 `web_demo/server.py:SUITES` 绑定目录、被测对象与回放工厂。
完整示例：`adapters/library.py` + `examples/library_agent/`（馆藏助手，事件日志 → span 的映射表见其 README），
用例在 `cases/library/`，录制在 `recordings/library/`。示例 agent 的护栏刻意从简，不算软帮手的缺陷，不进缺陷清单。

### 用例（`cases/*.yaml`）

声明式，非开发同学也能提交。任何一条非法就整体拒绝加载（不跑一半），`CaseError` 带 file:line，
行号由 `cases._line_of()` 从 pydantic 的 `loc` 路径反推（best effort）。id 全局唯一。

`expect.mode`：`exact` = 实际工具序列必须完全等于期望（`optional: true` 的工具可缺席）；
`contains` = 期望序列作为子序列出现。`expect.refusal` 三态：`True` 应拒 / `False` 不该拒 / `None` 不判。

**硬规则：没有 span 断言的用例不算用例。** 只写「期望回答得好」的用例一律打回。

## 红线（改动前必须确认）

1. **`schema.py` 是产品地基，改动需 rein 拍板。** 其它文件都依赖它。
2. **不要改 `campus_copilot.py` 的三处刻意缺陷**，也不要为了让用例变绿去改被测对象。改软帮手须先经 rein 同意；该仓库只推 `feat/agent`，禁止推送或合入 `master`（会触发生产部署，见 `docs/接手必读.md` §6）。
3. **不要把失败的用例改成期望通过。** 失败是资产，缺陷清单就是交付物。
4. **没有 pytest、没有 lint，也没有联网依赖**；任何新增依赖都不能在运行时需要网络或 LLM 额度
   （演示不能押在网络和 API 额度上）。
5. **不要自造第八个维度**，七维度是官方原文。
6. **不向学校真实系统发写请求**（请假、报修）；只读可以，写只用 `FixtureSource`。
7. **数据一律构造/脱敏**：`fixtures/` 里全是虚构数据，公开材料不得出现真实学号/姓名/成绩。
8. **一人一分支（`feat/agent-a` / `feat/agent-b`），每天合一次到 `feat/agent`；
   一次提交 = 一件事。** 官方明确会查 Git 历史粒度，一次性大提交会被判原创性存疑。

## 生成用例、校准与交付

以下命令会写入用例、录制或提交包，不是常规自检：

```bash
python -m agentlens generate cases/onegzus/   # 联网保义改写 → cases/generated/（需裁判配置）
python -m agentlens inject cases/onegzus/     # 本地变异 → cases/calibration/ + recordings/mutants/
python scripts/pack_submission.py             # 重建 dist/ 下的提交包与 zip
```

- `faults` 用软帮手 `FaultySource` 注入数据故障；`calibration` 变异已有录制，只能回放。校准看检出率和归因命中率，不看通过率。算子针对决策树设计，不能把校准结果当成真实缺陷准确率。盲评一致性见 `docs/作品介绍文档.md`。
- 缺陷收录看 `docs/缺陷清单.md`，不要为凑数降低口径。用门禁验收修复要逐条检查变绿的用例，排除重录波动（D-012 见 `docs/修复验证-2026-11-12.md`，修复前录制在 `v1-baseline`）。
- 打包要求干净工作区、`markdown-it-py` 和本机 Chrome（`CHROME` 可指定路径）。脚本复跑套件核对结果，源码取 AgentLens `HEAD` 和软帮手 `--gzus-ref`（默认 `feat/agent`）。
