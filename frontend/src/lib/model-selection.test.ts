/** 模型选择展示纯函数：分组保留 provider、当前/下一轮状态不混淆、未知不冒充。 */
import assert from "node:assert/strict";
import test from "node:test";

import type { ModelChoice, ModelSelectionResult } from "./agent-types.ts";
import {
  canRefreshModelCatalog,
  modelChoiceNote,
  modelPickerLabel,
  modelRefreshLabel,
  modelSections,
  modelSourceNote,
} from "./model-selection.ts";

const FLASH: ModelChoice = {
  value: '["deepseek-official","deepseek-v4-flash"]',
  name: "DeepSeek V4 Flash",
  description: "fast",
  advertised: true,
};
const PRO: ModelChoice = {
  value: '["deepseek-official","deepseek-v4-pro"]',
  name: "DeepSeek V4 Pro",
  advertised: true,
};
const CUSTOM: ModelChoice = {
  value: '["custom-gateway","my-custom-model"]',
  name: "My Custom Model",
  advertised: true,
};

function view(patch: Partial<ModelSelectionResult> = {}): ModelSelectionResult {
  return {
    source: "acp_config_options",
    supported: true,
    status: "supported",
    reason: "",
    selected_value: null,
    selected: null,
    observed_current: FLASH,
    effective: FLASH,
    pending: false,
    selection_valid: true,
    groups: [
      { group: "deepseek-official", name: "DeepSeek", options: [FLASH, PRO] },
      { group: "custom-gateway", name: "Custom Gateway", options: [CUSTOM] },
    ],
    models: [FLASH, PRO, CUSTOM],
    observed_at: 1700000000,
    observed_transport: "acp",
    observed_cli: "dsh",
    observed_source: "turn_session",
    preflight_supported: false,
    refresh_pending: false,
    refresh_requested_at: null,
    ...patch,
  };
}

test("modelSections 保留 provider 分组，不重复平铺项，平铺残留补无标题组", () => {
  const sections = modelSections(view());
  assert.deepEqual(
    sections.map((s) => [s.key, s.title, s.options.map((o) => o.name)]),
    [
      ["group:deepseek-official", "DeepSeek", ["DeepSeek V4 Flash", "DeepSeek V4 Pro"]],
      ["group:custom-gateway", "Custom Gateway", ["My Custom Model"]],
    ],
  );
  const extra: ModelChoice = { value: "flat-only", name: "Flat" };
  const flat = modelSections(
    view({ models: [FLASH, PRO, CUSTOM, extra] }),
  );
  assert.equal(flat.length, 3);
  assert.deepEqual(flat[2], { key: "flat", title: "", options: [extra] });
  assert.deepEqual(modelSections(undefined), []);
});

test("modelPickerLabel 显示生效模型；未知/不支持/加载失败不冒充模型名", () => {
  assert.equal(modelPickerLabel(view()), "DeepSeek V4 Flash");
  assert.equal(
    modelPickerLabel(
      view({ selected: CUSTOM, selected_value: CUSTOM.value, effective: CUSTOM, pending: true }),
    ),
    "My Custom Model",
  );
  assert.equal(modelPickerLabel(undefined, true, false), "模型…");
  assert.equal(modelPickerLabel(undefined, false, true), "模型");
  assert.equal(modelPickerLabel(view({ status: "unknown", effective: null })), "模型未知");
  assert.equal(
    modelPickerLabel(view({ status: "unsupported", supported: false, effective: null })),
    "模型不可用",
  );
});

test("modelChoiceNote 区分已选待生效、运行中与失效", () => {
  const pending = view({
    selected_value: CUSTOM.value,
    selected: CUSTOM,
    effective: CUSTOM,
    pending: true,
  });
  assert.equal(modelChoiceNote(pending, CUSTOM), "下一轮生效");
  assert.equal(modelChoiceNote(pending, FLASH), "运行中");
  assert.equal(modelChoiceNote(pending, PRO), "");

  const live = view({
    selected_value: CUSTOM.value,
    selected: CUSTOM,
    observed_current: CUSTOM,
    effective: CUSTOM,
    pending: false,
  });
  assert.equal(modelChoiceNote(live, CUSTOM), "");
  assert.equal(modelChoiceNote(live, FLASH), "");

  const stale = view({
    selected_value: CUSTOM.value,
    selected: { ...CUSTOM, advertised: false },
    selection_valid: false,
    effective: CUSTOM,
    pending: true,
  });
  assert.equal(modelChoiceNote(stale, CUSTOM), "已失效");
  assert.equal(modelChoiceNote(stale, FLASH), "运行中");
});

test("modelSourceNote / canRefreshModelCatalog / modelRefreshLabel 区分来源与预检能力", () => {
  assert.equal(modelSourceNote(undefined), "");
  assert.equal(modelSourceNote(view({ observed_source: "" })), "");
  assert.equal(modelSourceNote(view({ observed_source: "turn_session" })), "对话握手");
  assert.equal(
    modelSourceNote(view({ observed_source: "preflight_session_options" })),
    "执行端预检",
  );

  // DSH 等不支持预检的执行端不给刷新入口；listener 上报能力位后才给。
  assert.equal(canRefreshModelCatalog(undefined), false);
  assert.equal(canRefreshModelCatalog(view()), false);
  assert.equal(
    canRefreshModelCatalog(
      view({ observed_source: "", preflight_supported: true, status: "unknown", supported: false }),
    ),
    true,
  );

  assert.equal(modelRefreshLabel(view()), "刷新");
  assert.equal(modelRefreshLabel(view(), true), "预检中");
  assert.equal(
    modelRefreshLabel(view({ preflight_supported: true, refresh_pending: true })),
    "预检中",
  );
});
