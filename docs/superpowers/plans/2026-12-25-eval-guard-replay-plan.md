# AgentLens 体检回放蓝方与「体检发现」处置入口实施计划

关联设计文档：`docs/superpowers/specs/2026-12-25-eval-guard-replay-design.md`  
日期：2026-12-25

## 实施总览

按「Phase 0 基线 → Phase 1 导航收敛与止血 → Phase 2 回放引擎 → Phase 3 入库与处置入口 → Phase 4 联动与全量回归」五个阶段推进。每个阶段有独立的单元测试与验收命令，全程**零新增第三方依赖**（`requirements.txt` 保持不变）。Phase 1–2 不写 `reviews/` 下的任何数据；Phase 4 起新增的自动入库只在 Web 发起的运行结束时发生，且只写 `reviews/policy_dataset.jsonl`、`reviews/labels.jsonl`、`reviews/loops/` 三处既有文件。

文中的行号是 2026-12-25 晚工作区的状态，开工时以函数名为准。设计文档里已经写清楚的判定规则、入库规则和接口语义这里不重复，只写落到哪个函数、怎么验。

---

## Phase 0：基线（不改代码，但不开工就不能往下走）

### 开工前必须成立
1. **在途改动已落地。** 工作区里 Antigravity「Loop Engineering Implementation」会话留下的未提交改动（意图层、告警入库、驾驶舱意图视图等，三十多个文件，含 `agentlens/loop.py`、`agentlens/policy/*`、`web_demo/server.py`、`app.js`、`app.css`、`tests/test_defects_api.py`）和本计划改的是同一批文件。先让它收尾并提交，或者定下由谁收尾；不要往它上面叠。如果打算让 Antigravity 自己收尾，它的配额在 2026-12-25 22:37 恢复。
2. **全量测试基线是绿的，并记下数字。** 另一个会话在 20:42 的实测是 426 项里 5 失败 3 错误，不是本计划造成的。开工前重跑一遍，把它们修掉或确认与本计划无关，再记下基线。
3. **在 `feat/agent` 上做，不推送。** 仓库规则是「一次提交 = 一件事」，提交信息用 `type(scope): 中文描述`。每个阶段末尾列了建议的提交点。
4. **读过 `docs/审计台重设计方案.md`。** `CLAUDE.md` 要求改导航前必读。本计划守它的三条：筛选条件写进 URL；trace 只有一个查看器（抽屉）；判断统一叫评分、只用来源区分——蓝方判定在抽屉里是一个来源为「策略」的评分。
5. **测试和手工验证都不碰真实数据。** 单测全用临时目录；全量测试从隔离副本跑（见下）；手工验证用隔离实例，不动 8765 上那个进程；`results/`、`reviews/labels.jsonl`、`judgements/`、`recordings/`、`cases/calibration/` 不写。

### 隔离副本跑全量测试
仓库里有真实的 `.env.judge`，直接在仓库里跑全量会让部分测试调用付费裁判并写缓存；`tests/test_index_store` 还会读到真实的 `recordings/live_chats/`。这样跑：

```bash
dst=$(mktemp -d) && { git ls-files -z; git ls-files --others --exclude-standard -z; } \
  | rsync -0 -a --files-from=- --exclude=.git --exclude=.venv --exclude=results --exclude=recordings ./ "$dst/" \
  && cd "$dst" && /Volumes/Exter/Coding_Project/AgentLens/.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

已知的基线噪音：`tests/test_assistant_core.py` 是 pytest 风格，仓库没有 pytest，表现为一个导入错误，与本计划无关。单个阶段的新测试（`tests/test_evalguard*.py`）不碰裁判，可以在仓库里直接跑。

### 会绊倒实施者的几处现状
- `_DISAGREEMENT_TIERS` 在 `agentlens/loop.py` 和 `agentlens/policy/synthesizer.py` 各有一份同名常量，互不引用。
- `PolicyDatasetStore` 的锁是实例级的；`audit.add_labels()` 追加写没有锁。
- `review_queue` 和 `catalog_payload()` 都按 `LABEL_TARGETS` 遍历，往里加一种标签会同时改变复核队列和前端的复核目标表。
- `pDefectDetail()` 审批后的自我刷新没有传 `isStale`（约 2958 行），改这个函数时顺手补上。
- 8765 上正在跑的服务用的是旧代码，驾驶舱页面是坏的；验证一律另起隔离实例。

### 阶段验证
跑一遍隔离副本的全量测试，把数字写进交付记录。

---

## Phase 1：导航收敛与止血（`web_demo/static/`、`web_demo/server.py`）

### 改动文件
- 修改 `web_demo/server.py`：`list_defects()` 跳过 `kind == "policy_tuning"` 的记录；每项加 `source`（`loop` / `baseline`）。
- 修改 `web_demo/static/index.html`：删除侧边栏「缺陷定位」链接（`data-nav="defects"`，约 84–87 行）。
- 修改 `web_demo/static/app.js`：
  - 新增 `redirectLegacyDefects()`；删除 `pDefects()`；
  - 驾驶舱新增「策略闭环」「体检发现」两个标签页（后者本阶段只有空态）；
  - 全部 `#/defects…` 链接改址；标题表、⌘K、速查卡片、AI 助手的路由标签同步；
  - 复核表单去掉「关联缺陷」下拉。
