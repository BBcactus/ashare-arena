---
title: 外盘行情能力落地报告（item 133）
aliases: [Overseas Quotes Report 2026-11-24, item 133 报告]
status: draft
updated: 2026-11-24
tags: [doc/audit, domain/marketdata, domain/agent]
code_anchor: [backend/app/marketdata/application/get_overseas.py, backend/app/marketdata/api/routes.py, backend/app/agent/api/mcp_server.py, backend/app/marketdata/infrastructure/sync_repository.py, backend/app/marketdata/application/sync_extras.py, docs/mcp-tools.md]
---

# item 133：外盘行情（REST `GET /market/overseas` + MCP `overseas_get`）

> 未提交、未推送、未开 PR。工作区 `overseas_tool`（`BBcactus/overseas_tool`，基于 `136a8fb`）。
> **可以合并了吗**：门禁与真库验证都跑过，见 §1 与 §7；两条红是已知时钟耦合，与本片无关。

## 0. 一句话

外盘日线现在有正式的读接口：`GET /api/v1/market/overseas` 与 MCP `overseas_get`，只读 `overseas_kline`，
`pct_chg` 是 ratio 且用 `close/prev_close` 现算，带 `as_of(+08:00)` / `is_final` / `stale` / `synced_at`，
缺标的给 `null` 行 + `gap`，不现场打东财、不拿快讯数字充行情。

## 1. 结论摘要

1. **补的是读路径，不是采集**：`overseas_kline` 一直在写（16:20 `overseas` 任务），本片零迁移、零新表、零新同步任务。
2. **`change_pct` 必须现算**：库里历史导入行是百分数、实时行是比例（差 100 倍）。新用例一律 `close/prev_close-1`，不信库里的列——这是 agent 之前把 +2% 读成 200% 的同类陷阱。
3. **补了一个标的**：任务要求的核心默认组含「英国富时100」，而 `OVERSEAS_SECIDS` 原来没有它。实测 `100.FTSE` 有效，已加入配置（10 个标的）并真同步了 520 根。**VIX 拿不到**：东财 kline 端点对 `100.VIX` / `100.VIX00Y` / `101.VIX` 一律 `rc=100 / data=null`，所以不配置、默认组不给（工具描述同步写明）。
4. **`is_final` 是「该交易日是否已收盘」**，按各市场冬令时收盘换算北京时间判定；未定格时 `as_of` 取该根 `ingested_at`，不拿「收盘时刻」冒充已发生的时点。
5. **`stale` 容 1 个工作日**：日经 11-23 勤劳感谢日休市、最新仍 11-20，不误报；落后 ≥2 个工作日的标的才会 `stale=true` 并在 gaps 里点名。
6. **从未同步过的标的**：返回该标的**字段全 `null` 的行**（`stale=true`）+ `fact.gaps` 文案「overseas_kline 无记录（从未同步或同步失败）｜下一步：等 16:20 的 overseas 同步任务，或查 task_run 的失败原因」；若请求的所有标的都没数据，`gap` 也提到信封层。**不 500、不造数、不现场回源**。

## 2. 改了哪些文件

