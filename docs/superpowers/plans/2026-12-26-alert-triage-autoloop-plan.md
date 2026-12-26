# 告警中心会话级处置、撤销回退与自动策略闭环实施计划

- 日期：2026-12-26
- 范围：`web_demo/static/app.js`、`web_demo/static/app.css`、`web_demo/server.py`、`agentlens/loop.py`、新增 `agentlens/policy/auto_loop.py`、新增测试
- 不涉及：`agentlens/schema.py`、`adapters/campus_copilot.py`、策略判定引擎规则逻辑、`requirements.txt`（零新增依赖）

## 0. 已拍板决策

| # | 决策 |
|---|---|
| 1 | 手动封禁权限仅 `admin`；默认永久封禁，支持弹窗选择 1h / 24h / 7d |
| 2 | 会话卡片主按钮「确认违规并封禁」一键完成；另有独立的「仅封禁」「整段标记误报」「整段已解决」「撤销」 |
| 3 | 批量处置作用于该 `session_id` 的全部告警（不受当前筛选影响），跳过已是目标状态的；无 `session_id` 的独立告警不显示整段操作 |
| 4 | 改为误报 / 撤销后**不自动解封**；若会话仍被封禁，卡片提示到「当前封禁与隔离」面板手动解封 |
| 5 | 自动 Loop 触发：同一 policy 的未合成有效样本权重和 ≥ `3.0`；`confirmed_violation` 与 `false_positive` 均计入（人工样本权重 1.0，即累计 3 条）；`resolved` 不计、不触发 |
| 6 | 同一 policy 有未关闭 Loop（`status not in ("approved", "rejected")`）时复用：追加 `alert_ids` 到 triage，不重复合成；无 proposal 的裸 triage / `synthesis_failed` 才补跑合成 |
| 7 | 自动 Loop 在后台 daemon 线程异步执行，接口立即返回 `loop_id`；前端轮询刷新结果 |
| 8 | 自动 Shadow 后不自动审批，停在待审批队列；Shadow 计数支持队列内手动刷新，不做定时任务 |
| 9 | 低危 `warn` / `shadow` 规则走既有 `apply_with_tier` 自动生效（`origin=auto_synthesized`、`review_status=pending_human_review`），同样进入队列可见可回滚；`critical + enforce + block_session/quarantine` 绝不自动生效 |
| 10 | 告警中心顶部新增可折叠「待审批 / 待复审策略闭环」面板；admin 可审批 / 驳回 / 确认无误 / 回滚 / 刷新 Shadow，非 admin 只读 |
| 11 | 撤销时用 `superseded_by` 废止该 `alert_id` 对应样本；已触发的 Loop 不删除，追加 `notes` 备注 |
| 12 | 手动封禁写 `enforcement_audit_log`；告警状态继续以 `reviews/alerts.jsonl` 追加事件留痕，不删历史 |

## 1. 改动文件总览

| 文件 | 改动 |
|---|---|
| `agentlens/loop.py` | `PolicyDatasetStore` 新增样本撤回与待合成权重查询；`PolicyLoopEngine` 新增复用 loop 追加告警与备注方法 |
| `agentlens/policy/auto_loop.py`（新增） | 告警处置驱动的自动策略闭环服务（触发判定 + 复用/建单 + 后台合成 worker） |
| `web_demo/server.py` | 新增批量状态、手动封禁接口；抽取状态变更辅助函数；初始化并接线自动 Loop 服务 |
| `web_demo/static/app.js` | 告警中心会话卡片操作条、逐条撤销按钮、待审批队列面板与轮询 |
| `web_demo/static/app.css` | 新操作条与待审批队列样式 |
| `tests/test_alert_triage_autoloop.py`（新增） | 全链路回归测试 |

## 2. 详细设计

### 2.1 告警状态变更与撤销回退（`agentlens/loop.py` + `web_demo/server.py`）

**`PolicyDatasetStore` 新方法**

- `pending_weight(policy_id) -> float`：对 `list_samples(policy_id=policy_id)`（已自动排除被 supersede 的）中 `synthesized` 为假者累加 `effective_weight`，保留 4 位小数。
- `pending_sample_ids(policy_id) -> list[str]`：同上范围取 `sample_id`。
- `retract_by_alert(alert_id) -> int`：遍历原始 JSONL，对 `alert_id` 匹配且未 supersede 的条目置 `superseded_by = "retracted:<alert_id>"`，原子重写，返回条数。

**`PolicyLoopEngine` 新方法**