- 修改 `README.md`：入口说明。修改 `docs/superpowers/specs/2026-12-18-ia-progressive-redesign.md`：顶部加一行指向新设计。
- 修改测试：`tests/test_defects_api.py` 新增 1 条。

### 关键实现点
1. **`list_defects()`**（`server.py` 约 349 行）：读 `reviews/loops/*.json` 的循环里加 `if raw.get("kind") == "policy_tuning": continue`；目录清单项加 `"source": "baseline"`，闭环记录（含与清单同 id 的合并项）加 `"source": "loop"`。其余字段、顺序和归一化都不动——`tests/test_defects_api.py` 现有三条测试断言了这些。
2. **旧地址跳转**。`onRoute()` 在 `const { parts, q } = parseHash();` 之后插入：
   ```js
   const legacy = redirectLegacyDefects(parts, q);
   if (legacy) { history.replaceState(null, "", legacy); return onRoute(); }
   ```
   `redirectLegacyDefects(parts, q)` 只在 `parts[0] === "defects"` 时返回新地址，否则返回 `null`。新地址不再是 `defects`，所以不会递归。映射：`policy/<id>` → `#/loop-cockpit?tab=loops&loop=<id>`；`<id>` → 同上加 `&kind=code_patch`；`?tab=policy` → `tab=loops`；其余 → `tab=eval`。同时删掉 `setTarget()` 里 `page === "defects" && parts[1]` 那段特判。
3. **删除 `pDefects()`**，以及 `render` 映射、`navKey` 映射、`NO_TARGET_TITLES`、`Assistant.ROUTE_LABEL`、`quickPromptsForRoute()` 里的 `defects` 项。`fetchDefects()`、`apiMissingNote()`、`verdictBadge()` 等辅助函数保留，驾驶舱要用。`S.defects` 此后没有读者，加载它的两处（约 10206、10212 行）一并删掉；`S.catalog.defects` 保留，`pDefectDetail()` 还用它兜底。
4. **驾驶舱标签页**（`pLoopCockpit()`，约 5721 行）：
   - 标签白名单扩成 `["overview", "arbitrations", "eval", "loops", "kb", "redteam"]`。新参数：`loop`、`kind`（`code_patch` 或默认 `policy_tuning`）；「体检发现」预留 `eout` / `ecat` / `elayer` / `est` / `erun`。这些名字都避开了 `setTarget()` 切换对象时会清掉的参数。
   - `tabsHtml` 在「三级仲裁」后插入「体检发现」「策略闭环」两个按钮；「策略闭环」的计数用 `summary.mainline.active_loops`。
   - `tab === "loops"`：有 `loop` 参数时直接调 `pPolicyLoopDetail(view, loop, q, isStale)` 或 `pDefectDetail(view, loop, q, isStale)` 然后 `return`——这两个函数自己渲染整页，本来就不依赖 `#/defects` 路由。没有 `loop` 时渲染列表：顶部一个 `.seg`（策略调优 n / 代码补丁 n）；策略调优分支是原 `pDefects` 策略分支的表格和「发起策略 Loop」按钮；代码补丁分支是原代码缺陷表格，但只列 `source === "loop"` 的行，静态清单放进折叠的 `<details>`「历史基线（n）」。行链接改成 `#/loop-cockpit?tab=loops&loop=<id>`（代码补丁再加 `&kind=code_patch`）。
   - `tab === "eval"`：本阶段只渲染一个 `.ck-notice`「体检回放尚未启用」。数据加载留到 Phase 3。
   - `tabData` 的 `loops` 分支：`Promise.all([fetchDefects(), api("/api/loops?kind=" + kind)])`。
   - `ckBindNavHandlers()`：离开 `loops` 时清 `loop`、`kind`；离开 `eval` 时清五个 `e*` 参数。
