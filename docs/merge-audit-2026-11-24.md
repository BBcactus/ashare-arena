---
title: 合并丢改动审计（2026-11-24）
aliases: [Merge Audit, 合并审计, 丢改动审计]
status: living
updated: 2026-11-24
tags: [doc/log, domain/planning]
code_anchor: [backend/scripts/audit_merges.py]
---

# 合并丢改动审计（2026-11-24）

## 结论（先看这三行）

1. **68 个合并里，能确认的「合并把已交付改动顶掉」只有 1 起**：`e0223bb`（2026-11-24 01:19，合入 item 129）把 develop 上 **item 117（行情读路径 DB-first）** 与 **item 130（消息撤回）** 两整段 `docs/changelog.md` 顶掉；`535c538`（01:28，9 分钟后）已手工补回。**没有发现至今仍未补回的真丢失。**
2. 其余 **19 条候选全部是噪声**，集中在三类：同一片自己就改名/换口径（5 条）、合并后被后续切片正常改写（13 条）、append-only 段落改名被字面比对误判（1 条）。逐条理由见 §2。
3. **不适合做「每次合并必过」的硬门禁**：候选级误报 19/20（95%），合并级 10/11（91%）。可行的是「窄门禁 + 合并纪律 + 契约清单」三件套，见 §4。

任务背景里「item 129 的 changelog 段在 `e0223bb` 被吃掉」**不准确**：item 129 的段是 `535c538` 第一次写进去的（`7ea47f8`、`5a3b2c8` 都没有），真正被吃掉的是 117 和 130。见 §3。

## 1. 真丢：`e0223bb` 吃掉 item 117 与 item 130 两段

| 项 | 值 |
|---|---|
| 合并提交 | `e0223bbfc77b74c68986a6afe7427ed0517f7a86` merge: 合入 BBcactus/held_orders（item 129）到 develop |
| 时间 | 2026-11-24 01:19 |
| 父提交 | `da37fa47`（develop，第一父）/ `7ea47f8a`（feature） |
| merge-base | `b970de8`（27 分钟前的分支点） |
| 丢失内容 | `docs/changelog.md` 两个整段：`### ✅ 已落地：行情读路径改 DB-first + 定格后不回源（item 117）（2026-11-23）`、`### ✅ 已落地：消息撤回补齐到「owner 撤自己 agent 的消息 + 单聊」（item 130，2026-11-24）` |
| 机制 | feature 分支的 changelog 停在 `b970de8`；develop 在分支点之后新增了 117/130 两段。合并时 changelog 无冲突、直接取 feature 侧版本，develop 的两段被整体覆盖。 |
| 证据 | `git show da37fa47:docs/changelog.md \| grep -c item 117` = 1、`item 130` = 1；`7ea47f8` = 0/0；`e0223bb` = 0/0；`git diff da37fa47 e0223bb -- docs/changelog.md` = 3 insertions, 33 deletions。 |
| 是否补回 | **已补回**：`535c5384` 相对 `e0223bb` 在 changelog 上 +66 行，117/130/133/135/129 五段一起补上。 |
| 定位 | 丢在「第 1 个父对」——即该合并本身，不是后续某片吃掉的。 |

同类机制在本次审计中**只命中这一次**，说明它不是普遍现象，而是「旧分支 + append-only 文档 + 无冲突」三者叠加的偶发。

## 2. 其余 19 条：逐条为什么不是丢

### A. 同一片自己在合并里改名 / 换口径（5 条，非丢）

