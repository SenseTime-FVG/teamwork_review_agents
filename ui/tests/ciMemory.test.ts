import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { gitBytesText } from "../src/runLogPresentation.ts";

// 摘要只返回字节数，详情从原有的性能对象读取，三个入口都跳过缺少样本的历史记录。
test("事件、执行记录与 CI 详情统一显示内存峰值和二进制单位", () => {
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  assert.equal(gitBytesText(822 * 1024 ** 2), "822.0 MiB");
  assert.equal(gitBytesText(1.5 * 1024 ** 3), "1.5 GiB");
  assert.equal(app.match(/preflight\.peak_rss_bytes != null && <small>.*gitBytesText\(preflight\.peak_rss_bytes\)/g)?.length, 2);
  assert.match(app, /value\.peak_rss_bytes != null && <div><dt>内存峰值（RSS）<\/dt><dd>\{gitBytesText\(value\.peak_rss_bytes\)\}/);
  assert.match(app, /可用内存至少 3 GiB 且 CPU 使用率低于 75%/);
});