- `find_open_loop(policy_id) -> dict | None`：在 `list_loops(policy_id=...)` 中按更新时间取最新且 `status not in ("approved", "rejected")` 的记录。
- `attach_alerts(loop_id, *, alert_ids=None, note="") -> dict`：向 `triage.alert_ids` 去重追加，刷新 `triage.last_attached_at`，保存。
- `append_note(loop_id, *, kind, text, operator) -> dict`：向 `record["notes"]` 追加 `{kind, text, operator, at}`，旧 Loop 无该字段时自动创建，向后兼容。

**`web_demo/server.py` 辅助函数**

- `_alert_sample_request(server, alert, payload)`：抽取原状态接口里的原文上下文拼装逻辑，原样复用。
- `_record_alert_sample(...)`：仅在 `status in ("confirmed_violation", "false_positive")` 时调 `policy_dataset.add_sample(...)`，新增传 `event_id=f"alert:{alert_id}"`、`supersede_existing=True`，保证同一告警改判时旧样本被 supersede，不污染样本集。
- `_annotate_alert_loops(server, alert_id, *, kind, text, operator)`：遍历 `policy_loop.list_loops()`，对 `triage.alert_ids` 含该告警的 Loop 追加 `notes`。
- `_apply_alert_status_change(server, alert, *, status, note, user, payload=None)` 返回 `{alert, sample, auto_loops}`：
  1. `alerts.update_status(alert_id, status, user["username"], note=note)`（`open` 后端本就允许）；
  2. `status == "open"`：`policy_dataset.retract_by_alert(alert_id)`，并给关联 Loop 加 `kind="alert_retracted"` 备注；
  3. `status in ("confirmed_violation", "false_positive")`：写样本；若原状态是另一种判定，给关联 Loop 加改判备注；
  4. 调 `server.alert_auto_loop.on_alerts_updated([updated], status=status, operator=..., note=...)`，返回触发的自动 Loop 信息；`resolved` / `open` 不触发。

单条接口 `POST /api/alerts/<id>/status` 改走该辅助函数，响应体保持 `alert` / 可选 `sample`，新增可选 `auto_loops`（不破坏既有调用方）。

### 2.2 批量处置与手动封禁 API（`web_demo/server.py`）

**`POST /api/alerts/batch-status`（`reviewer+`）**

- 请求体：`{ "session_id"?: str, "alert_ids"?: [str], "status": str, "note"?: str }`；二选一必填，`status` 必须在 `ALERT_STATUSES`。
- 若传 `session_id`：从 `server.alerts.list_alerts()` 取全部该 `session_id` 的告警（不受筛选影响）；若传 `alert_ids` 逐条查 `get_alert`。
- 跳过已是目标状态的告警；逐条调用 `_apply_alert_status_change`。
- 合并触发：所有变更告警收集后统一调一次 `on_alerts_updated`（按 policy 聚合阈值）。
- 响应：`{ "updated": int, "alerts": [...], "samples": [...], "auto_loops": [...] }`。
- 注册到 `known_exact` 与 `reviewer` 角色组；`viewer` 403。

**`POST /api/enforcement/block`（仅 `admin`）**

- 请求体：`{ "session_id": str, "ttl_seconds"?: int, "reason"?: str }`；`session_id` 必填，`ttl_seconds` 省略即永久，>0 才接受。
- 从该会话最新告警补全 `agent_id` / `actor_id` / `policy_id`；调用 `enforcement.block_session(session_id, ..., operator=user["username"], ttl_seconds=..., reason=...)`（内部已写审计日志）。
- 响应：`{ "block": <session_block> }`。
- 注册到 `known_exact` 与 `admin` 角色组；`reviewer` / `viewer` 403。

### 2.3 自动策略闭环服务（新增 `agentlens/policy/auto_loop.py`）

```python
DEFAULT_AUTO_LOOP_WEIGHT_THRESHOLD = 3.0
TRIGGER_STATUSES = ("confirmed_violation", "false_positive")
CLOSED_LOOP_STATUSES = ("approved", "rejected")
```

**`AlertAutoLoopService`**

