import test from "node:test";
import assert from "node:assert/strict";
import ui from "../../../web_demo/static/ui-core.js";

test("toastTone 按文案判定 fail / warn / info，显式 tone 优先", () => {
  assert.equal(ui.toastTone("读取设置失败：连接被拒绝"), "fail");
  assert.equal(ui.toastTone("未找到追踪：r1 / c1"), "fail");
  assert.equal(ui.toastTone("已降级为本地缓存"), "warn");
  assert.equal(ui.toastTone("已复制到剪贴板"), "info");
  assert.equal(ui.toastTone("读取设置失败", "info"), "info");
  assert.equal(ui.toastTone("已保存设置", "pass"), "pass");
});
