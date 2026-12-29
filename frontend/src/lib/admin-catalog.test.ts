/**
 * 后台统一检索目录：owner 能按 key / 中文名 / 说明 / 端点名称找到配置项与数据接口，
 * 权限（superAdminOnly 与调用方是否传入数据）不得被搜索绕过。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  buildAdminCatalog,
  filterConfigEntries,
  filterDatasourceItems,
  matchesTokens,
  searchAdminCatalog,
  tokenizeQuery,
  type CatalogNavItem,
} from "./admin-catalog.ts";
import { CONFIG_LABELS } from "./config-labels.ts";
import type { AdminConfigEntry, AdminDatasourceItem } from "./admin-api";

function configEntry(
  overrides: Partial<AdminConfigEntry> = {}
): AdminConfigEntry {
  return {
    key: "risk.kill_switch",
    scope: "global",
    value: false,
    value_type: "bool",
    description: null,
    group: "risk",
    editable: true,
    readonly_reason: null,
    updated_by: "admin",
    updated_at: "2026-12-20T10:00:00+08:00",
    ...overrides,
  };
}

function datasourceItem(
  overrides: Partial<AdminDatasourceItem> = {}
): AdminDatasourceItem {
  return {
    id: "auction_process",
    source: "sina",
    source_label: "新浪",
    kind: "竞价过程帧（09:15–09:25）",
    description:
      "逐帧虚拟匹配价/量 + 五档，落 auction_frame 与 09:25 定盘快照 auction_daily 分工",
    url: null,
    schedule: "interval",
    schedule_label: "间隔",
    weekly: false,
    at: null,
    job_names: ["auction-process"],
    stored: {},
    effective: { enabled: false, interval_seconds: 20 },
    defaults: { enabled: false, interval_seconds: 20 },
    editable: ["enabled", "interval_seconds"],
    limits: {},
    config_keys: { enabled: "collection.auction_process.enabled" },
    note: "09:15–09:25 竞价过程逐帧采集，只交易时段；默认关，在「数据接口」页打开即时生效，不需要改 env / 重启",
    health: {
      state: "never",
      job: null,
      jobs: ["auction-process"],
      started_at: null,
      finished_at: null,
      duration_ms: null,
      result: null,
      error: null,
      last_success_at: null,
    },
    ...overrides,
  };
}

const NAV: CatalogNavItem[] = [
  {
    to: "/admin",
    label: "运行总览",
    group: "概览",
    description: "系统健康、当前身份、比赛与会话概况。",
  },
  {
    to: "/admin/datasources",
    label: "数据接口",
    group: "平台",
    description: "采集端点开关（含竞价过程帧 auction_process）、抓取频率、降级链与健康看板；打开即时生效。",
    keywords: ["竞价开关", "采集开关"],
  },
  {
    to: "/admin/config",
    label: "配置中心",
    group: "平台",
    description: "可调参数与限额：热更新、变更留痕与回滚；可按名称 / key / 说明搜索。",
  },
  {
    to: "/admin/admins",
    label: "管理员账号",
    group: "系统",
    description: "管理员与角色管理，仅 super_admin 可见。",
    superAdminOnly: true,
  },
];

test("分词把全角空格当分隔并转小写，多词按 AND 匹配", () => {
  assert.deepEqual(tokenizeQuery("  竞价　Auction_Process "), [
    "竞价",
    "auction_process",
  ]);
  assert.deepEqual(tokenizeQuery("   "), []);
  assert.equal(matchesTokens("竞价过程帧 auction_process", ["竞价", "auction"]), true);
  assert.equal(matchesTokens("竞价过程帧", ["竞价", "开关"]), false);
});

test("配置项搜索命中 key、中文名、说明、分组与通用配置词", () => {
  const entries = [
    configEntry({ key: "risk.kill_switch", group: "risk" }),
    configEntry({
      key: "risk.default.max_position_pct",
      value: 0.2,
      value_type: "float",
      group: "risk",
    }),
    configEntry({ key: "agent.allow_web", value: true, group: "agent" }),
  ];
  const byKey = filterConfigEntries(entries, "KILL_SWITCH", CONFIG_LABELS);
  assert.deepEqual(byKey.map((entry) => entry.key), ["risk.kill_switch"]);
  const byName = filterConfigEntries(entries, "紧急停止", CONFIG_LABELS);
  assert.deepEqual(byName.map((entry) => entry.key), ["risk.kill_switch"]);
  const byDescription = filterConfigEntries(entries, "单只股票", CONFIG_LABELS);
  assert.deepEqual(byDescription.map((entry) => entry.key), [
    "risk.default.max_position_pct",
  ]);
  const byGroup = filterConfigEntries(entries, "Agent 设置", CONFIG_LABELS, {
    agent: "Agent 设置",
    risk: "风控设置",
  });
  assert.deepEqual(byGroup.map((entry) => entry.key), ["agent.allow_web"]);
  // 通用词让「配置项」也能搜到；空查询原样返回。
  assert.equal(filterConfigEntries(entries, "配置项", CONFIG_LABELS).length, 3);
  assert.equal(filterConfigEntries(entries, "", CONFIG_LABELS).length, 3);
  // 多词必须同时命中。
  assert.deepEqual(
    filterConfigEntries(entries, "风控 单只", CONFIG_LABELS, {
      risk: "风控设置",
    }).map((entry) => entry.key),
    ["risk.default.max_position_pct"]
  );
});

test("数据接口搜索按端点 id / 名称 / 说明 / 状态命中，竞价开关可被找到", () => {
  const auction = datasourceItem();
  const quote = datasourceItem({
    id: "quote_snapshot",
    source: "eastmoney",
    source_label: "东财",
    kind: "个股实时快照",
    description: "五档盘口与逐笔成交",
    effective: { enabled: true, interval_seconds: 5 },
    defaults: { enabled: true, interval_seconds: 5 },
    config_keys: { enabled: "collection.quote_snapshot.enabled" },
    note: null,
    job_names: ["quote-snapshot"],
  });
  const items = [auction, quote];
  assert.deepEqual(
    filterDatasourceItems(items, "竞价").map((item) => item.id),
    ["auction_process"]
  );
  assert.deepEqual(
    filterDatasourceItems(items, "AUCTION_PROCESS").map((item) => item.id),
    ["auction_process"]
  );
  assert.deepEqual(
    filterDatasourceItems(items, "默认关").map((item) => item.id),
    ["auction_process"]
  );
  assert.deepEqual(
    filterDatasourceItems(items, "五档盘口").map((item) => item.id),
    ["quote_snapshot"]
  );
  // 多词 AND：竞价 + 采集开关 命中 auction；不命中另一个端点。
  assert.deepEqual(
    filterDatasourceItems(items, "竞价 采集开关").map((item) => item.id),
    ["auction_process"]
  );
  assert.equal(filterDatasourceItems(items, "").length, 2);
});

test("统一目录按权限过滤 superAdminOnly，配置项按 key 去重，直达链接带定位参数", () => {
  const entries = [
    configEntry({ key: "risk.kill_switch", group: "risk" }),
    configEntry({ key: "risk.kill_switch", group: "risk", scope: "role" }),
    configEntry({ key: "agent.allow_web", value: true, group: "agent" }),
  ];
  const normal = buildAdminCatalog({
    nav: NAV,
    superAdmin: false,
    configLabels: CONFIG_LABELS,
    configEntries: entries,
    datasources: [datasourceItem()],
  });
  assert.equal(
    normal.some((hit) => hit.to === "/admin/admins"),
    false,
    "非超管不能搜出仅超管页面"
  );
  assert.equal(
    normal.filter((hit) => hit.group === "配置项").length,
    2,
    "同一 key 多作用域在目录里只出现一次"
  );
  const auctionHit = normal.find((hit) => hit.id === "datasource:auction_process");
  assert.ok(auctionHit);
  assert.equal(auctionHit.to, "/admin/datasources?focus=auction_process");
  assert.match(auctionHit.subtitle, /auction_process/);
  assert.match(auctionHit.subtitle, /已暂停/);
  assert.match(auctionHit.subtitle, /默认关/);
  const killHit = normal.find((hit) => hit.id === "config:risk.kill_switch");
  assert.ok(killHit);
  assert.equal(killHit.title, "紧急停止开关");
  assert.equal(
    killHit.to,
    "/admin/config?q=risk.kill_switch&focus=risk.kill_switch"
  );

  const admin = buildAdminCatalog({
    nav: NAV,
    superAdmin: true,
    configLabels: CONFIG_LABELS,
    configEntries: [],
    datasources: [],
  });
  assert.equal(
    admin.some((hit) => hit.to === "/admin/admins"),
    true,
    "超管仍能看到管理员账号页面"
  );
  // 无权限时不传数据 → 没有配置项/数据接口条目。
  assert.equal(admin.some((hit) => hit.group === "配置项"), false);
  assert.equal(admin.some((hit) => hit.group === "数据接口"), false);
});

test("目录检索：空查询返回全部，标题命中优先，按名称找竞价返回数据接口页面与端点", () => {
  const catalog = buildAdminCatalog({
    nav: NAV,
    superAdmin: false,
    configLabels: CONFIG_LABELS,
    configEntries: [configEntry({ key: "risk.kill_switch", group: "risk" })],
    datasources: [datasourceItem()],
  });
  assert.equal(searchAdminCatalog(catalog, "").length, catalog.length);
  const hits = searchAdminCatalog(catalog, "竞价");
  assert.ok(hits.some((hit) => hit.to === "/admin/datasources"));
  assert.ok(hits.some((hit) => hit.to === "/admin/datasources?focus=auction_process"));
  // 标题命中（竞价过程帧 / 数据接口? 数据接口标题不含竞价）排在仅说明命中的前面。
  const first = hits[0];
  assert.ok(
    first.title.includes("竞价") || first.title.includes("数据接口"),
    `首个命中应直接相关，实际：${first.title}`
  );
  const configHits = searchAdminCatalog(catalog, "紧急停止");
  assert.equal(configHits[0]?.id, "config:risk.kill_switch");
  // 空白查询等价于空查询。
  assert.equal(searchAdminCatalog(catalog, "   ").length, catalog.length);
});
