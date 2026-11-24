/**
 * `sector-flow.ts` 的零依赖单测（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && node --test src/lib/sector-flow.test.ts`
 * 这些函数决定「页面上这个资金数字是谁算的」，判错就会把上游日频值当成本地实时值展示，
 * 所以逐条钉住：来源判定、时点取哪个字段、行标记、缺失原因。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type { SectorFlowFact, SectorFlowItem } from "@/lib/types";
import {
  isUpstreamValueRow,
  localCoverageNote,
  localGapLabel,
  reconcileNote,
  rowFlowRatio,
  rowValueHint,
  sectorFlowOrigin,
  sectorFlowStamp,
  sectorFlowStampTitle,
} from "./sector-flow.ts";

function item(over: Partial<SectorFlowItem> = {}): SectorFlowItem {
  return {
    sector_code: "BK1201",
    sector_name: "电子",
    net_inflow: "6530051072.0",
    change_pct: "0.0112",
    amount: "428102496873.0",
    flow_missing: false,
    flow_trade_date: null,
    level: { net_inflow_pct: "0.0153" },
    as_of: "2026-11-24T14:35:00+08:00",
    ingested_at: "2026-11-24T14:35:00+08:00",
    source: "eastmoney",
    ...over,
  };
}

function localFact(over: Partial<SectorFlowFact> = {}): SectorFlowFact {
  return {
    kind: "industry",
    trade_date: null,
    count: 496,
    missing_count: 0,
    sectors: [],
    source: "local",
    local: {
      as_of: "2026-11-24T14:35:12+08:00",
      trade_date: "2026-11-24",
      boards: 996,
      derived_boards: 979,
      requested_codes: 5570,
      received_codes: 5570,
      stale_codes: 0,
    },
    ...over,
  };
}

function upstreamFact(over: Partial<SectorFlowFact> = {}): SectorFlowFact {
  return {
    kind: "industry",
    trade_date: "2026-11-23",
    count: 496,
    sectors: [],
    data_source: "db",
    source: "upstream",
    ...over,
  };
}

test("sectorFlowOrigin：只认后端 source，upstream 再按 trade_date 分实时/日频", () => {
  assert.equal(sectorFlowOrigin(localFact()), "local");
  assert.equal(sectorFlowOrigin(upstreamFact()), "upstream_day");
  // 老后端（item 170 之前）：没有 source、没有 trade_date，盘中直连东财
  assert.equal(
    sectorFlowOrigin({
      kind: "industry",
      trade_date: null,
      count: 496,
      sectors: [],
    }),
    "upstream_live",
  );
  // source 缺失但 trade_date 有值：仍然是上游日频，不能当本地
  assert.equal(
    sectorFlowOrigin({ count: 0, sectors: [], trade_date: "2026-11-23" }),
    "upstream_day",
  );
  assert.equal(sectorFlowOrigin(null), "upstream_live");
});

test("sectorFlowStamp：本地取快照时点、日频取 trade_date、实时取 envelope as_of", () => {
  const local = sectorFlowStamp(localFact(), "2026-11-24T14:52:00+08:00");
  assert.deepEqual(local, {
    origin: "local",
    label: "本地实时",
    clockIso: "2026-11-24T14:35:12+08:00",
    day: null,
  });

  const day = sectorFlowStamp(upstreamFact(), "2026-11-24T16:02:00+08:00");
  assert.deepEqual(day, {
    origin: "upstream_day",
    label: "上游",
    clockIso: null,
    day: "2026-11-23",
  });

  const live = sectorFlowStamp(
    { count: 0, sectors: [], trade_date: null },
    "2026-11-24T14:43:17+08:00",
  );
  assert.deepEqual(live, {
    origin: "upstream_live",
    label: "上游实时",
    clockIso: "2026-11-24T14:43:17+08:00",
    day: null,
  });

  assert.equal(sectorFlowStamp(null), null);
});

test("sectorFlowStampTitle：本地要说清成分股覆盖，不编造", () => {
  assert.match(String(sectorFlowStampTitle(localFact())), /5570\/5570/);
  assert.match(
    String(
      sectorFlowStampTitle(
        localFact({
          local: { as_of: null, requested_codes: 5570, received_codes: 5500, stale_codes: 12 },
        }),
      ),
    ),
    /5500\/5570 只，12 只沿用上一拍/,
  );
  assert.equal(sectorFlowStampTitle(localFact({ local: null })), "本地计算：盘中按成分股资金流聚合");
  assert.match(String(sectorFlowStampTitle(upstreamFact())), /15:40/);
});

test("localCoverageNote：只有本地口径才给覆盖行，且用的是全市场口径", () => {
  assert.equal(localCoverageNote(localFact()), "本地计算 979/996 个板块");
  assert.equal(localCoverageNote(localFact({ local: null })), "本地计算");
  assert.equal(localCoverageNote(upstreamFact()), null);
  assert.equal(localCoverageNote(null), null);
});

test("reconcileNote：收盘后才有对拍，数字直接取 mismatched", () => {
  assert.equal(
    reconcileNote(
      upstreamFact({
        reconcile: {
          trade_date: "2026-11-23",
          compared: 979,
          mismatched: 2,
          kinds: {},
        },
      }),
    ),
    "与上游对拍：误差 >5% 的板块 2 个",
  );
  assert.equal(reconcileNote(upstreamFact()), null);
  // 盘中本地口径没有对拍留档，不能编一行「0 个」
  assert.equal(reconcileNote(localFact()), null);
});

test("isUpstreamValueRow：只有本地口径下没算出来的行才标上游", () => {
  const notDerived = item({
    level: { flow_derived: false, local_gap: "sector_flow.dynamic_members" },
  });
  assert.equal(isUpstreamValueRow(notDerived, localFact()), true);
  assert.equal(isUpstreamValueRow(item({ level: { flow_derived: true } }), localFact()), false);
  // 上游口径整页都是上游值，逐行标是噪音
  assert.equal(isUpstreamValueRow(notDerived, upstreamFact()), false);
  // 老后端没有 flow_derived 字段：不标（页头已经写了上游）
  assert.equal(isUpstreamValueRow(item(), { count: 0, sectors: [] }), false);
});

test("rowValueHint：缺数据不当 0，上游值给出原因", () => {
  assert.equal(
    rowValueHint(item({ net_inflow: null, flow_missing: true }), localFact()),
    "无资金流数据（上游没给这一行），不是 0",
  );
  assert.equal(
    rowValueHint(
      item({ level: { flow_derived: false, local_gap: "sector_flow.no_members" } }),
      localFact(),
    ),
    "上游值：无成分股（申万板块）",
  );
  assert.equal(
    rowValueHint(item({ level: { flow_derived: false } }), localFact()),
    "上游值：本地未算出",
  );
  assert.equal(rowValueHint(item({ level: { flow_derived: true } }), localFact()), null);
  assert.equal(rowValueHint(item(), upstreamFact()), null);
});

test("localGapLabel：已知码翻人话，未知码原样留给日志对照", () => {
  assert.equal(localGapLabel("sector_flow.no_members"), "无成分股（申万板块）");
  assert.equal(localGapLabel("sector_flow.member_flow_partial"), "成分股资金流覆盖不足");
  assert.equal(localGapLabel("sector_flow.something_new"), "sector_flow.something_new");
  assert.equal(localGapLabel(null), null);
});

test("rowFlowRatio：本地行看 net_flow_ratio，上游行看 net_inflow_pct，都不篡改成 0", () => {
  assert.equal(
    rowFlowRatio(item({ level: { flow_derived: true, net_flow_ratio: "0.0125", net_inflow_pct: "0.0153" } })),
    "0.0125",
  );
  assert.equal(rowFlowRatio(item()), "0.0153");
  assert.equal(rowFlowRatio(item({ level: {} })), null);
  assert.equal(rowFlowRatio(item({ level: { net_flow_ratio: null, net_inflow_pct: "0.02" } })), "0.02");
});