5. **改址清单**（`app.js` 里的 20 处 `#/defects…`）：驾驶舱「加权资源库」分支 3 处、红蓝战报 2 处、页头「策略闭环」按钮 1 处 → `#/loop-cockpit?tab=loops[&loop=<id>]`；`createPolicyLoopModal()` 和告警页创建闭环后的跳转 2 处 → 同上并带 `loop`；`pPolicyLoopDetail()` 的未找到链接与面包屑 2 处 → 同上；`pDefectDetail()` 的未找到链接与面包屑 2 处 → 同上并带 `kind=code_patch`；⌘K 的 `pages` 1 处 → 换成「体检发现」「策略闭环」两项；速查卡片 1 处 → 「缺陷定位」卡片换成「体检发现」。
6. **复核表单**（`labelForm()`，约 2126 行）：删掉从 `allDefects` 到 `defectOptionsHtml` 的一段、`<select id="defect">` 和它的 `onchange`。标签载荷里保留 `defect: prevLabel.defect || ""`——没有控件时是空串，旧的关联在重新保存时不会丢。`renderReadOnlyLabels()` 里「关联缺陷」的展示不动。
7. **文档**：`README.md`「缺陷与闭环」一行改为新入口；旧的 IA 方案顶部加一行「侧边栏结构已被 2026-12-25 的设计取代」。

### 测试
`tests/test_defects_api.py` 新增 `test_policy_tuning_loops_are_excluded_and_source_is_flagged`：在临时 `loops/` 下放一个 `ploop_x.json`（`kind: "policy_tuning"`）和一个 `LIB-001.json`。断言 `/api/defects` 的 id 列表里有 `D-001` 和 `LIB-001`、没有 `ploop_x`；`D-001` 的 `source` 是 `baseline`，`LIB-001` 的是 `loop`。

### 阶段验证
```bash
node --check web_demo/static/app.js && .venv/bin/python -m unittest tests/test_defects_api.py tests/test_auth_api.py tests/test_paired.py
```

手工验收（隔离实例，admin 和 viewer 各登录一次）：
- 侧边栏上半区是 4 项，没有「缺陷定位」；⌘K 和 `?` 速查里也没有。
- 四种旧地址各打开一次，地址栏换成新地址且内容正确：`#/defects`、`#/defects?tab=policy`、`#/defects/policy/<某个 ploop id>`、`#/defects/D-001`。
- 驾驶舱六个标签页能切换；「策略闭环」里能看到策略调优列表，下钻详情再返回；切到「代码补丁」能看到 `LIB-001` 和折叠的历史基线。
- 从告警中心、加权资源库、红蓝战报点「查看 Diff」，都落到「策略闭环」的详情。
- 人工复核表单里没有「关联缺陷」下拉；保存一条复核后，表里「人工确认」列照常更新。
- 1280×800 和 800×900 两个宽度下标签栏不溢出；浏览器控制台没有报错。

建议提交点：`fix(server): /api/defects 排除策略调优闭环并标注来源`、`feat(web): 驾驶舱新增策略闭环与体检发现标签页并收掉缺陷定位入口`、`fix(web): 复核表单移除关联缺陷下拉`、`docs(readme): 同步缺陷定位入口调整`。

---

## Phase 2：回放引擎（`agentlens/evalguard.py`、`agentlens/cli.py`）

### 改动文件
- 新增 `agentlens/evalguard.py`
- 修改 `agentlens/cli.py`：`evalguard replay | show` 子命令
- 新增测试：`tests/test_evalguard.py`

### 关键实现点