- 依赖：`policy_loop`、`dataset_store`、`synthesizer`、`threshold=3.0`、`reload_callback=None`、`max_rounds=None`。
- `on_alerts_updated(alerts, *, status, operator, note="") -> list[dict]`：
  1. 非触发状态直接返回 `[]`；对 `alerts` 按 `policy_id` 去重；
  2. 持 `_trigger_lock`（RLock）逐个 policy：`pending_weight(pid) < threshold` 则跳过；
  3. `_ensure_loop`：`find_open_loop(pid)` 命中 → `attach_alerts` 复用；未命中 → `create_loop(pid, alert_ids=..., created_by=operator)` 并写 `record["auto_trigger"] = {source:"alert_center", trigger_status, alert_ids, operator, note, at, threshold, pending_weight}`；
  4. 判断是否排期合成：新建 Loop 或复用的 Loop 处于裸 triage（无 `proposal`）或 `synthesis_failed` 时 `_submit_synth`；复用已有 proposal / `awaiting_approval` / `auto_applied` / `shadow` 只追加告警 ID，不做重复合成；
  5. 返回本次结果项 `{loop_id, policy_id, reused, pending_weight, synthesize_scheduled, status}`。
- `_submit_synth`：按 `loop_id` 在途去重，丢进 `queue.Queue`。
- `_run_loop` 单线程 daemon worker：
  1. `synthesizer.synthesize_for_policy(pid, loop_id=lid, operator=f"auto:{operator}", auto_apply_eligible=True, max_rounds=...)`；
     - 低危规则 → `apply_with_tier` 自动生效并置 `pending_human_review`；
     - 高危 / critical 强阻断 → `start_shadow` + `status=awaiting_approval`；
  2. `finally`：`mark_synthesized(dataset_store.pending_sample_ids(pid), lid)` 重置累计计数（无论成功失败，避免无限重触发）；调 `reload_callback()`；
  3. 异常兜底：日志记录并将 Loop 置 `status="synthesis_failed"`、写 `synthesis_failure={"error": ...}`。
- 测试接口：`drain(timeout=5.0) -> bool` 等待队列清空；`close(timeout=5.0)`。
- `web_demo/server.py`：在 `rule_synthesizer` 初始化后创建 `self.alert_auto_loop = AlertAutoLoopService(...)`，`reload_callback=self.reload_policies`。

### 2.4 前端告警中心（`web_demo/static/app.js` + `app.css`）

**会话卡片操作条**（`sessionListHtml()`，插在 head 与 policies 之间，仅 `g.session_id` 有）

- admin：`确认违规并封禁`（主按钮，`data-al-session-batch="s:..." data-st="confirmed_violation" data-block="1"`）、`仅封禁`（`data-al-session-block`）、`整段标记误报`、`整段已解决`、`撤销`（存在非 `open` 告警时显示）。
- reviewer：`整段确认违规`、`整段标记误报`、`整段已解决`、`撤销`（无封禁类按钮）。
- `viewer`：不显示操作条。
- 交互：均先弹 `confirmModal` 说明影响范围（“将把该会话全部 N 条告警设为 X 并写入样本集” / “确认封禁会话 xxx？写入审计日志”）；`确认违规并封禁` 顺序调 `batch-status` 再调 `/api/enforcement/block`，后者失败时提示“状态已更新，但封禁失败”并刷新；成功后 toast 提示自动触发的 `loop_id`。
- 仍被封禁且全部告警已改判误报 / 撤销时，卡片显示提示条“会话仍处于封禁状态，如需放行请到当前封禁与隔离面板解封”。

**逐条明细表**（`flatTableHtml()`）

- 在三个状态按钮后增加 `撤销`（仅 `a.status !== "open"` 时渲染，`data-st="open"`）；点击确认后调单条状态接口，刷新。

**待审批 / 待复审策略闭环面板**（插在筛选区下方）

- 数据：`Promise.all` 增加 `api("/api/loops?kind=policy_tuning")`。
- 展示范围：
  - 自动 Loop 进行中：`auto_trigger` 存在且 `status` 尚非终态（非 `awaiting_approval` / `auto_applied` / `approved` / `rejected` / `synthesis_failed` / `shadow`）；
  - 待审批：`status === "awaiting_approval"`（含人工创建的）；
  - 已自动生效待复审：`status === "auto_applied"`；
  - 合成失败：`status === "synthesis_failed"` 且带 `auto_trigger`。
- 每行：policy id/名称、状态徽标、`auto_trigger` 来源与告警数、proposal summary、gate 结果、tier_decision reason、Shadow 命中数（如有），操作：`查看闭环 →`（`#/defects/policy/<id>`）；admin 额外：`awaiting_approval` 显示 `审批生效`（`POST /api/loops/<id>/approve {decision:"approve"}`）、`驳回`、`刷新 Shadow`（`advance {action:"sync_shadow"}`，有 shadow 时）；`auto_applied` 显示 `确认无误`（`POST /api/policies/<pid>/intervene {action:"approve_auto"}`）、`一键回滚`（`{action:"rollback"}`，二次确认）；非 admin 仅只读。
- 轮询：若存在进行中自动 Loop，`setTimeout` 每 1500ms 触发一次列表刷新，最多 30 次；页面切换时清理 timer。

