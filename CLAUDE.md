# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

项目定位、命令、架构、红线的唯一来源是 `CODEBUDDY.md`（与 CodeBuddy 共用，改规则只改那一份）：

@CODEBUDDY.md

接手前先读 `docs/接手必读.md`；与 `docs/赛题官方原文与评分标准.md` 冲突时以官方原文为准。

## 补充：审计台与终端演示（CODEBUDDY.md 未列）

```bash
.venv/bin/python web_demo/server.py    # 审计台 → http://127.0.0.1:8765（仅绑回环地址）
.venv/bin/python demo.py               # 终端一键演示：测链路 → 归因 → 回溯，复用 5 条种子用例
```

审计台是产品主界面（设计见 `docs/审计台重设计方案.md`），按对象分五页：概览（按被测对象看最新正式运行）/
运行（列表、详情、两两对比 = 门禁）/ 追踪（选一次运行或某天的线上对话看全部 trace）/ 标注（队列 + 专注标注模式）/
裁判（规则、LLM、归因器的一致率、盲评 κ、混淆矩阵、注入校准）。所有 trace 都在同一个右侧抽屉里看
（URL 参数 `peek=<run_id>|<case_id>|<turn>`），筛选条件都在 URL 里。前端是原生 JS（`web_demo/static/app.js` + `app.css`），无构建、无 CDN。
- 统计逻辑全部在 `agentlens/audit.py`，`web_demo/server.py` 只做 HTTP 封装，不要在页面层补逻辑。
- 运行命名：`run --name v2` 写进 summary.json；事后起名（页面「起名」按钮）记在 `results/names.json`。
  **只有有名字的运行算正式结论**：概览、走势、运行列表默认只看它们，其余是临时运行。注入集（faults / calibration）只在「裁判」页出现。
- 标注队列：人建的队列存 `reviews/queues.json`（要提交）——κ 抽样（`audit.sample_items`：失败 / 通过各半、按维度轮抽、seed 固定）
  或在追踪表里勾选加入；系统建议队列按 `audit.QUEUE_REASONS` 现算（每条用例只看最近一次运行，注入样本不进）。
- 标注三项（总判定 / 归因层 / LLM 忠实度）各标各的；「问题出在」（`audit.DISPOSITIONS`）只是可选标签，不推导别的项、不进 κ。
  **κ 只用盲评标注、取第一次**（`blind: true`，标注时隐藏机器结论）；一致率用所有亲眼看过的标注。
  同组批量沿用的标注带 `batch_of`，两者都剔除。抽屉里直接标的是临时标注（不带 queue）。
- 试用标注流程用 `server.py --labels <临时文件> --queues <临时文件>`，别往 `reviews/` 写测试数据。
- 线上对话：直接读软帮手聊天页的 trace 日志（`ONEGZUS_TRACE_DIR`，默认同级 `GZUS-PRO-agent/services/api/data/traces`），
  每天一个 `chat-<日期>` 运行；没有预设期望，只判执行状态 + LLM 忠实度，列表只读裁判缓存、打开详情才联网判定。
- 软帮手对真实账号开放后，线上对话里 `meta.account == "real"` 的轮次含本人真实数据：
  裁判缓存写 `judgements/local/`（已 gitignore），这类 trace 与缓存只留本地，不得提交、截图外传或写进材料。
- 写入只有三处：`reviews/labels.jsonl`（标注，追加写）、`reviews/queues.json`（队列）、`results/names.json`（运行名）。
  人工标注与队列条目按 trace 内容指纹（不含计时字段）记账，回放复跑自动沿用；
  `reviews/` 是标注集（M2 的 Kappa 数据），要提交，不要当运行产物清理。
- 页面发起的运行：`onegzus` 固定 `record=False`，永远不从页面调用被测模型；勾了 LLM 裁判时，没缓存的样本会联网调用裁判。
- 维度 / span 的中文名表在 `agentlens/audit.py`（`DIMENSION_LABELS`，审计台与 HTML 报告共用），`schema.py` 的维度若有变动需同步；导入时有断言兜底。

## 注意

- 每次 `run` 都会在 `results/` 下新建一个 `<run_id>/` 目录；只为验证而跑的结果不要提交。