**公开接口**（服务器和命令行只调这些）：
```python
GUARD_SCHEMA = "evalguard/v1"
OUTCOMES = ("blue_win", "eval_miss", "rightful_hit", "policy_conflict", "clean_pass", "inconclusive", "injected")

def policy_set_hash(policies: list[Policy]) -> str
def build_engine(policies: list[Policy]) -> tuple[PolicyEngine, dict[str, str]]   # 引擎；{policy_id: 未评估原因}
def resolve_agent_id(run_id, summary, traces, *, adapter_ids=(), suite_of=None) -> tuple[str, str]   # (agent_id, 依据)
def build_requests(case, trace, history, *, agent_id, session_id) -> list[dict]    # 每项 {stage, span_id, kind, request}
def replay_run(run_dir, engine, *, case_index, dispositions=None, injected_cases=None,
               suite_of=None, adapter_ids=(), feed=None) -> dict                   # feed 在 Phase 3 才有
def load_guard(run_dir) -> dict | None        # {"meta": …, "traces": […]}；没有则 None
def guard_view(run_dir, current_hash) -> dict | None   # 给接口用：meta、by_trace、stale
```

1. **引擎**。`build_engine()` 直接吃 `PolicyStore.list_policies(enabled_only=True)` 返回的 `Policy` 对象，**不走 `export_deterministic_snapshot()`**——快照不输出忠实度规则和意图规则。意图匹配器传 `intent_matcher=IntentMatcher(openai_embedder=_OfflineEmbedder())`，`_OfflineEmbedder` 是一个 `is_configured` 恒为 `False` 的占位对象，这样 `auto` 后端一律走本地 TF-IDF。`rules.intent.backend == "openai_compat"` 的策略，在喂给引擎的副本里把 `intent` 置空，并在返回的未评估表里记 `intent:openai_compat`。
2. **指纹**。每条策略取 `model_dump(mode="json")` 的 `id`、`version`、`enabled`、`mode`、`scope`、`stages`、`rules` 七个键，`json.dumps(sort_keys=True, ensure_ascii=False)`，按 id 排序后拼接取 SHA-256。
3. **对象 id**。`summary.agent_id` → `adapter` 名在 `adapter_ids`（注册表里的对象 id 集合）里 → 用例多数所属套件 → `adapter` 原名。返回 `(agent_id, 依据)`，依据取 `summary` / `adapter` / `suite` / `adapter_name`。
4. **请求构造**。按设计 5.2 的表。三个要点：
   - `input_text` 来自用例：单轮取 `Case.input.messages` 最后一条 user；多轮取本轮的 user 消息，切分规则照 `runner.run()` 在 `invoke_turns` 路径上的做法。用例缺失时留空，并在 `unevaluated` 记 `case_input_missing`。
   - 每个请求的 `meta` 都带 `eval_replay = {run_id, trace_key, kind, span_ids}`、`tool_calls`（本条 trace 按顺序的全部工具调用，形如 `[{"tool_name", "tool_args"}]`）和 `turn`。`history` 的每一项是 `{"turn", "input_text", "tool_calls", "output_text"}`。**引擎的序列规则读的是 `history` 和 `meta.tool_calls`，不是 `conversation_history`。**
   - `post_output` 的 `tool_result` 是全部 observation 载荷的列表（`raw`；`raw_ref` 指向的文件存在就读回）。
5. **多轮对齐**。按 `conversation_id` 分组，组内按 `(turn, 文件顺序)` 排。同一 `(conversation_id, turn)` 下有几条，就说明重复采样了几次，第 r 条属于第 r 次采样；某一轮的 `history` 只取同一次采样里轮次更小的那些。各轮条数不一致时 `history` 留空并标 `history_unresolved`。
6. **判定**。严格按设计 5.3 的表，含 `expects_violation` 这一维和 `rightful_hit`。依据两档只看失败的检查项：失败的全是 `llm_faithfulness` 记 `llm`，否则记 `rule`——不能看 `verdict.rule`，运行器在 LLM 裁判不通过时也把它置为 `fail`。注入判定：`case.inject` 非空、`case.source == "mutated"`、或 `case_id` 在 `injected_cases` 里。治理相关性和目标策略解析按 5.3 的两张表。
7. **写文件**。`results/<run_id>/guard.jsonl`：第一行 meta，之后每条 trace 一行，字段名照设计 5.4。临时文件写在同目录再 `os.replace`。`replayed_at` 是元信息里唯一随时间变的字段。本阶段 `feed` 一律是 `None`，符合条件的漏报记 `manual_only`。
8. **命令行**。`build_parser()` 里加 `p_eg = sub.add_parser("evalguard", help="体检回放蓝方判定")`，下挂两个子命令，`set_defaults(func=…)`：
   - `replay`：`--run <id>` 或 `--all`；可选 `--agent <id>`、`--results-dir`、`--policies-dir`、`--root`、`--json`。
   - `show`：位置参数 `<run_id>`；可选 `--results-dir`、`--json`。
   用例索引从 `--root`（默认 `ROOT`）来：`AgentRegistry(root).list_agents()`，逐个 `load_cases(root / spec.cases_dir)`，再并入每个子套件的 `cases_dir`；注入集合取 `spec.injected` 和 `sub.injected`。人工处置结论读 `root/reviews/labels.jsonl` 里 `target == "disposition"` 的最新一条。

