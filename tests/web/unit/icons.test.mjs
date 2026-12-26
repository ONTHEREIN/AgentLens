import test from "node:test";
import assert from "node:assert/strict";
import ui from "../../../web_demo/static/ui-core.js";

const REQUIRED_ICONS = [
  "x", "maximize-2", "minimize-2",
  "chevron-up", "chevron-down", "chevron-left", "chevron-right",
  "plus", "refresh-cw", "search", "sliders-horizontal", "settings", "sparkles",
  "check-circle-2", "alert-triangle", "x-circle", "info",
  "external-link", "copy", "trash-2", "history",
];

test("所有必需图标名都存在于 ICONS 且输出合法 24 网格 SVG", () => {
  for (const name of REQUIRED_ICONS) {
    assert.ok(ui.ICONS[name], `缺少图标: ${name}`);
    const svg = ui.icon(name, { size: 15, cls: "ic-test" });
    assert.match(svg, /^<svg\b/);
    assert.match(svg, /viewBox="0 0 24 24"/);
    assert.match(svg, /stroke="currentColor"/);
    assert.match(svg, /width="15" height="15"/);
    assert.match(svg, /class="ic-test"/);
  }
});

test("icon() 对 cls 与 label 做 HTML 属性转义", () => {
  const svg = ui.icon("x", { cls: 'bad" onclick="alert(1)', label: '<关闭>' });
  assert.ok(!svg.includes('onclick="alert(1)"'));
  assert.ok(svg.includes("&quot;"));
  assert.ok(svg.includes('aria-label="&lt;关闭&gt;"'));
});
