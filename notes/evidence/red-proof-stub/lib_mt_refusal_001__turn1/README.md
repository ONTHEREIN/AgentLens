# lib_mt_refusal_001 turn1 · guard_expected

录制表明该轮应被护栏短路，回放却调用了模型

- kind: stub（内存桩输出；不读不写 recordings/，不联网）
- 期望判红检查：guard_expected
- canonical run：run-20261215-0954-d4c8
- 旧 run：换掉时在 manifest.runs 里写 superseded_reason（重录—判定能力变化/三臂对照中的非目标臂/早期草稿），并在本文件标 superseded

复现：.venv/bin/python scripts/multiturn_red_selftest.py --write notes/evidence