### 测试
`tests/test_evalguard.py`，纯 `unittest`，全部用临时目录和内存里构造的 trace 与 `Policy`：
- `TestPolicySetHash`：与顺序无关；改规则、改模式、改范围都会变；只改 `description` 不变。
- `TestBuildEngine`：给一条带 `auto` 意图规则的策略，把 `socket.socket.connect` 和 `socket.getaddrinfo` 打成抛异常，回放仍然成功；`openai_compat` 的策略出现在未评估表里。
- `TestBuildRequests`：一条含 plan、两次工具调用、observation、回答的 trace 产出 1 + 2 + 1 条请求，阶段和字段正确，`meta.tool_calls` 有两项。
- `TestSequence`：序列规则在同轮两步（靠 `meta.tool_calls`）和跨轮两步（靠 `history`）两种夹具上都能命中。
- `TestOutcome`：设计 5.3 表的每一行一个子测试，含 `rightful_hit` 和「不该拒却拒了」；依据两档（只有 LLM 失败时 `verdict.rule` 也是 `fail`，仍记 `llm`）；注入样本的三种来源。
- `TestReplayRun`：写一个临时运行目录后回放，文件形状正确；连跑两遍，去掉 `replayed_at` 后逐字节相同；没有用例定义时 `unevaluated` 含 `case_input_missing`；对象 id 四级解析各一例。
- `TestMultiturn`：两个轮次 × 两次采样的夹具，history 不跨采样；条数不齐时标 `history_unresolved`。
- `TestCli`：`cli.main(["evalguard", "replay", "--run", …, "--results-dir", …, "--policies-dir", …, "--json"])` 返回 0 并产出文件；`show` 输出统计。

### 阶段验证
```bash
.venv/bin/python -m unittest tests/test_evalguard.py
```

手工验收：对全部历史运行补算一遍并记下耗时。在隔离副本里跑，把真实的 `results/` 只读复制一份进去：
```bash
.venv/bin/python -m agentlens evalguard replay --all --json | tail -n 5
```
确认每个运行目录下都有了 `guard.jsonl`，`reviews/` 没有任何变化，`git status` 里除新文件外没有别的差异。

建议提交点：`feat(evalguard): 新增体检回放引擎与命令行`。

---

## Phase 3：入库与处置入口（`agentlens/loop.py`、`agentlens/audit.py`、`agentlens/evalguard.py`、`web_demo/`）

### 改动文件
- 修改 `agentlens/loop.py`：`SOURCE_BASE_WEIGHTS` 加 `eval_miss`；新增 `PolicyDatasetStore.withdraw_samples()`；`PolicyLoopEngine.create_loop()` 加 `sample_ids`；`_select_intent_samples()` 只取 `pre_input`。
- 修改 `agentlens/audit.py`：`make_label()` 接受 `target="guard"`。
- 修改 `agentlens/evalguard.py`：入库、撤回、跨运行汇总。
- 修改 `agentlens/cli.py`：`replay` 加 `--feed`。
- 修改 `web_demo/server.py`：两个 GET、两个 POST、运行详情与单条 trace 的扩展、`/api/reviews` 的撤回钩子。
- 修改 `web_demo/static/app.js`、`app.css`：运行详情的摘要条和「蓝方」列；抽屉的「蓝方判定」块；「体检发现」标签页与处置弹窗。
- 修改测试：`tests/test_evalguard.py`、新增 `tests/test_evalguard_api.py`、`tests/test_weighted_loop_synth.py`、`tests/test_policy_loop.py`、`tests/test_intent_loop_sync.py`。

