import test from "node:test";
import assert from "node:assert/strict";
import ui from "../../../web_demo/static/ui-core.js";

test("DrawerState dirty 时拦截关闭并标记 pendingConfirm，force 可强制关闭", () => {
  const ds = new ui.DrawerState();
  let dirty = true;
  ds.openDrawer({ mode: "action", size: "md", dirtyCheck: () => dirty });
  assert.equal(ds.canClose(), false);
  assert.equal(ds.pendingConfirm, true);
  assert.equal(ds.close(), false);
  assert.equal(ds.open, true);

  // URL 重绘无 peek 时绝不误关 action 抽屉
  assert.equal(ds.shouldCloseOnEmptyUrl(), false);

  assert.equal(ds.close({ force: true }), true);
  assert.equal(ds.open, false);
});

test("DrawerState toggleFull 往返及 URL 驱动抽屉记忆会话铺满态", () => {
  const ds = new ui.DrawerState();
  ds.openDrawer({ mode: "url", size: "lg" });
  assert.equal(ds.isFull, false);
  assert.equal(ds.toggleFull(), true);
  assert.equal(ds.isFull, true);
  assert.equal(ds.shouldCloseOnEmptyUrl(), true);
  ds.close();

  // 下一次打开 URL 抽屉继承会话内记住的铺满态
  ds.openDrawer({ mode: "url", size: "lg" });
  assert.equal(ds.isFull, true);
  assert.equal(ds.toggleFull(), false);
  assert.equal(ds.isFull, false);
});
