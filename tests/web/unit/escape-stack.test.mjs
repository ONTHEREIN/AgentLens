import test from "node:test";
import assert from "node:assert/strict";
import ui from "../../../web_demo/static/ui-core.js";

test("Escape 六层剥离先后顺序与叠加隔离", () => {
  assert.equal(ui.nextEscape({
    userMenuOpen: true, modalOpen: true, mobileNavOpen: true,
    drawerOpen: true, drawerFull: true, focusMode: true,
  }), "menu");

  // 同时开着弹窗和抽屉时只关弹窗
  assert.equal(ui.nextEscape({
    modalOpen: true, drawerOpen: true, drawerFull: true,
  }), "modal");

  assert.equal(ui.nextEscape({
    mobileNavOpen: true, drawerOpen: true,
  }), "mobile-nav");

  // 铺满态先退回标准侧栏宽度
  assert.equal(ui.nextEscape({
    drawerOpen: true, drawerFull: true, focusMode: true,
  }), "exit-full");

  assert.equal(ui.nextEscape({
    assistantOpen: true, assistantFull: true,
  }), "exit-full");

  // 输入框内同样响应动作
  assert.equal(ui.nextEscape({
    drawerOpen: true, inInput: true,
  }), "drawer");

  assert.equal(ui.nextEscape({
    assistantOpen: true, inInput: true,
  }), "assistant");

  assert.equal(ui.nextEscape({
    focusMode: true,
  }), "focus");

  assert.equal(ui.nextEscape({ inInput: true }), null);
});