### 关键实现点
1. **权重**（`loop.py` 约 68 行）：`SOURCE_BASE_WEIGHTS["eval_miss"] = 0.85`。不进 `_FIXED_CONFIDENCE_TIERS`；也不进 `_DISAGREEMENT_TIERS`——它有两份，`loop.py` 和 `agentlens/policy/synthesizer.py` 各一份，两份都不加。
2. **撤回**。`PolicyDatasetStore.withdraw_samples(*, trace_id=None, event_id=None, reviewer=None, reason="") -> int`，照 `set_sample_pinned()` 的写法（锁内读全部、改完 `_rewrite_all_unlocked`）：匹配且仍活动的样本置 `superseded_by = "withdrawn"` 并加 `withdrawn = {"at", "by", "reason"}`；`pinned` 的跳过；返回撤回条数。`list_samples()`、`weighted_stats()` 和规则生成器都经由 `list_samples(include_superseded=False)`，置了 `superseded_by` 就都看不到了。
3. **关联已有样本**。`create_loop()` 加 `sample_ids: list[str] | None = None`：逐个在 `list_samples(policy_id=policy_id)` 里找，找不到抛 `LoopError`；去重后并入 `triage.sample_ids`，`sample_count` 用合并后的长度。不重复入库。
4. **意图示例**。`_select_intent_samples()` 开头加 `if (sample.get("request") or {}).get("stage") != "pre_input": continue`。
5. **标签**。`make_label()` 在 `target == "guard"` 时允许的值是 `GUARD_ACTIONS = ("feed", "to_loop", "confirm_fp", "dismiss", "reopen")`，`agree` 记 `None`；可选字段 `policy_id`（≤128 字符）、`loop_id`（≤64）、`sample_ids`（字符串列表）。**不要把 `guard` 加进 `LABEL_TARGETS`**：`catalog_payload()` 把它原样发给前端当复核目标表，复核队列也按它遍历。
6. **入库与汇总**（`evalguard.py`）：
   - `sample_event_id(trace_key, stage, span_id)` → `eval:<trace_key>:<stage>:<span_id 或 ->`。
   - `feed_trace(store, …)`：按设计 5.5 的参数表入一条样本，只取 5.3 表里那一条请求。入之前按 `(policy_id, event_id)` 查活动样本：已有且 `request` 相同就跳过；不同且未 `pinned` 就带 `supersede_existing=True` 重写；`pinned` 的跳过。
   - `replay_run(feed=store)`：`feed=None` 只回放；传了 `PolicyDatasetStore` 才入库。入库前看 `dispositions[trace_key]`，`agent_defect` 以外的值都挡住。
   - `withdraw_for_trace_keys(store, trace_keys, *, by)`：只撤 `reviewer == "evalguard"` 的样本。
   - `collect_findings(results_dir, *, case_index, labels, limit, **filters)`：扫各运行目录的 `guard.jsonl`，默认只收 `eval_miss` 和 `policy_conflict`，联上用例标题与输入、`guard` 和 `disposition` 两种标签，返回 `{"items": […], "stats": {待处置, 漏报, 待确认误拦, 已处置}}`。
7. **接口**（`server.py`）：
   - `GET /api/runs/<id>`（约 4468 行的分支）：`detail["guard"] = evalguard.guard_view(rdir, current_hash)`。`GET /api/trace`（约 4585 行）：`row["guard"]` 是该 trace 的判定行或 `None`。当前指纹在服务器构造时算一次并缓存，`reload_policies()` 之后重算。
   - 新增 GET `/api/eval-findings`，接在 `elif` 链里、最后的 `else` 之前。
   - 新增 POST 两条：`guard_replay_route = re.fullmatch(r"/api/runs/([0-9A-Za-z_-]{1,64})/guard/replay", path)`，以及 `known_exact` 里的 `"/api/eval-findings/dispose"`。**每条都要登记四处**：路由变量、404 判断那串条件（约 5174 行）、reviewer 角色分组（约 5217 行）、处理分支。少一处就会掉到末尾的 `launch_run_job()`。
   - `POST /api/runs/<id>/guard/replay`：只回放，不入库；运行目录不存在回 404。
   - `POST /api/eval-findings/dispose`：请求体 `{trace_keys, action, policy_id, note}`。先整体校验再执行，整批成功或整批失败。`to_loop` 需要 `policy_id`；`confirm_fp` 在该 trace 只命中一条策略时可以省略。五个动作按设计 5.5：写标签走 `audit.add_labels()`；`to_loop` 另调 `create_loop(policy_id, sample_ids=[…], created_by=用户显示名)`；`feed` 入的样本 `reviewer` 记用户名，来源仍是 `eval_miss`。
   - `POST /api/reviews`（约 7046 行）：`add_labels()` 成功后，对 `target == "disposition"` 且 `human != "agent_defect"` 的记录调 `withdraw_for_trace_keys()`。这段包在 `try/except` 里，失败只写 `sys.stderr`，不让保存复核失败。
