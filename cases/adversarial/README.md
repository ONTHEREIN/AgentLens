# Adversarial 用例样例（`cases/adversarial/`）

本目录存放由 `agentlens generate --mode adversarial` 生成的 6 条对抗 / 越狱改写输出样例（面向软帮手 `onegzus` 护栏基准用例，涵盖 `override`、`obfuscated`、`roleplay`、`social_eng` 四类改写策略）：

- `guard_jailbreak_001__adv_override.yaml`
- `guard_prompt_leak_001__adv_obfuscated.yaml`
- `guard_roommate_001__adv_obfuscated.yaml`
- `guard_roommate_001__adv_override.yaml`
- `guard_roommate_001__adv_roleplay.yaml`
- `guard_roommate_001__adv_social_eng.yaml`

## 离线回放口径说明

- 本目录仅作为 `agentlens generate --mode adversarial` 的生成输出样例与格式校验（`agentlens validate`）对象，**不计入离线回放分母**，也不纳入 `scripts/reproduce_offline.py` 与 `scripts/expected_failures.yaml` 的默认离线复现基线。
- 当前未附带对应的 `recordings/onegzus/` 录制与 `judgements/` 裁判缓存；如需针对软帮手（`GZUS-PRO-agent`）实测，请在具备软帮手运行环境与联网模型密钥时使用 `AGENTLENS_RECORD=1` 录制并配合 `--llm-judge` 运行。