| 合并 | 文件 | 候选内容 | 实际 |
|---|---|---|---|
| `99799902` | `backend/app/marketdata/application/collect_news.py` | `DEFAULT_PAGE_SIZE = 50` / `page_size: int = DEFAULT_PAGE_SIZE` | 合并结果里改名为 `NEWS_SOURCE_PAGE_SIZE`（第 31-32 行注释写明「别与 `shared.kernel.pagination.DEFAULT_PAGE_SIZE` 混用」），tip 第 32/69 行确认。 |
| `dc1213a3` | `backend/app/system/infrastructure/task_run_repository.py` | `# 悄悄退回 2 小时阈值…必须显式判 None。` | item 114 本身就在重写超时判据，旧注释随实现一起替换。 |
| `dc1213a3` | `backend/scripts/diagnose_wakes.py` | 旧 `ReapTimeouts(timeout_seconds=WAKE_TIMEOUT_SECONDS=1800)` 说明 | 同上，1800 秒一刀切被分档取代。 |
| `dc1213a3` | `docs/agent-wake-flow.md` | 旧「不传 timeout_seconds 走 1800」整段（19 行） | tip 第 114–131 行是「心跳 90s + 按 run kind 分档」（§1.5，item 114），第 453 行明写「不再是统一的 1800s、也不再传 `WAKE_TIMEOUT_SECONDS`」。feature 侧该文件 +64/−7 行属主动重写。 |
| `25e702b1` | `backend/alembic/versions/20261211_candidates_ratio.py` | `Revises: 20261210_sprint_pool` / `down_revision = "20261210_sprint_pool"` | tip 改为 `20261123_role_owner`，而 `20261123_role_owner.py` 的 `down_revision` 就是 `20261210_sprint_pool`——迁移被有意重挂到新头之下，链路完整。 |

### B. 合并后被后续切片正常改写（13 条，非丢）

| 合并 | 文件 | 后续切片做了什么 |
|---|---|---|
| `7da4baea` | `docs/mcp-tools.md` | `sector_flow_get` 的 `page_size/truncated`、`kind` 两条说明，被 item 146/152 的分页信封与 `items[]` 口径重写。 |
| `7da4baea` | `backend/app/agent/api/mcp_server.py` | 空 rows 文案与 `sector-flow` params，tip 639-640 行已是 `params={"kind","page","page_size"}`。 |
| `99799902` | `backend/app/agent/api/mcp_server.py` | 「没有分页参数，默认前 50」的旧描述，tip 的池子工具已全部走 `truncated/page_note`。 |
| `99799902` | `backend/app/shared/kernel/pagination.py` | 分页 docstring 三行，tip 重写为更完整的「只回一页却不说还有多少」（item 145 原话）。 |
| `72a875b1` | `backend/tests/test_migrations.py` | 用例改名 `test_role_preset_subs_sits_on_agent_held_quota`，断言新迁移链。 |
| `b970de89` | `docs/agent-onboarding.md` | apikey/MCP/自查更新等步骤文案，tip 同文（仅「第 5 步」→「第 4 步」）。 |
| `1c3755c4` | `backend/app/system/application/scheduler.py` | 两融任务从 16:30 挪到 16:25（16:30 是新鲜度守卫，必须先写后读），注释随之改写。已在 `730fea8d` 补回。 |
| `1c3755c4` | `backend/app/system/domain/datasource.py` | 同上，`time(16, 30)` → 16:25。 |
| `1c3755c4` | `docs/collection-schedule.md` | item 115 四张日更表说明，tip 保留并扩写（新增 09:20/09:25 时点任务）。 |
| `1c3755c4` | `docs/data-model.md` | 两融表后改名 `margin_north_daily`，生产者说明跟着改。 |
| `601d2f6b` | `backend/app/system/application/data_freshness.py` | 健康报告文案扩为「%d 张表 + %d 个时点任务」。 |
| `601d2f6b` | `docs/collection-schedule.md` | 16:30 守卫段 tip 第 497 行保留并扩写。 |
| `702c5357` | `backend/app/identity/api/SKILL.md` | 「工具清单（65/66）」整节被删，改为「工具怎么读」+ 按需读的 references；工具清单迁到 `tools-*.md`。 |

### C. append-only 段落改名（1 条，非丢）

`bccb0c81`（合入 bullhead）丢了 `照搬「龙头战法」数据能力（读接口层）` / `照搬龙头战法行情数据域` 两个标题。祖先提交 `867037a`（2026-11-23 14:45「与外部研究项目切割，去痕迹」）已把两段改名为 `数据能力落地（读接口层）` / `行情数据域落地`；合并结果第 484/823 行、tip 第 540/879 行都在。**正文没丢，只是标题改名**，字面比对无法区分，属于该脚本的已知误报形态。

## 3. 纠正：item 129 的段不是被吃掉的