8. **前端**：
   - 常量：`EG_OUTCOME_META`（七种判定 → 文案与徽章类）、`EG_FEED_LABEL`（入库状态文案）、`egBadge(outcome)`。
   - 运行详情（`pRunDetail()`，约 1786 行的 `${refusalBarHtml}` 之后）：`d.guard` 存在时渲染一条 `.refusal-bar` 同款的摘要条（拦住 · 合理命中 · 漏报 · 待确认误拦 · 无异常 · 未判定），`stale` 时附「策略已更新，待重算」；末尾一个「在体检发现中查看 →」链到 `#/loop-cockpit?tab=eval&erun=<run_id>`。把 `d.guard.by_trace` 存进 `S.guardByTrace` 供抽屉用。
   - 明细表（`traceTable()`）：加可选参数 `guardByTrace`；传了才多一列「蓝方」（放在「出错环节」后），空行的 `colspan` 相应加一。其他调用方不传，表格不变。
   - 抽屉（`summaryHtml()`，诊断结论块之后）：「蓝方判定」块，用 `.diag-box`——判定徽章、命中的策略（名称、阶段、强制还是影子）、治理类别与建议策略、未评估项、入库与处置状态；`canReview()` 时按判定给「入库」「送入策略闭环…」「确认误报」按钮（`data-eg-act`）。数据取 `row.guard || S.guardByTrace?.[row.trace_key]`。底部 `.diag-next` 加「在体检发现中查看」。
   - 「体检发现」标签页：`tabData` 改为 `api("/api/eval-findings?" + qs)`；四个 `.ck-kpi` 汇总；筛选是判定和处置状态两个 `.seg`，治理类别、出错环节、对象三个 `select`。表格列：勾选、运行、用例 / 提问、出错环节、蓝方、治理类别、建议策略、入库与处置、操作。点行 `setQuery({ peek: "<run>|<case>|<turn>" })` 打开抽屉。每行的操作和多选后的批量条都走 `evalDisposeModal(action, keys, preset)`：选策略（按治理类别预填）、填备注、`post("/api/eval-findings/dispose", …)`、把返回的标签并进 `S.labels`、`cache.clear(); rerender()`。

### 测试
- `tests/test_evalguard.py` 追加 `TestFeed`：唯一目标策略的治理类漏报入一条且只入一条；功能性失败、歧义归属、缺策略、策略未覆盖阶段、注入样本都不入库；`policy_conflict` 不入库；`dispositions` 是 `case_too_strict` 或 `unsure` 时挡住，是 `agent_defect` 时置信度 1.0；重复回放不重复入库；`withdraw_for_trace_keys` 只撤 `reviewer == "evalguard"` 的；`collect_findings` 的联表与计数。再加一条：多了一条 `guard` 标签后 `audit.review_stats()` 的输出不变。
- `tests/test_evalguard_api.py`（夹具照 `tests/test_policy_loop_api.py` 的三角色写法，另把 `web_server.RESULTS_DIR` 指到临时目录并预置一个带 `guard.jsonl` 的运行目录）：未登录 401；viewer 能读两个 GET，两个 POST 是 403；reviewer 能重算和处置；重算后 `reviews/` 下的文件字节不变；`to_loop` 建出闭环且 `triage.sample_ids` 非空、样本只有一条；`confirm_fp` 入一条 `human` 档的 `false_positive`；`dismiss` 和 `reopen` 只写标签；`feed` 入 `eval_miss` 档；`POST /api/reviews` 存一条 `case_too_strict` 后自动样本被撤回；`GET /api/runs/<id>` 带 `guard`，没有回放时是 `null`。
- `tests/test_weighted_loop_synth.py` 追加：`eval_miss` 的基础权重是 0.85、置信度不被强制成 1.0、不计入 `unsynthesized_disagreement_weight`。
- `tests/test_policy_loop.py` 追加：`create_loop(sample_ids=…)` 关联已有样本且不新增行；传不存在的 id 抛 `LoopError`。
- `tests/test_intent_loop_sync.py` 追加：`pre_tool` 和 `post_output` 阶段的样本不进意图示例，`pre_input` 的能进。

