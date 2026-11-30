import assert from "node:assert/strict";
import test from "node:test";

import { recommendedPromptPresetKey, withOptionalPromptText } from "./admin-contest-prompts.ts";

test("赛期推荐只高亮相近时长模板", () => {
  assert.equal(recommendedPromptPresetKey("sprint_30"), "1m");
  assert.equal(recommendedPromptPresetKey("season_90"), "1q");
  assert.equal(recommendedPromptPresetKey("half_180"), "1q");
  assert.equal(recommendedPromptPresetKey("annual_365"), "1q");
});

test("创建 payload 仅在提示词非空时携带原文", () => {
  const base = { name: "测试", start_date: "2026-11-30", duration: "season_90" as const };
  assert.deepEqual(withOptionalPromptText(base, "  "), base);
  assert.deepEqual(withOptionalPromptText(base, "  自定义规则  "), {
    ...base,
    prompt_text: "  自定义规则  ",
  });
});
