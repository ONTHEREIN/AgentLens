import test from "node:test";
import assert from "node:assert/strict";
import ui from "../../../web_demo/static/ui-core.js";

test("第 4 条通知进入时最早一条自动移出，始终最多 3 条", () => {
  const q = new ui.NotifyQueue({ maxVisible: 3 });
  const id1 = q.push("第一条");
  const id2 = q.push("第二条");
  const id3 = q.push("第三条");
  assert.deepEqual(q.list().map((x) => x.id), [id1, id2, id3]);
  const id4 = q.push("第四条");
  assert.deepEqual(q.list().map((x) => x.id), [id2, id3, id4]);
});

test("每条通知按各自停留时长过期，悬停期间暂停推进，关闭键只移除自己", () => {
  const q = new ui.NotifyQueue({ maxVisible: 3 });
  const idShort = q.push({ message: "快提示", duration: 1000 });
  const idMid = q.push({ message: "中提示", duration: 2500 });
  const idLong = q.push({ message: "读取失败", duration: 4200 });

  q.pause();
  q.tick(2000);
  assert.equal(q.list().length, 3, "悬停暂停期间不应过期");

  q.resume();
  q.tick(1100);
  assert.deepEqual(q.list().map((x) => x.id), [idMid, idLong]);

  q.dismiss(idMid);
  assert.deepEqual(q.list().map((x) => x.id), [idLong]);

  q.tick(3200);
  assert.equal(q.list().length, 0);
});