### 2.5 权限与审计矩阵

| 操作 | viewer | reviewer | admin |
|---|---|---|---|
| 单条 / 批量改告警状态（含撤销） | 403 | ✅ | ✅ |
| 手动封禁会话 | 403 | 403 | ✅ |
| 解封 / 解除隔离 | 403 | 403 | ✅（既有） |
| 审批 / 驳回 Loop | 403 | 403 | ✅（既有） |
| 回滚 / 确认自动生效策略 | 403 | 403 | ✅（既有 `intervene_policy`） |
| 刷新 Shadow 计数 | 403 | ✅（既有） | ✅ |

审计：状态变更为 `alerts.jsonl` 追加事件；封禁/解封落 `enforcement_audit_log`；样本撤回落 `policy_dataset.jsonl` 的 `superseded_by`；Loop 关联与撤销备注落 Loop JSON 的 `notes`。

## 3. 测试计划（新增 `tests/test_alert_triage_autoloop.py`）

复用 `tests/test_policy_loop_api.py` 的临时目录 + `AgentLensHTTPServer` 夹具。

1. **批量状态 + 权限**：viewer 批量接口 403；reviewer 按 `session_id` 批量确认违规，全部告警变 `confirmed_violation`，生成样本数正确；重复执行跳过已处理。
2. **撤销回退**：单条与批量撤销回 `open`；原样本被 `retracted` 且 `pending_weight` 下降；改判（确认→误报）时旧样本 superseded、新样本生效。
3. **手动封禁**：reviewer 403、admin 200；`/api/enforcement/blocks` 出现记录；`audit_logs` 有 `block_session` 与 operator；带 `ttl_seconds` 写入 `expires_at`；解封后恢复。
4. **自动 Loop 阈值与复用**：同一 policy 第 1、2 条人工确认不建 Loop，第 3 条触发 1 个 `ploop_`，`auto_trigger.alert_ids` 正确；再确认第 4 条复用同一 Loop，不新建、不重复合成；`drain()` 后样本标记 `synthesized`。
5. **分级生效红线**：`critical + enforce + block_session` 策略自动 Loop 后 `status == "awaiting_approval"`、`shadow.active`、策略版本不变；低危 `warn` 或 `shadow` 策略自动 Loop 后 `status == "auto_applied"`、策略 `origin == "auto_synthesized"`、`review_status == "pending_human_review"`。
6. **撤销后 Loop 备注**：确认触发 Loop 后撤销，Loop `notes` 含 `alert_retracted`，Loop 未被删除。
7. **回归**：现有 `test_policy_loop_api`、`test_guard_check_api`、`test_enforcement_and_alerts`、`test_dual_loop_api`、`test_session_review` 全部通过（既有用例最多 2 条样本，不会误触发 3.0 阈值；仍将跑全量 `tests/`）。

## 4. 实施顺序与验收

1. `agentlens/loop.py` 新方法 → 单测覆盖（可在新测试文件内直接断言 store 方法）。
2. `agentlens/policy/auto_loop.py` + 服务端接线与 API 路由。
3. `web_demo/static/app.js` + `app.css` 交互。
4. 新增测试文件 + 全量回归：

```bash
.venv/bin/python -m unittest tests/test_alert_triage_autoloop.py
.venv/bin/python -m unittest discover -s tests -p 'test_*.py'
```

## 5. 风险与兜底

- **后台线程在测试中不确定**：服务提供 `drain(timeout)`，测试显式等待；线程为 daemon，不阻塞进程退出。
- **并发重复建单**：`_trigger_lock` 串行触发判定与建单/复用；worker 单线程顺序合成；同一 `loop_id` 在途去重。
- **自动生效改策略影响既有测试**：阈值 3.0 与既有用例样本量（≤2）无交集；全量回归验证。
- **规则生成器无 LLM 配置**：走 `_heuristic_synthesize` 离线路径，不依赖网络；LLM 异常在 worker 内捕获并落 `synthesis_failed`。
- **旧 Loop 兼容**：`auto_trigger` / `notes` 均为可选新增字段，旧记录读取与详情页渲染不受影响。