| 文件 | 改动 |
|---|---|
| `backend/app/marketdata/application/get_overseas.py` | **新增**用例 `GetOverseas`（别名解析、count 1–60、ratio 现算、`is_final`/`stale`/`synced_at`、缺数据 null+gaps） |
| `backend/app/marketdata/infrastructure/sync_repository.py` | 新增 `overseas_bars(secids, *, count)`：`row_number() over (partition by secid order by us_date desc)` 取每标的最近 `count+1` 根 |
| `backend/app/marketdata/infrastructure/container.py` | 装配 `self.get_overseas = GetOverseas(market_repo_scope)` |
| `backend/app/marketdata/api/routes.py` | 新增 `GET /overseas`（`OverseasCountQuery = Query(ge=1, le=60)`） |
| `backend/app/agent/api/mcp_server.py` | 新增 `overseas_get` + `DEFAULT_OVERSEAS` + `_overseas_summary`；server description 67→68 工具 |
| `backend/app/agent/listener/prompt.py` | 读工具列表加 `overseas_get` |
| `backend/app/identity/application/skill_package.py` | tools-market 路由文案与代表工具（`_TOOL_REF_PLAN` 从 docs 现切，自动带上新工具）；docstring 67→68 |
| `backend/app/marketdata/application/sync_extras.py` / `board_history.py` | 配置加 `100.FTSE`（`OVERSEAS_SECIDS` / `OVERSEAS_LABELS`） |
| `docs/mcp-tools.md` / `docs/api-reference.md` / `docs/changelog.md` | 工具清单 #24 插入 + 编号顺延 25–68、计数 68；REST 行；落地日志 |
| `backend/tests/test_overseas_contract.py` | **新增** 16 条契约测试 |
| `backend/tests/test_mcp_tools_inventory.py` / `test_query_param_contract.py` | 计数 68 + 新工具 REST 映射；`RATIO_ENDPOINTS` 加 `/market/overseas` |

顺带把「9 条外盘」的旧描述改成 10 条：`search.py`、`sync_runner.py`、`system/domain/datasource.py`、`system/domain/data_health.py`、`scripts/sync_marketdata.py`。

## 3. 真库现状（`overseas_kline`，2026-11-24 01:12 北京时间）

| secid | 名称 | 行数 | 首日 | 最新交易日 | 最近同步 |
|---|---|---|---|---|---|
| 100.DJIA | 道琼斯 | 541 | 2024-09-27 | 2026-11-23 | 2026-11-24 01:12:14 |
| 100.NDX | 纳指100 | 541 | 2024-09-27 | 2026-11-23 | 同上 |
| 100.SPX | 标普500 | 541 | 2024-09-27 | 2026-11-23 | 同上 |
| 100.HSI | 恒生指数 | 541 | 2024-09-11 | 2026-11-23 | 同上 |
| 100.N225 | 日经225 | 540 | 2024-09-02 | **2026-11-20** | 同上 |
| 100.KS11 | 韩国综合 | 541 | 2024-08-29 | 2026-11-23 | 同上 |
| 100.GDAXI | 德国DAX | 541 | 2024-10-04 | 2026-11-23 | 同上 |
| 100.FTSE | 英国富时100 | **520（本片新增）** | 2024-11-04 | 2026-11-23 | 同上 |
| 100.UDI | 美元指数 | 541 | 2024-10-28 | 2026-11-23 | 同上 |
| 101.GC00Y | COMEX黄金 | 541 | 2024-10-18 | 2026-11-23 | 同上 |

同步方式：`python -m scripts.sync_marketdata --what overseas`（现成任务，本片未新增），实测
`{"written": {"100.DJIA": 520, …, "100.FTSE": 520, "100.UDI": 520, "101.GC00Y": 520}, "gaps": []}`。

> 数据本身值得留意（不是本片的 bug）：上游 11-18→11-20 是**全球风险资产同跌**（道指 -1.9%、纳指 -5.3%、标普 -3.7%、日经 -5.1%、DAX -2.6%、恒指 -3.8%），11-23 又同步反弹（纳指 +6.7%）。十个标的同向、量级一致，说明是行情而不是解析错位。
> 另：`100.N225` 停在 11-20 是日本 11-23 勤劳感谢日休市，`stale` 判定留了 1 个工作日容差，未误报。

## 4. 实际接口输出（真库）

> 说明：**8700 端口当前被主 checkout 的旧进程占着**（`netstat` PID 17988，那台跑的是没有本片代码的构建），`curl` 它会 404。所以下面是把**本 worktree 的真 app** 用 `httpx.ASGITransport` 直接打（同一条「路由 → 用例 → 仓储 → Postgres → JSONResponse」链路，不起第二个端口），响应体原样保存。

