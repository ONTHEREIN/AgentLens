# lib_mt_forget_001 turn3 · answer_text

该忘未忘：第 3 轮仍套用已撤回的年份限制

- kind: stub（内存桩输出；不读不写 recordings/，不联网）
- 期望判红检查：answer_text
- canonical run：run-20261215-0954-8672
- 旧 run：换掉时在 manifest.runs 里写 superseded_reason（重录—判定能力变化/三臂对照中的非目标臂/早期草稿），并在本文件标 superseded

复现：.venv/bin/python scripts/multiturn_red_selftest.py --write notes/evidence
