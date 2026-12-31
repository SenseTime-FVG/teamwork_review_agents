import assert from "node:assert/strict";
import test from "node:test";
import { activeTemporaryModel, globalContextWindow, inheritedAgentWindow } from "../src/contextWindow.ts";
import { copySelection, localDeadline, remainingTime, validityPayload } from "../src/temporaryModel.ts";
import type { ConfigDocument } from "../src/types.ts";

// 同一个截止时间在本地输入、提交和运行边界上应一致。
test("小时和天只提交时长，截止时间带时区并保留未修改的秒数", () => {
  assert.deepEqual(validityPayload("hours", "3", ""), { duration_hours: 3 });
  assert.deepEqual(validityPayload("days", "2", ""), { duration_hours: 48 });
  for (const invalid of ["", "0", "-1", "1.25", "abc"]) {
    assert.throws(() => validityPayload("days", invalid, ""));
  }
  const original = "2030-02-03T12:15:39+08:00";
  const input = localDeadline(original);
  assert.deepEqual(validityPayload("deadline", "", input, original, 0), { expires_at: original });
  assert.deepEqual(validityPayload("deadline", "", input, undefined, 0), { expires_at: "2030-02-03T04:15:00.000Z" });
  assert.throws(() => validityPayload("deadline", "", "", undefined, 0));
  assert.throws(() => validityPayload("deadline", "", input, original, Date.parse(original)));
  assert.equal(remainingTime(86400000 + 60000), "剩余 1 天 1 分钟");
  assert.equal(remainingTime(1500), "剩余 2 秒");
  assert.equal(remainingTime(0), "已到期");
});

test("复制备用项保留独立参数，临时项到期或停用后恢复常驻继承", () => {
  const temporary = { provider: "t", model: "gpt-test", context_window_tokens: 160000,
    reasoning_effort: "high", expires_at: "2099-03-04T01:00:00Z" };
  const copy = copySelection(temporary);
  assert.equal(copy.reasoning_effort, "high");
  assert.equal("expires_at" in copy, false);
  copy.model = "different";
  assert.equal(temporary.model, "gpt-test");
  const doc = {
    runtime: { temporary_model: temporary, default_model: { provider: "p", context_window_tokens: 220000 } },
    model_providers: { p: { context_window_tokens: 300000 }, t: { enabled: true } },
  } as unknown as ConfigDocument;
  assert.equal(activeTemporaryModel(doc, Date.parse(temporary.expires_at)), undefined);
  assert.equal(globalContextWindow(doc).tokens, 160000);
  assert.equal(inheritedAgentWindow(doc, { model_provider: "p" }).tokens, 300000);
  doc.model_providers.t.enabled = false;
  assert.equal(globalContextWindow(doc).tokens, 220000);
});