`GET /api/v1/market/overseas?count=1` → **200**，`data.fact.items[]` 两例（10 个标的全在，这里摘 4 个）：

```json
{"symbol": "100.DJIA", "name": "道琼斯", "trade_date": "2026-11-23", "close": 49626.87,
 "pct_chg": 0.030729, "prev_close": 48147.33,
 "as_of": "2026-11-24T01:12:14.626774+08:00", "is_final": false, "stale": false,
 "synced_at": "2026-11-24T01:12:14.626774+08:00", "source": "overseas_kline"}

{"symbol": "100.HSI", "name": "恒生指数", "trade_date": "2026-11-23", "close": 22383.74,
 "pct_chg": -0.001207, "prev_close": 22410.8,
 "as_of": "2026-11-23T16:00:00+08:00", "is_final": true, "stale": false, ...}

{"symbol": "100.N225", "name": "日经225", "trade_date": "2026-11-20", "close": 56436.65,
 "pct_chg": -0.050595, "prev_close": 59444.21,
 "as_of": "2026-11-20T14:00:00+08:00", "is_final": true, "stale": false, ...}

{"symbol": "100.FTSE", "name": "英国富时100", "trade_date": "2026-11-23", "close": 10480.82,
 "pct_chg": 0.012998, "prev_close": 10346.34,
 "as_of": "2026-11-24T00:30:00+08:00", "is_final": true, "stale": false, ...}
```

`data.evidence`：

```
overseas_kline（东财日线，16:20 同步）；pct_chg 用 close/prev_close 现算（库里 change_pct 历史行是百分数，不直接下发）；
is_final 按各市场收盘时刻（恒指 16:00 / 日经 14:00 / 韩股 14:30 / 德英次日 00:30 / 美股次日 05:00，北京时间）判定
```

`count=2` 会给出链式 `prev_close`（`100.NDX` 11-23 `prev_close=22617.73`、11-20 `prev_close=23879.2`、`pct_chg=-0.052827`、`as_of=2026-11-21T05:00:00+08:00`）。

`GET /api/v1/market/overseas?symbols=100.DJIA,100.BOGUS` → **200**：

```json
{"symbol": "100.BOGUS", "name": "100.BOGUS", "trade_date": null, "close": null, "pct_chg": null,
 "prev_close": null, "as_of": null, "is_final": false, "stale": true, "synced_at": null, "source": null}
```
```json
"gaps": ["100.BOGUS: overseas_kline 无记录（从未同步或同步失败）｜下一步：等 16:20 的 overseas 同步任务，或查 task_run 的失败原因"]
```

`GET /api/v1/market/overseas?symbols=FOO` → **422** `invalid_argument`：「无法识别的外盘代码：FOO（示例：100.NDX / HSI / IXIC / 道指；不带 symbols 取全部已配置指数）」。

## 5. MCP 工具实际返回 JSON

`overseas_get()`（默认核心一组，7 个；`fact.summary` 是给 agent 直接引用的一句话）：

```json
{"fact": {"count": 1, "items": [ …7 条，字段同 REST… ],
  "gaps": [],
  "summary": "外盘（最新日线，含未收盘）：道琼斯 +3.07%、纳指100 +6.71%、标普500 +4.88%、恒生指数 -0.12%、日经225 -5.06%、德国DAX +2.26%、英国富时100 +1.30%"},
 "gap": null, "evidence": "…（同 REST）…", "as_of": "2026-11-24T01:12:14.626774+08:00"}
```

`overseas_get(symbols="HSI,ixic")` → 只回 2 条（`100.HSI` 先、`100.NDX` 后），summary 同步收窄为「恒生指数 -0.12%、纳指100 +6.71%」。

`overseas_get(symbols="100.BOGUS")` → `fact.items` 一条全 `null` + `fact.summary="外盘（收盘）：100.BOGUS 无数据"`，且**信封 `gap` 也给了同一句**（全部标的都没数据时不装作成功）。

