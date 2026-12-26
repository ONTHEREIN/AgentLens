import test from "node:test";
import assert from "node:assert/strict";
import ui from "../../../web_demo/static/ui-core.js";

test("三条历史地址精确映射并保留附加查询参数", () => {
  assert.equal(ui.redirectLegacy(["policies"], "tab=webhooks"), "#/settings?tab=notifications");
  assert.equal(ui.redirectLegacy(["policies"], "tab=tokens"), "#/settings?tab=integrations&sec=tokens");
  assert.equal(ui.redirectLegacy(["users"], ""), "#/settings?tab=members");
  assert.equal(ui.redirectLegacy(["users"], "status=pending"), "#/settings?tab=members&status=pending");
});

test("非目标路径与常规策略页返回 null", () => {
  assert.equal(ui.redirectLegacy(["policies"], ""), null);
  assert.equal(ui.redirectLegacy(["policies"], "tab=policies"), null);
  assert.equal(ui.redirectLegacy(["overview"], ""), null);
  assert.equal(ui.redirectLegacy(["settings"], "tab=general"), null);
});