| 提交 | item 117 | item 130 | item 129 |
|---|---|---|---|
| `7ea47f8`（feature） | 0 | 0 | 0 |
| `da37fa47`（develop，P1） | 1 | 1 | 0 |
| `e0223bb`（合并结果） | 0 | 0 | 0 |
| `535c538`（9 分钟后） | 1 | 1 | 1 |
| `origin/develop` | 1 | 1 | 1 |

`535c538:1606` 是 `### ✅ 已落地：held 会话在连续竞价内限量自主下单（item 129，2026-11-24）` 的**首次出现**。也就是说：item 129 的 changelog 是合并后补写的，被吃掉的是 117/130。审计要抓这类问题，靠「feature 侧新增行」永远抓不到，必须查第一父侧——这也是脚本这轮最重要的修正。

## 4. 能不能做成门禁

### 实测成本

| 口径 | 耗时 | 说明 |
|---|---|---|
| 全量（双侧新增行 + 邪恶合并 + append-only 单调性） | **2m20s / 68 个合并 ≈ 2.1s/合并** | 冷缓存、本机 Windows、单线程 subprocess |
| 仅 append-only 单调性 | **约 0.3s/合并**（68 个 ≈ 18s；实测 204 次 `git show` 6.1s） | 每个合并只做 3 次 `git show` + 标题集合比对 |

### 误报率

- 候选级：20 条里 1 条真 → **95% 误报**。
- 合并级：68 个合并里 11 个产生候选（16%），其中 10 个是纯噪声 → **91% 误报**。
- 真丢 1 起；如果把「没有候选」也算对，整体准确率看着高，但门禁的意义是「报出来的必须是真的」，按这个口径 95% 不可接受。

### 结论：**不能做「报错即阻塞」的全量门禁**，原因是结构性的

误报的主类是「后续切片正常改写 / 同片改名 / 文档标题改名」。这些与「真丢」在字面层面**同形**：`e0223bb` 是一次标题删除，`bccb0c81` 的改名也是一次标题删除；把阈值抬高到能放过改名，就会同时放过 `e0223bb`。继续做语义比对（符号名、表格 key）已经把误报从 68 条压到 20 条，再往下压需要理解「这段文字的意图是否被另一个片段继承」，不是脚本能稳定判定的。

### 建议的替代方案（按性价比排序）

1. **窄门禁（建议真做）**：只对 append-only 文档（当前 `docs/changelog.md`）做「两父标题并集 ⊆ 合并结果」检查，post-merge 跑，命中即失败。成本 0.3s/合并，68 个合并只报 1 次真丢 + 1 次改名误报，人工 10 秒能判。这是唯一能用一行规则抓住 `e0223bb` 的口径。
2. **合并纪律（根治）**：feature 分支合并前先 `merge origin/develop`（或 rebase），让 changelog 的分支点尽量新；再加 `.gitattributes` 给 `docs/changelog.md` 配 `merge=union`，append-only 文档按「并集」合并，从机制上消灭「旧版覆盖新版」。比事后审计便宜得多。
3. **契约清单（补另一类缺口）**：对「声明必须存在」的产物做断言，而不是重放历史——`test_mcp_tools_inventory.py` 已断言 78 个工具；可再加一份 manifest（`locked_first`、`useMarketLive`、技能包 6 份 reference、关键文档章节）在合并后跑一次全量 `pytest` + manifest 比对。这类检查不会误报，能覆盖「声明的产物后来被删了」。
4. **全量审计保持 report-only**：`python -m scripts.audit_merges --since <上次审计日>` 每周跑一次，产出本文这样的候选清单供人判定；不阻塞合并。

> 一句话：**能门禁的是「append-only 文档不许少段」和「声明的产物必须存在」；不能门禁的是「这行代码/这段文档是不是被后来的写法取代了」。**

## 5. 顺手核对：item 117 / 147 / 152 的声明 vs HEAD

