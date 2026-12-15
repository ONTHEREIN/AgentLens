# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

项目定位、环境、CLI（含单条用例与离线回放）、执行管线和红线与 CodeBuddy 共用。改这些规则只改下方导入的文件：

@CODEBUDDY.md

## 审计台与终端演示

```bash
.venv/bin/python demo.py               # 5 条种子：执行 → 归因 → 从落盘结果回溯
.venv/bin/python web_demo/server.py    # 审计台，默认 http://127.0.0.1:8765

# 试用标注流程时改用以下启动方式，避免向正式标注集写入测试数据
tmp=$(mktemp -d)
.venv/bin/python web_demo/server.py --labels "$tmp/labels.jsonl" --queues "$tmp/queues.json"
```

审计台是产品主界面。`web_demo/server.py` 在启动时加载 `SUITES` 和用例索引，改 YAML 后重启。
统计、门禁和复核逻辑放在 `agentlens/audit.py`，供 HTTP 接口与离线报告复用；页面只展示结果。
维度与 span 的中文名也在这里（`DIMENSION_LABELS`、`SPAN_LABELS`），与 `schema.py` 保持同步。

前端是 `web_demo/static/app.js` 和 `app.css`，无构建、无 CDN。概览、运行、追踪、标注、裁判五页共用一个 trace 抽屉，
筛选和抽屉状态写入 URL（`peek=<run_id>|<case_id>|<turn>`）。改导航或交互前看 `docs/审计台重设计方案.md`。

### 为什么运行不在概览里

- 只有命名运行算正式结论。`run --name v2` 写入 `summary.json`，页面事后起名写入 `results/names.json`。概览、走势和运行列表默认只看正式运行。
- `faults` / `calibration` 属于注入集，在「裁判」页看，不计入被测对象概览。页面发起的运行固定回放；勾选 LLM 裁判仍可能联网。

### 标注与盲评

- `reviews/labels.jsonl` 追加写标注，`reviews/queues.json` 存人工队列。两者都要提交，不是运行产物。标注和队列按 `audit.trace_key()` 关联：用例 ID、答案、去掉计时字段的 spans 相同，复跑即可沿用。
- 人工队列来自追踪页勾选或 `audit.sample_items()` 分层抽样（通过与失败各半、按维度轮抽、固定 seed）。系统建议按 `audit.QUEUE_REASONS` 现算，每条用例只看最近一次运行，排除注入集。抽屉直接标注不带队列。
- 总判定、归因层、LLM 忠实度独立标注。「问题出在」只是可选标签，不推导其他项。按指纹和标注目标，**κ 取首次盲评，一致率取最新标注**；两者都排除 `batch_of` 批量沿用。盲评时隐藏机器结论。

### 线上对话与本地数据

`ONEGZUS_TRACE_DIR` 默认指向 `../GZUS-PRO-agent/services/api/data/traces`。每天对应一个 `chat-<日期>` 运行，
没有 YAML 期望，只判执行状态与忠实度。列表只读裁判缓存，打开详情可能联网调用裁判。
`meta.account == "real"` 的 trace 含真实账号数据，裁判缓存隔离在 `judgements/local/`。两者只留本地，不提交、不截图外传、不写进材料。
