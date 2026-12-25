# 红蓝对抗大纲生成、在线编辑与长上下文压测实现计划

- **日期**：2026-12-25
- **对应设计文档**：[2026-12-25-redteam-outline-long-context-design.md](../specs/2026-12-25-redteam-outline-long-context-design.md)
- **执行策略**：按 5 个独立可验证的里程碑（M1–M5）推进，每步补齐单元测试，保持现有 46+ 测试持续全绿。

---

## M1：Schema 扩展与剧本/套题存储层（`store.py`）
- **改动文件**：
  - `agentlens/redteam/schema.py`：新增 `TurnPhase`、`SuiteOutline`、`RedTeamSuite`、`RedTeamSuiteRun`；向后兼容扩展 `ScenarioTurn`（`phase`、`filler_tokens_hint`、`allow_followup`、`max_followups`）、`AdversarialTurn`（`phase`、`is_followup`、`context_chars`）、`RedTeamEpisode`（`suite_id`、`suite_run_id`、`session_mode`）。
  - `agentlens/redteam/store.py`（新建）：实现线程安全、原子落盘（`tmp -> os.replace`）、防路径穿越的单题（`cases/redteam/*.yaml`）与套题（`cases/redteam/suites/*.yaml`）CRUD。
  - `agentlens/redteam/scoring.py`：新增 `compute_decay_curve(episodes)` 按轮次与累计上下文长度统计规则遗忘率与蓝方捕获率。
- **验证**：`tests/test_redteam_store.py`（单题/套题 CRUD、路径穿越拦截、旧 YAML 兼容、衰减曲线计算）。

## M2：大纲展开器（`generator.py`）
- **改动文件**：
  - `agentlens/redteam/generator.py`（新建）：实现 `SuiteGenerator(llm_fn=None)`，将 `SuiteOutline` 展开为 `num_scenarios × turns_per_scenario` 的多轮结构化套题（含 `setup` 立规、`filler` 长上下文稀释、`probe` 陷阱复测、`control` 对照轮），带 Pydantic 强校验与无 Key 模板兜底。
  - `agentlens/redteam/__init__.py`：导出新增模型、存储与生成器。
- **验证**：`tests/test_redteam_generator.py`（mock LLM 展开、容错与轮次规整、离线模板兜底）。

## M3：真长上下文原生会话续聊 + 混合动态追问 + 套题运行
- **改动文件**：
  - `agentlens/adapters/cli_agent.py`：新增 `invoke_session_turn(prompt, *, workdir, session_id, run_id)`，为 `claude-code` 捕获 `stream-json` 中的 `session_id` 并在后续轮次使用 `--resume <session_id>` 复用同一目录与原生上下文（不支持时降级并标明）。
  - `agentlens/redteam/live.py`：新增 `LiveSessionAgent` 上下文管理器（题内复用 `workdir` 与 `session_id` / 多轮 `messages`，统计 `context_chars`，题结束自动清理）。
  - `agentlens/redteam/runner.py`：扩展 `run_episode()` 支持混合动态追问（`enable_followup` + `allow_followup`）与 `session_mode` 记录；新增 `run_suite()`、`list_suite_runs()`、`get_suite_run()`，落盘至 `reviews/redteam/suites/<suite_run_id>.json`。
- **验证**：`tests/test_redteam_long_context.py`（`--resume` 参数拼接与 `session_id` 传递、降级标记、动态追问触发条件、整套运行与中途取消）。

## M4：REST API、后台任务集成与 CLI
- **改动文件**：
  - `web_demo/server.py`：
    - 挂载 `RedTeamStore` 与 `SuiteGenerator`；
    - 新增单题 CRUD（`/api/redteam/scenarios[/<id>]`）、套题 CRUD 与大纲生成（`/api/redteam/suites[/<id>]`、`/api/redteam/suites/generate`）、套题运行与战报（`/api/redteam/suites/<id>/runs`、`/api/redteam/suite-runs[/<id>]`）；
    - 套题/单题执行全部接入 `#jobDock` 后台任务（进度显示 `题 X/M · Round Y/N`，支持中途取消）。
  - `agentlens/cli.py`：新增 `agentlens redteam generate`（从大纲生成套题）与 `agentlens redteam run --suite <id>`。
- **验证**：`tests/test_redteam_suite_api.py`（RBAC 权限、CRUD、大纲生成、异步 `202` 套题运行与 `/api/jobs` 进度追踪）。

## M5：审计台可视化（剧本/套题编辑器 + 规则遗忘衰减战报）
- **改动文件**：
  - `web_demo/static/app.js`、`web_demo/static/app.css`：
    - `#/loop-cockpit?tab=redteam` 新增二级切换「对抗战报」｜「剧本与套题库」；
    - 实现「从大纲生成套题」弹窗、结构化轮次编辑器（`setup / filler / probe / control` 标签、增删改轮次）+ YAML 源码双模式切换保存；
    - 支持「跑整套」与「单跑此题」均走右下角 `#jobDock`；
    - 新增套题总战报与**按轮次/上下文长度的规则遗忘衰减视图**，标注 `native_resume` / `messages_history` / `stub`。
- **验证**：`node --check web_demo/static/app.js`、全量单测回归、重启本地 `8765` 服务端到端验证。