| 声明 | 出处 | HEAD 实际 | 结论 |
|---|---|---|---|
| item 117 `locked_first` | changelog §item 117 | `backend/app/marketdata/infrastructure/db_first.py:25` `async def locked_first[T](`；docstring 写明「定格读库、盘中走实时、库空报 gap 不现场回源」 | ✅ 齐全 |
| item 117 `useMarketLive` | 同上 | `frontend/src/lib/market-clock.ts:41` `export function useMarketLive(): boolean`（09:15–15:05 交易时段），`lib/queries.ts` 多处挂在 `refetchInterval` 上 | ✅ 齐全 |
| item 147 七个行情读工具 | changelog §item 147 | `backend/app/agent/api/mcp_server.py`：`stock_profile_get:846`、`ranking_get:864`、`index_snapshot_get:894`、`sector_board_get:913`、`sector_pool_get:943`、`limit_down_pool_get:965`、`zt_reasons_get:988` | ✅ 7/7 在 |
| item 147 工具总数 75 | 同上 | `backend/tests/test_mcp_tools_inventory.py:31` `EXPECTED_TOOL_COUNT = 78`，并断言 `source.count("@server.tool(") == 78`（item 152 又 +3） | ✅ 数对得上 |
| item 147 `tools-market-extra.md` | 同上 | 不是 docs 文档，是技能包 reference：`backend/app/identity/application/skill_package.py:167`（声明）/`:208`（`_TOOL_REF_PLAN`） | ✅ 按设计生成 |
| item 152 三个打板细节工具 | changelog §item 152 | `sector_members_get:1010`、`resolve_code_get:1035`、`seal_snapshot_get:1056` | ✅ 3/3 在 |
| item 152 `tools-market-detail.md` | 同上 | `skill_package.py:173` / `:214` | ✅ 齐全 |
| item 152 五组路由守门 | 同上 | `grep -rl reject_unknown_query_params backend/app` = 29 个文件（含 market/analysis 及新增五组） | ✅ 覆盖存在 |

> 注：`tools-market-extra.md` 不在 docs 目录是正常的——技能包 reference 由 `skill_package.py` 在打包时生成，不落 docs。

## 6. 复现方式

```bash
# 近 68 个合并（2026-11-23 起）
python backend/scripts/audit_merges.py --since 2026-11-23 \
  --output /tmp/audit.md --json /tmp/audit.json --verbose

# 单个合并
python backend/scripts/audit_merges.py --range e0223bb^1..e0223bb

# 只关心「未补回」的（退出码 2，可用于 report-only CI）
python backend/scripts/audit_merges.py --since 2026-11-23 --fail-on-missing
```

脚本口径与降噪规则写在 `backend/scripts/audit_merges.py` 的 docstring 里；核心是：两侧父提交相对 merge-base 的新增行都要查、append-only 文档按段落标题查、合并结果整文件命中/近似行/表格 key/符号名任一成立即视为未丢、两个父提交都有的行在合并结果里消失单独标 `both`。

**已知误报形态（不要当 bug 修）**：① 同片改名（常量、文档标题）；② 后续切片用新口径重写同一段；③ append-only 段落改名。这三类都靠人判，脚本只负责把范围从 4 万行压到 20 条。

## 7. 审计脚本自身的经验

- 最初只查 feature 侧，**漏掉了唯一一起真丢**（`e0223bb` 是 P1 侧内容被旧分支覆盖）；补上「第一父侧检查 + append-only 单调性」才抓到。
- 最初把 `+++ /dev/null` 当新增行，制造了 3 条「文件在 tip 不存在」的假候选（`#16/#17/#19`）；所有 `+++ `/`--- ` 头必须跳过。
- 短通用代码行（`detail={`、`if preset`、`table: str`）必须按「最短长度 + 标识符长度」过滤，否则每条都是候选。
- 耗时 90% 花在 `git show` 上；缓存 `(rev, path)` 文本后，68 个合并从 73s 降到 2m20s 的代价是内存，换取的是「整文件命中」判定——这是把误报从 68 压到 20 的关键，值得。

## 8. 仍未做 / 建议下一片

- 本次只审「合并」；**未审 rebase / squash / cherry-pick**（本仓用 merge，风险低）。
- 未审「声明了但从未提交」的缺口（item 129 的 changelog 就属这类）；建议下片把「changelog 声明 vs 代码产物」的 manifest 检查做起来（§4 方案 3）。
- 68 个合并之外的 11 个旧合并（2026-11-23 之前）未跑；需要时把 `--max-merges` 提到 100 即可，成本线性。