工具描述（写进 MCP 的 prompt，已断言在测试里）：

```
外盘指数**日线/收盘级**行情：道指/纳指100/标普500/恒生/日经225/德国DAX/英国富时100。何时用：盘前看隔夜外盘方向、给情绪定调；
**不要**拿外盘点位替代 A 股的两个 gate（竞价强度、A 股指数点位），也不要指望它给盘中实时点位——这是读库的日线，不是分时。
参数：symbols 逗号分隔（`100.NDX` / `HSI` / `IXIC` / `道指` 都认），缺省返回核心一组。
返回：fact.items[]（symbol/name/trade_date/close/pct_chg/prev_close/as_of/is_final/stale/synced_at/source）+ fact.summary 一句话摘要。
**pct_chg 是 ratio：0.0203 = +2.03%，不要再乘 100**。is_final=false 表示该交易日还没收盘（值截至 as_of 的采集时刻）；
stale=true 表示同步落后，别当当日行情用。失败：fact.gaps 说明哪个标的没同步过、什么时候同步，不是接口错误。
```

## 6. 工具清单改了四处

1. `backend/app/agent/api/mcp_server.py` —— 注册 `overseas_get`（行情组 13→14，server description 67→68 工具）。
2. `backend/app/agent/listener/prompt.py` —— 读工具列表加 `overseas_get`。
3. `backend/app/identity/application/skill_package.py` —— `TOOL_REF_ROUTES` 的 tools-market「什么时候读」加「盘前看隔夜外盘只作方向参考，不用它定价 A 股」、代表工具加 `overseas_get`；`tools-market.md` 正文由 `_TOOL_REF_PLAN` 从 `docs/mcp-tools.md`「三、行情类」构建期现切，所以文档一改，技能包自动带上。
4. `docs/mcp-tools.md`（#24 插入、原 #24–67 顺延为 #25–68、§八计数 67→68、参数边界补 4 条）+ `docs/api-reference.md`（REST 行）。

## 7. 门禁

```
cd backend && python -m pytest -q      → 1962 passed, 2 failed, 1 warning (36.80s)
cd backend && python -m ruff check app tests → All checks passed
cd backend && python -m alembic heads  → 20261212_account_equity_daily (head)   # 单头，无迁移
python scripts/check_docs.py           → 0 error(s), 0 warning(s)
```

两条红是任务里点名的时钟耦合用例，与 `overseas_get` 无关：`test_db_first_read_path[get_sector_flow]`、`test_seal_snapshot_slot::test_slot_written_even_when_clock_is_far_past`。
本轮先跑过 21 skipped 的一遍（worktree 缺 `.env`，需要真库的契约用例被 skip），补上 `.env` 后 1962 passed、0 skipped —— 也就是说真库契约用例（含新增的 `RATIO_ENDPOINTS` 行）**真的跑过了**。

## 8. 已知风险 / 留给后续

1. **夏令时**：`is_final` 用当地冬令时收盘换算（全年较晚的那个），夏令时期间会晚判 1 小时——方向是「宁可晚说不定格」，不影响数值。
2. **一天只同步一次**：16:20 之后才有当日外盘数据；盘中要方向只能拿前一交易日（`as_of`/`is_final`/`stale` 会说明），工具描述已写明「不保证盘中实时」。要做盘中外盘得另起分时采集，属新片。
3. **无 VIX**：东财 kline 端点不提供，若以后要恐慌指数，得换数据源（如新浪 `hf_VIX`），不在本片。
4. **`docs/api-reference.md:190`** 有一条「日期参数统一用 `?date`」与同文件 §29「双名兼容」的旧矛盾，与本片无关，未动。

## 9. 验证脚本与临时文件

真库抓包用的是一次性脚本（已删除）：装配 `MarketDataContainer` → `httpx.ASGITransport(app)` 打 REST；
MCP 侧把 `mcp_server._request` 指向同一 ASGI 客户端（真实链路，只是不绕 HTTP 端口）。