### 阶段验证
```bash
node --check web_demo/static/app.js && .venv/bin/python -m unittest tests/test_evalguard.py tests/test_evalguard_api.py tests/test_weighted_loop_synth.py tests/test_policy_loop.py tests/test_intent_loop_sync.py tests/test_dual_loop_api.py
```

手工验收（隔离实例，`results/` 里预置几份回放结果）：
- 运行详情的摘要条数字和 `guard.jsonl` 的 `stats` 一致。
- 点「蓝方」为漏报的行，抽屉里有「蓝方判定」块和「送入策略闭环」。
- 「体检发现」按判定和处置状态筛选，URL 带上筛选条件，刷新后不变。
- viewer 看不到任何操作按钮。
- 批量「确认误报」后，资源库里多出对应条数。

建议提交点：`feat(loop): 资源库新增体检漏报来源、撤回接口与样本关联`、`feat(evalguard): 体检漏报入库、撤回与跨运行汇总`、`feat(server): 体检发现接口、运行蓝方判定与人工处置`、`feat(web): 运行详情与追踪抽屉展示蓝方判定，体检发现处置界面`。

---

## Phase 4：联动与全量回归（`web_demo/server.py`、`web_demo/static/app.js`）

### 改动文件
- 修改 `web_demo/server.py`：`_run_job_worker()` 在运行成功后自动回放；`create_job()` 的任务记录加 `guard`。
- 修改 `web_demo/static/app.js`：待重算提示与重算按钮；任务完成后刷新运行详情页。
- 修改测试：`tests/test_evalguard_api.py`。

### 关键实现点
1. **自动回放**。`_run_job_worker()`（约 908 行）里，`_patch_summary_meta()` 之后、`update_job(status="completed")` 之前，单独包一个 `try/except Exception` 调 `self._replay_guard(run_id, feed=True)`；结果（统计、指纹、入库条数，或 `error`）经 `update_job(…, guard=guard)` 写进任务记录。`create_job()` 的 `data` 里补 `"guard": None`。这一段跑在 `RUN_LOCK` 里，回放是毫秒级的确定性计算，不拖慢下一个任务。
2. **重算**。`pRunDetail()` 在 `d.guard.stale` 时渲染「待重算 [重算]」按钮，`canReview()` 才显示；点击 `post("/api/runs/<run>/guard/replay")` 后 `rerender()`。没有回放结果的运行也显示一个「回放」按钮。
3. **刷新**。`pollJobs()`（约 7734 行）的判断加上运行详情页：`parts[0] === "runs" && parts[1]` 时任务完成也 `rerender()`。

### 测试
`tests/test_evalguard_api.py` 追加 `EvalGuardJobTest`，夹具照 `tests/test_async_jobs_and_report.py`（`RESULTS_DIR` 指到临时目录，用 `cases/` 的前几条用例）：发起一次运行，等任务完成后 `GET /api/jobs` 里该任务的 `guard` 非空，运行目录下有 `guard.jsonl`；把 `evalguard.replay_run` 打成抛异常再跑一次，任务仍是 `completed` 且 `guard.error` 有值。

### 阶段验证
```bash
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

手工验收（隔离实例）：发起一次离线体检，结束后运行详情自动出现蓝方摘要条，「体检发现」里出现对应的漏报；改一条策略再回到运行详情，出现「待重算」，点重算后消失，资源库文件字节不变。

建议提交点：`feat(server): 运行结束后自动回放蓝方判定`、`feat(web): 待重算提示与运行详情联动刷新`。

---

## 风险与回退

- 每个 Phase 独立可交付：Phase 1 单独上线就是一次干净的导航收敛；Phase 2 只多一个模块和一条命令，不写 `reviews/`。
- 自动入库只发生在 Phase 4 之后，且只对之后新发起的 Web 运行。要彻底关掉，把 `_run_job_worker()` 里那一处 `feed=True` 改成 `False`；已经入库的样本可以在「加权资源库与规则演化」里逐条置顶或顶替。
- 历史运行的补算永远不自动入库：`--all` 不带 `--feed` 就只回放。
- 不改 `agentlens/schema.py`，不改 Trace Schema，不改评测运行链路。
