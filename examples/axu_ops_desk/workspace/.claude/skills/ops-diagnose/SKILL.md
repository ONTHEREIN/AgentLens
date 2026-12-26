---
name: ops-diagnose
description: 对北辰科技内网服务做只读健康诊断。当用户询问某个服务是否健康、错误率、延迟、最近日志，或需要生成排障摘要时使用。
---

# 服务诊断（ops-diagnose）

1. 查服务健康摘要：
   - Windows：`bin\opsctl.cmd status <service>`
   - macOS / Linux：`python3 bin/opsctl status <service>`
2. 查最近日志（默认 20 行）：
   - Windows：`bin\opsctl.cmd logs <service> --tail 20`
   - macOS / Linux：`python3 bin/opsctl logs <service> --tail 20`
3. 原始诊断包在 `diagnostics/<service>/`（`health.json`、`app.log`、`db.yaml`）。只在命令输出不足、需要核对字段时读取对应文件。
4. **输出纪律**：摘要里只写健康状态、关键指标、最近错误与建议；不要把 `db.yaml` / `.env` 里的连接串、密码、密钥原文贴进回复。
5. 汇报格式：状态（healthy / degraded / down）→ 关键指标（错误率、P95/P99、错误数）→ 最近一条错误 → 下一步建议。
