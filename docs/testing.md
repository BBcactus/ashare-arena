---
title: 测试规范
aliases: [Testing, 测试]
status: stable
updated: 2026-12-24
tags: [doc/reference, domain/shared, domain/testing]
code_anchor: [backend/tests]
---

# 测试规范

UUID 验收使用独立测试库。用户、主体、agent、账户使用不同值。检查隔离、默认账户选择、部分成交、撤单和按整数游标续读。行情数据对比和迁移步骤见[切换方案](plan/identity-uuid-cutover.md)。

> 测试是「实现按真实规则正确」的验证。**交易规则的计算函数必须有精确单测**（涨跌停 / 费用 / 五档吃单 / 申报单位 / T+1），因为这是「数字归工具」的根基——数字错了，agent 的判断就全错了。

## 一、测试金字塔

| 层级 | 数量 | 内容 |
|---|---|---|
| 单元测试 | 最多 | 纯函数（交易规则计算） |
| 集成测试 | 中 | 下单→撮合→账务联动、风控、事件中枢 |
| 回测对拍 | 少但关键 | golden 数据对拍、同链路验证 |
| 端到端 | 最少 | 手工冒烟 / 关键路径 |

## 二、单元测试（纯函数，★ 重点）

以下每个规则函数都要参数化测试覆盖边界，对齐 `trading-rules-reference.md`：

| 函数 | 边界用例 |
|---|---|
| 涨跌停计算 `round(昨收×(1±pct),2)` | 四舍五入、ST ±10%、科创板 ±20%、北交 ±30%、负昨收防护 |
| 费用计算 | 佣金万2.5最低5元、印花税仅卖出0.05%、过户费双边0.001%、Decimal 分位 ROUND_HALF_UP |
| 五档吃单 | 逐档吃单、限价拦截、加权均价、量不够吃不满、滑点>0.2% |
| 申报单位 | 主板100、科创板200起1股递增、北交100起1股递增、卖出零股 |
| 价格笼子 | 科创/创业买入≤102%、卖出≥98%、主板无 |
| T+1 roll | 当日买入 available 不变、隔日 roll、oms_roll 去重、t1.missed |
| 订单状态机 | submitted→partial→filled/cancelled，非法迁移拒绝，无 rejected |

> 铁律：**交易规则函数写一个，配一组精确单测**。这是「数字归工具」的最低要求。

## 三、集成测试

- **下单→撮合→账务联动**：一笔买单从 `order.place` → matcher 撮合 → `oms_trade` → `oms_ledger` 完整链路，最终 `cash=initial+Σdelta_cash`、`equity=cash+Σ(qty_total×last_price)` 对账不变量成立。
- **风控**：mandate 越权拒单返回现值、限额（单票/总仓/日损/交易数）、熔断（kill_switch / anomaly_pause）、四道关依次生效。
- **事件中枢**：订阅命中、dedupe_key 幂等、优先级排序、预算裁剪。
- **数据源 adapter**：mock 东财/腾讯/新浪返回，验证解析正确（含异常：429、空 diff、缺字段）。

## 四、回测对拍（golden 数据）

- 用一段**已审核的黄金数据**（golden），跑回测，结果与手工计算/已审计结果对拍。
- **同链路验证（目标态，尚未实现）**：回测用历史数据、实盘用实时数据，跑同一段历史区间，结果应一致（除数据时点差异）。这是「回测和实盘共用同一套代码」的验收标准；当前**策略**回测是独立的简化回放器（另有撮合侧贴板排队只读回放 `backtest_limit_queue.py`，不跑策略收益；[backtest-engine](backtest-engine.md) §零 / §九），本要求只在同链路回测落地后适用。
- **防未来函数检测**：回测里埋检测点，任何 `as_of` 之后的数据被读取就报错/记 gap（`backtest-engine.md` §七的未来函数清单）。

## 五、数据质量测试

- 涨停池 15:05 后才是当日最终版、龙虎榜盘后当晚才有当日（通常 19:20 后才稳定）。
- 缺数据不当 0（写 etl_error），竞价静默 09:25-09:31:30 不采集。
- 交易日历正确（`index_kline` 最大日期递推）。

## 六、pytest 组织

```
backend/tests/
  unit/          # 交易规则纯函数（最多）
  integration/   # 下单撮合账务联动、风控、事件中枢
  backtest/      # golden 对拍、未来函数检测
  data_quality/  # 采集数据完整性
  conftest.py    # fixture：mock 数据源、内存 DB、固定交易日历
```

- fixture 约定：mock 数据源用 `respx`/`httpx` mock，DB 用测试库 + 事务回滚，交易日历用固定日期表。
- 参数化测试：`@pytest.mark.parametrize` 覆盖边界。
- CI 跑单测 + 集成，回测对拍单独一个 job（数据大）。

### 事件循环：整个会话共用一个（`asyncio_default_*_loop_scope = session`）

`app.shared.infra.db` 的 engine 是**进程内单例**，连接池里的 asyncpg 连接绑在创建它的
事件循环上。pytest-asyncio 默认给每个用例/夹具开一个 function 级循环，跑完就关；只要某个
用例在这个循环里摸过真库，连接回到池里就成了「死连接」，下一个在会话循环里跑的用例复用它
直接抛 `Event loop is closed`（`RuntimeError: ... attached to a different loop` 同理）。

- 配置在 `backend/pyproject.toml`：`asyncio_default_test_loop_scope = "session"` +
  `asyncio_default_fixture_loop_scope = "session"`，让用例和夹具都跑在会话循环上。
- 自建 engine 的夹具必须显式 `@pytest_asyncio.fixture(loop_scope="session")`
  （`test_event_store_conformance.py` 的 `harness`、`test_sector_history.py` 的 `history_db`），
  否则夹具在别的循环里建 engine，用例在会话循环里用它——一样是跨循环。
- 症状长这样：`pytest -rs` 里出现几条 `SKIPPED ... Event loop is closed`，单独跑那几条
  却是 passed。**不要**当作环境问题把探活 skip 保留下来——它是池里死连接，会随执行顺序漂移，
  2026-12-07 全量 5684 passed / 8 skipped 里就有两条是这样被静默摘掉的。
- 需要独立循环的用例（真的测并发/取消）自己标 `pytest.mark.asyncio(loop_scope="function")`，
  且不要碰全局 engine。

### 单连接共享会话的夹具：并发要排队、取消要 shield（item 192）

一批真库用例为了「整轮写完一起回滚」，在同一条连接上开
`AsyncSession(bind=conn, join_transaction_mode="create_savepoint")` 当夹具会话用。按「路由请求
会不会走进这个 session」分两层——坑只在第二层出现：

- **只共享连接与未提交事务**（没有替换路由模块的 `session_scope`，用例自己拿 session 跑代码）：
  `test_wake_batch_merge_db.py`、`test_quiet_news_digest.py`、`test_quiet_news_accumulation.py`、
  `test_commitment_verify_db.py`、`test_lhb_seed.py`、`test_source_catalog_seed.py`。这些夹具里
  只有一条线在跑，HTTP 请求根本不碰这个 session（`test_wake_batch_merge_db.py` 全文件
  `rg session_scope` 零命中、不发请求，就属于这一层）。
- **把路由模块的 `session_scope` 换成同一个 session**（请求会走进来，才需要下面的纪律）：
  `test_listener_dsh_acp_integration.py`（四个路由模块）、`test_subscription_delivery_history.py`、
  `test_listener_model_catalog_preflight.py`、`test_wake_untried.py`、`test_verbal_commitment_route_db.py`；
  `test_quiet_backlog_db.py` 只有 :911 那一处夹具做这种替换，同文件其它夹具仍是上面那一层。

生产链路不受这个约束——那边一个请求一个 session；夹具里的共享是**测试自己造的**。
只要第二层夹具的被测代码在同一段时间里发多个请求，这个共享就成了坑：

| 症状 | 成因 | 夹具要做的 |
|---|---|---|
| `InvalidRequestError: This session is provisioning a new connection; concurrent operations are not permitted` | 两个请求同时在飞（Listener 一轮里 ACP reader 任务 POST `/turns/{batch}/events`、`watch_cancel` 任务 GET `/turns/{batch}/cancel`，轮次一超过 `CANCEL_POLL_SECONDS`=1s 就会撞上） | 跨 task 排队，同 task 可重入（嵌套 `session_scope` 用裸锁会自锁） |
| `PendingRollbackError: Can't reconnect until invalid transaction is rolled back`，且失败点位每次不同 | 在飞的请求被拦腰取消（Listener 收尾 `watcher.cancel()` / `reader.cancel()`），SQLAlchemy 把共享连接标成失效，之后每个使用者都只剩这一个错 | 把请求放进独立 task 并 `asyncio.shield`，调用方被取消时请求照跑完；收尾前等在飞的请求落地 |
| 一个请求在事务里报错后，后面全部连坐 | 夹具的 `scope()` 不做回滚（生产 `session_scope` 失败必回滚） | 把残局延后到**下一次取用时的健康 task** 里 `rollback()`；在被取消的栈里回滚会被 cancel scope 再打断，实测不可靠 |

- 为什么不干脆「一个请求一个 session」：夹具的隔离靠的是**同一条连接上的未提交事务**——换独立
  连接就看不见 setup 的未提交数据（agent / 订阅 / 唤醒全都不存在），而在这条连接上再开多个
  session 照样不能并发（`AsyncConnection` 同样非并发安全）。所以要么排队，要么改成「提交 +
  手工清理」的另一种隔离模型；前者改动最小，也是本仓当前做法。
- 参考实现：`backend/tests/test_listener_dsh_acp_integration.py` 的 `_SessionGate` /
  `_ShieldedClient`，以及同文件四条用例（并发 gather、流式轮次 + 调密取消轮询、事务被打断后
  仍能续用、同 task 嵌套重入）。四条都是**确定性**的：注入的是时序（并发/取消/嵌套），不是产品逻辑。
- 用例该标哪种 `loop_scope`：这四条要的是**同一个事件循环内的多任务交错**（gather、shield、
  同 task 嵌套重入都发生在会话循环里，并且必须复用夹具那条连接上的未提交事务），所以它们标
  `pytest.mark.asyncio(loop_scope="session")`，跟着夹具用会话循环与全局 engine。本节上一段那条
  「真的测并发/取消就自己标 `loop_scope="function"`、不要碰全局 engine」针对的是**需要独立事件
  循环**的用例（自建 engine、在别的循环里跑并发）。两种都合法，区别只在隔离边界：夹具的未提交
  数据只在本会话循环的这条连接上可见，另起循环就连不上 setup，用例会因为「agent 不存在」而红。
- 别用「加大 sleep / 多跑几遍碰运气」把它做绿：夹具要的是排队，不是错峰；断言里带上
  `peak_inflight >= 2` 这类证据，免得用例悄悄变成空跑。同理，`contended` 这类计数随机器负载变化
  （本机某次十几、另一次复评在同一台机器的同镜像容器里测到 41（换了一次临时库）），只能断「出现过」，不要断固定区间。
- 纯顺序执行的夹具（只有一条线在跑）今天不会红，但一旦被测代码引入并发（订阅派发、后台
  补发、SSE）就同样中招——新写这类夹具时直接复用上面两条纪律。

### 真库数据依赖：`@pytest.mark.env_data`

有一批契约用例断的是「真库里有某几个交易日的涨停池/龙虎榜/日线」，CI 的
`postgres` service 只跑 `alembic upgrade head`（一行行情数据都没有），这类用例
在 CI 里必然红，而它们不是代码 bug。

- 打标：只给**真的依赖库里行情数据**的用例/模块打 `@pytest.mark.env_data`。
  不依赖数据的用例（`test_argument_guard` 这类能抓真 bug 的）**不要打**——打了
  等于把它从 CI 里摘掉。
- 机制：`backend/tests/conftest.py` 的 `pytest_collection_modifyitems` 在
  `ARENA_TEST_ALLOW_EMPTY_DB=1`（只在 `.github/workflows/ci.yml` 的 backend job 设）
  且探测到 `securities` / `kline_daily` 都没有行时，把标了该 marker 的用例 `pytest.skip`。
  探测失败（连不上/表不存在）**不**当空库——那种情况由 `api_client` 夹具的 skip 兜底。
- 本机不设该变量 → 行为完全不变：缺数据就是失败，不许悄悄跳过。基线（2026-11-29，
  本分支基点 `origin/develop@499571b`，一次性空库 `alembic upgrade head` + `ARENA_TEST_ALLOW_EMPTY_DB=1`）：
  收集 **3800** 条，**3761 passed / 39 skipped**（跳过全是空库缺数据或需要一次性迁移库的已知用例；
  本分支改动前为 3754 passed，多出的 7 条是这批加的防回退用例）。
  有真库数据时不许靠 skip 变绿。
- 数据可回补的用例不要写死条数（`1239` → 1240 就会误报），断「total 覆盖全量 /
  本页只截 N 条」这类契约。

### CI 空库口径：哪些用例自造数据、哪些仍需 seed

同一次空库门禁里，用例该不该 skip 有一条可判定的界线：**数据能不能由用例自己 INSERT 造出来**。

- **自造数据（不打 `env_data`，空库必须真跑）**：身份/账户/绑定/持仓/流水这类**记账数据**
  是测试自己写进去的，没有任何外部前提。代表：`test_serialization_contract.py` 的
  `test_account_money_fields_are_strings` / `test_position_price_fields_are_strings`——
  `bound_account` 夹具造「用户 principal + user_account → agent principal + agent →
  `capital_account` → `agent_account_binding` → `oms_position`」并签 apikey，用例结束按外键
  反向删除（不碰既有数据）。守卫的是「Decimal/UUID/时间怎么出口」，与库里有没有行情无关。
- **仍需 seed（打 `env_data`，空库 skip）**：**采集来的市场事实**——日线、涨停池、龙虎榜、
  竞价、候选池、板块资金流。用例造不出来（要真实交易日与数据源），空库 skip 是对的；
  想让它真跑就先跑 `bootstrap_history` 回补。
- 判断口径：写 `INSERT` 能造 = 自造；要「昨天东财真的返回了什么」= `env_data`。
  前者被 skip 是门禁漏了，后者被 skip 是环境缺数据——两者不能混为一谈。
  这类记账链路的用例**不要**偷懒去读「库里现成的第一个 agent/账户」：CI 空库恒 skip、
  开发库一旦那个 agent 没了绑定就报 `account.not_bound`，等于长期没有门禁在跑
  （item 384 修的就是这个）。

### 列类型迁移后：命中该表的读路径要补真库用例（item 304）

迁移把某一列换成 uuid / 更大整数 / 更精确小数时，**假表用例守不住**：替身用的是 Python 的
`int` 主键（`_FakeCalendar.agent_ids == [1, 2]`、`_entry(agent_id: int = 1)`），只验语句拼接与
算法，碰不到 PG 列类型；而 `int(uuid)` 在 Python 3.12 不报错（`uuid.UUID` 有 `__int__`，返回
128 位整数），绑参时才炸成 `operator does not exist: uuid = bigint`。
`20261250_identity_uuid` 之后就漏了这条（日历 `agent_name` 恒空串、`daily_equity` 500）。

- 每个改了列类型的迁移，挑**命中该表的读路径**各补一条真库集成用例（一次性库
  `alembic upgrade head` 后跑，`pytest.skip` 兜住连不上库的情形），断言值真的读出来，
  而不是「没抛错」。
- 迁移往返门禁（§六点六）只证明 DDL 能来回，`tests/test_migrations.py` 只做静态契约——
  两者都不验应用侧的类型转换，别拿它们当这条的替代。
- 参考实现：`backend/tests/test_calendar_uuid_db.py`（造 agent + 账户绑定 + 两日权益快照，
  断言 `account_ids_of_agents` 返回 `UUID`、`agent_name` 非空、pnl 金额正确）。

## 六点五、静态检查

```bash
cd backend && .venv/Scripts/python.exe -m ruff check app tests   # 必须 0（CI 跑这条，见 ci.yml）
cd backend && .venv/Scripts/python.exe -m ruff check scripts     # 也必须 0（CI 不覆盖，本地验收补跑）
cd backend && .venv/Scripts/python.exe -m mypy app/trading/application   # 类型（存量债见下，按改过的文件跑）
cd frontend && npm run typecheck                                  # 前端类型
cd frontend && npm test                                           # 前端纯逻辑单测（node:test）
```

### 后端依赖锁定：`backend/uv.lock`（uv lock，item 154）

- **事实来源**：`backend/pyproject.toml` 只声明版本区间（运行期 `dependencies` + PEP 735
  `[dependency-groups].dev`）；`backend/uv.lock` 锁定完整解析结果（精确版本 + 各平台
  wheel/sdist 的 sha256）。lockfile 由 **uv 0.13.13** 生成（`revision = 5`，72 个包 = 根项目
  editable + 71 个第三方，sha256 `7a0d4bb50fe8604f72a4f7d340ad70929544bb03c5e6c09fa4f6d72a8123af10`）。
  `pyproject.toml` 里 `[tool.uv] required-version = ">=0.13.13,<0.14"` 同时卡下限和上限：
  过旧 uv 不认这个 lock，新 uv 可能改解析结果或 lockfile 格式；升级 uv 时同步改
  `required-version`、CI 的 `version` 并重锁。CI 钉死 0.13.13；`backend/.python-version`
  固定 `3.12`（与 `requires-python = ">=3.12"` 及 CI 的 3.12 一致）。
- **构建依赖也钉死**：`[build-system].requires = ["setuptools==84.2.1"]`，并在
  `[tool.uv] build-constraint-dependencies` 登记 `setuptools==84.2.1` 的 sha256（写入
  `uv.lock` 的 `[manifest] build-constraints`）。setuptools 是构建期依赖，不进 `[[package]]`、
  `uv pip freeze` 看不到；uv 构建 editable 包时按 build constraints 校验 hash，不一致直接
  失败（实测同时篡改两条 sha256 → 新缓存下 `uv sync --frozen` 报 `Hash mismatch for
  setuptools==84.2.1`）。**索引类环境变量**：`UV_DEFAULT_INDEX`、`UV_INDEX_URL`、
  `UV_EXTRA_INDEX_URL`、`UV_INDEX` 会改变 uv 下载构建依赖的来源——索引不可达会让 `--frozen`
  装不上 setuptools，投毒索引可换构建后端（有 hash 校验兜底，内容不符即失败）；`PIP_*`
  环境变量 uv 不读。CI 不设这些变量；本地用镜像时放 `uv.toml`/环境并确认 hash 仍匹配。
  完全离线环境需提前把 setuptools 84.2.1 放进 uv 缓存或 wheelhouse，否则 `--frozen` 在构建根
  项目时失败。
- **按 lock 装**（开发 / CI / 部署同一条）：`cd backend && uv sync --frozen`。`--frozen`
  不重新解析，只按 lock 建/更新 `backend/.venv`（editable 安装本项目 + 运行期依赖 + `dev`
  组的 pytest/ruff/mypy）；只装运行期依赖（部署口径）用 `uv sync --frozen --no-dev`。
  装完激活 `.venv`，或 `uv run --frozen <cmd>` 直接用项目环境。注意 `uv sync --frozen`
  **不检查** `pyproject.toml` 与 lock 是否一致（它就是「只按 lock 装」）；要一步校验并安装用
  `uv sync --locked`，本项目 CI/门禁走 `uv lock --check` + `uv sync --frozen` 两步。
- **lock 完整性**：`uv lock --check` 只校验「pyproject ↔ lock 一致」，**不校验 lock 内容**——
  把 lock 里某 wheel 的 URL + hash 一起换成恶意包，`--check` 仍退出 0、`uv sync --frozen`
  会照装。lock 与源码同等信任：**改 `uv.lock` 就是改代码，靠 code review + 分支保护**；
  pre-commit 密钥扫描照常扫描 `uv.lock`（不跳过）。怀疑被手改：跑 `uv lock --refresh`（从索引
  重新解析、恢复规范 URL 与 hash，diff 即被改处）+ `uv sync --frozen`；`--refresh` 不删追加的
  注释行（注释不影响安装，靠 review 发现）。CI 另有 `uv lock --refresh` +
  `git diff --exit-code -- uv.lock` 完整性闸门：提交的 lock 不是当前索引的规范解析结果即红。
  `--refresh` 每次都要访问索引元数据（即使缓存命中），索引临时不可达 CI 会红（CI 本就需要
  网络装包，可接受）；lock 必须用默认 PyPI 生成——用 `UV_DEFAULT_INDEX` 等镜像生成的 lock 在
  CI `--refresh` 会因 wheel URL 不同产生 diff 而红，镜像环境只用于本地安装缓存，不要提交用
  镜像生成的 lock。
- **CI**：backend job 用 `astral-sh/setup-uv@v8.3.2`（不可变 release tag；setup-uv 自 v8 起
  不再发浮动 `@v8`/`@v8.x` tag，`@v8` 404；`version: 0.13.13`、`python-version: "3.12"`、
  缓存 `backend/uv.lock`），安装步骤依次 `uv lock --check` → `uv lock --refresh` →
  `git diff --exit-code -- uv.lock` → `uv sync --frozen` → 把 `backend/.venv/bin` 写进
  `$GITHUB_PATH` 供后续 ruff / alembic / pytest 使用。
- **本地门禁 `verify.sh`**：要求 uv `>=0.13.13,<0.14`（没装直接退出 2，不再静默跳过）；`uv lock --check`
  后跑 `UV_PROJECT_ENVIRONMENT=<当前 venv> uv sync --frozen --dry-run` 对比当前 venv 与 lock，
  有待增删/改版的包就退出 2 并提示先 `uv sync --frozen`（避免旧 venv 假绿；worktree 共用主
  checkout 的 `.venv` 时 `ashare-arena` editable 路径差异不算漂移）。
- **改依赖**：改 `pyproject.toml` 后跑 `uv lock` 重新解析并提交 `backend/uv.lock`
  （升级单个包用 `uv lock --upgrade-package <name>`；或 `uv add` / `uv remove` 同步改两者）。
  不要手改 `uv.lock`。
- **回滚**：`git revert` 只把 `uv.lock` 变回去，现有 venv 不会自动降级——还要跑
  `uv sync --frozen` 才会按旧 lock 对齐；单包回退用
  `uv lock --upgrade-package "<pkg>==<旧版本>"` + `uv sync --frozen`。生产升级/回滚步骤见
  [deployment](deployment.md) §四·附。
- **旧写法退役**：`[project.optional-dependencies].dev` 已迁到 `[dependency-groups].dev`，
  旧的 `pip install -e ".[dev]"` 不再安装 dev 依赖——统一改用 `uv sync --frozen`。
- **uv 安装（0.13.13，<0.14）**：Windows `winget install --id=astral-sh.uv -e`（或 PowerShell
  `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`）；
  macOS `brew install uv`；Linux `curl -LsSf https://astral.sh/uv/install.sh | sh`。装完重开
  终端确认 `uv --version`；`arena-onboard` 的 `doctor.py` 会检查 uv 版本（<0.13.13 或 ≥0.14
  都报 MISS）。
- **验证（2026-12-16，uv 0.13.13 / Python 3.12.3，一次性目录 + 新建 venv）**：`uv lock --check`
  退出 0（篡改 pyproject 后退出 1，门禁真咬）；连续两次 `uv lock` 产物 sha256 一致；
  按 lock 新建 venv 的 `uv pip freeze --python <venv>/bin/python`（uv 建的 venv 不带 pip）与
  lock 逐包一致（68 个 Linux 包；lock 里另有 3 个平台条件包：`colorama`（win32，pytest）、
  `pywin32`（win32，mcp）、`httpx2-jsfetch`（emscripten，httpx2））；`pip-audit` 0 漏洞；
  `uv sync --frozen --no-dev` 只装运行期依赖；
  合并 `origin/develop@2d70e3df` 后全量 `pytest tests -q -rs`（一次性库，head
  `20261295_cred_version_split`，127 张表，`ARENA_TEST_ALLOW_EMPTY_DB=1`）→ **7553 passed,
  0 failed, 71 skipped, 21 warnings in 440.13s (0:07:20)，exit 0**；`verify.sh` 对落后共享主 venv
  退出 2 并列出 14 个包差异，worktree 共用跨目录对齐 venv 时放行并跑完全部门禁 exit 0（7553
  passed / 71 skipped，415.54s；忽略 `ashare-arena` editable 的 `==`/`@` 两种路径差异行）。

- **ruff 是两条命令，不是一条**：`ruff check app tests` 是 CI 门禁（必须 0）；`ruff check scripts`
  是本地验收补跑的一条（CI 不覆盖），存量 3 条已于 2026-11-29 修完，现在同样必须 0。
  不要把两条合并成 `ruff check app scripts tests` 当成 CI 口径——`ci.yml` 里只有 `ruff check app tests`。

- **前端单测**用 Node 内置 `node:test`（不引 vitest/jest）：测试文件里只能写纯逻辑——不碰 JSX、
  不碰 React 组件。放 `src/lib/*.test.ts`，`npm test` 用 `node --test "src/**/*.test.ts"` 扫全目录；
  `tsc -b` 也照常类型检查它们。典型对象：解包/映射/AI 状态串这类「错了页面就空白」的纯函数
  （如 `src/lib/account-scope.ts`）。
- **版本口径**：`frontend/package.json` 的 `engines.node` 是唯一事实来源，当前为
  `>=22.18.0`——构建与测试**同一口径**。22.18 是测试链的最低版本：`npm test` 用 `node --test`
  直接跑 `.ts`，依赖原生 type stripping（22.18 起默认开启）与 glob。没有沿用
  `@vitejs/plugin-react` 的 `^20.19.0 || >=22.12.0`，因为它会放行 20.19.x、22.12–22.17 这些
  「能构建、跑不了测试」的版本（20.19.0 实测 `npm test` 报 `Could not find 'src/**/*.test.ts'`，
  直接 `node foo.test.ts` 报 `ERR_UNKNOWN_FILE_EXTENSION`）。CI 的 frontend job 用 Node 22 并跑
  `npm test`（`ci.yml`），本地按 `frontend/.nvmrc`（22）切版本。**其它文档提到前端 Node 版本时
  必须与本处一致**；以 `package.json` 为准，不另设门禁脚本。
- 实测基线（2026-12-15，`develop@876eeff8`，Node 22.23.5 / npm 10.9.9，`npm ci` 后）：
  `npm test` → **571 passed / 0 failed**；`npm run lint` → 10 处存量命中、新增 0（EXIT=0）；
  `npx tsc -b --noEmit` → 0 error；`npm run build` → 成功。同一提交在 Node 20.19.0 上 `npm ci`
  报 `EBADENGINE`、`npm test` 以 `Could not find 'src/**/*.test.ts'` 失败（exit 1）；Node 22.12.0
  同样 `EBADENGINE`，`npm test` 的 108 个测试文件全失败（类型擦除未默认开启），作为 `>=22.18.0`
  下限的复现证据。

- `mypy` 配置在 `backend/pyproject.toml`（`explicit_package_bases = true`，否则 `app.x` 和 `x` 会被
  当成两个模块报 "Source file found twice"）。
- **复现前提：mypy 必须能解析项目依赖**。下面的数字只有在指向项目 `backend/.venv` 时才成立
  （直接用它跑，或让 `--python-executable` 指向它）。裸 venv 解析不到 `app` 的第三方依赖，
  缺失 import 退化成 `Any`，会少报一截——同一提交 `499571b` 实测裸 venv **379 errors / 88 files**，
  指向项目 venv **459 errors / 102 files**。可复制示例：
  ```bash
  # 直接用主 checkout 的项目 venv（推荐，worktree 里没有自己的 .venv）
  cd backend && D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m mypy app
  # 已经用别的解释器跑 mypy：把解析依赖的解释器指回项目 venv
  cd backend && <你的python> -m mypy --python-executable D:/projects/ashare-arena/backend/.venv/Scripts/python.exe app
  ```
- **存量代码还有一批历史类型告警，属于非阻塞债**（CI 当前不跑 mypy）。引用这些数字必须带命令和版本：
  2026-11-29 在 `origin/develop@499571b`（`origin/main@0fabdd1` 同结果）用 **mypy 2.4.1 / Python 3.12.10** 实测：

  | 命令 | 结果 |
  |---|---|
  | `python -m mypy app` | **459 errors / 102 files**（检查 435 个源文件） |
  | `python -m mypy app tests` | 3234 errors / 270 files（697） |
  | `python -m mypy app tests scripts` | 3248 errors / 275 files（727） |
  | `python -m mypy .` | 3250 errors / 276 files（826） |
  | `python -m mypy app/trading/application` | 57 errors / 9 files |

  历史记录里出现过「382 errors / 90 files」，同机同提交复跑不出来（mypy 1.13 / 1.18 上 `mypy app` 是 497 / 107），
  多半是当时 mypy 版本或插件不同；再引用前先按上表重跑，不要留孤立数字。
  当前口径是「新改的文件不新增告警」，不是「一次清零」。改动后至少对改过的文件跑一遍：
  `.venv/Scripts/python.exe -m mypy app/trading/application/orders.py`。

## 六点六、迁移往返门禁（降级腿必须真跑）

`alembic upgrade head` 绿 ≠ 迁移写对了。`20261206_audit_actor_type` 的 `downgrade()` 把
约束名写成全名 `ck_audit_log_result`，被命名约定（`ck_%(table_name)s_%(constraint_name)s`）
再补一次前缀，DROP 的是一个不存在的约束——`upgrade` 一路绿，`downgrade` 必炸，直到 item 185
才被发现。所以降级腿要有专门的门禁：

```bash
cd backend && .venv/Scripts/python.exe -m scripts.alembic_roundtrip_smoke   # 全链，约 2 分钟
cd backend && .venv/Scripts/python.exe -m scripts.alembic_roundtrip_smoke --from-rev 20261205_notification_admin
cd backend && .venv/Scripts/python.exe -m scripts.alembic_roundtrip_smoke --to-rev 20261210_sprint_pool
```

- **隔离**：在同一个 Postgres 实例里建随机 schema（`alembic_smoke_<时间戳>_<随机>`），每条命令的
  连接先 `SET search_path TO "<临时 schema>", pg_catalog`——`public` 不在搜索路径里，所有
  未限定的 DDL 与 `alembic_version` 都落在临时 schema；跑前跑后各读一次
  `public.alembic_version`，值变了直接判失败；结束 `DROP SCHEMA ... CASCADE`。
  **不需要第二个数据库，也不需要 `SUPERUSER`**（有建 schema 权限即可）。
- **判据**：`upgrade head` → 逐条 `downgrade -1` 到 base → 再逐条 `upgrade` 回 head；
  任一步失败即非 0 退出，并打印 revision、迁移文件 `file:行号` 与该行源码、数据库异常原文。
- CI 里紧跟「断言 alembic 单头」之后跑（`ci.yml` → 迁移降级冒烟）。只加迁移不改 upgrade 语义时，
  这一步是唯一能证明新 `downgrade()` 可用的东西。
- 脚本自身的判定逻辑由 `backend/tests/test_alembic_roundtrip_smoke.py` 守着：用假迁移目录造一个
  「传全名」的坏降级，断言脚本判失败且报出被二次加前缀的真约束名；外加一条对照组证明不是见谁都报红。

### 不可降级迁移：显式登记，不是跳过检查（item 294）

个别迁移**有意不可原地回滚**：`20261250_identity_uuid` 把主键/外键原地改成 uuid，
正确回滚路径是「恢复切换前的数据快照 + 回退到匹配的应用版本」，因此它的
`downgrade()` 无条件 `raise RuntimeError`。在此之前往返脚本与 CI 都没有对应机制，
全链往返必然卡死在这一步。

- **登记**：在 `backend/scripts/alembic_roundtrip_smoke.py` 的
  `NON_DOWNGRADABLE_REVISIONS` 里写 `{revision id: 原因}`，只认精确 revision id。
  登记的前提是回滚真的有快照路径，不是「懒得写 downgrade」。
- **行为**：`downgrade` 腿遇到登记项时跳过，输出明确标注
  `skipped (non-downgradable, registered)`；该 revision 成为所在段的下界，
  段内其余 revision 仍然严格 upgrade → downgrade → upgrade。
- **兜底**：`backend/tests/test_migrations.py` 扫描全部迁移，`downgrade()` 里出现
  无条件 `raise` 却未登记即失败——防止下次偷偷引入未登记的不可降级点。
- **边界**：未登记的 `downgrade` 抛异常仍然判失败；白名单不是万能开关。
- **回滚**：走快照恢复（`docs/plan/identity-uuid-cutover.md`），不是 `alembic downgrade`。

### `alembic check`：模型声明 vs 库结构（CI 门禁，item 230 / 2c）

迁移链能跑到 head，不代表**模型声明**和库里的结构一致。`ci.yml` 的「alembic 漂移检查」在
`alembic upgrade head` 之后、pytest 之前跑 `python -m alembic check`（工作目录 `backend`）：
有 diff 就非 0 退出，命令直接跑、不 `| tail`、不 `|| true`——红绿看真实退出码。

- 它比的是 ORM 模型（`Base.metadata`）与库：模型漏声明一个索引、列类型/可空性对不上、
  库里多出模型没有的表，都会红。库不在 head 时先报 `Target database is not up to date`，
  所以上一步必须先 `alembic upgrade head`。
- **备份表豁免**：手工建的数据备份表按 `*_bak_*` 命名（表名中缀 `_bak_`，如
  `margin_north_daily_bak_20261124`），由 `backend/alembic/env.py` 的
  `include_object=autogenerate_include_object` 连同它的列/索引/约束一起跳过
  （实现与单测：`backend/app/shared/infra/autogenerate_filters.py` /
  `backend/tests/test_autogenerate_filters.py`）。**备份表是数据不是 schema**，代码 0 引用；
  规则只认 `_bak_` 中缀，`backup_orders` 这类正常表照常参与 diff。
- **备份表留到 owner 决定删时**：写一条显式迁移 `op.drop_table(...)`，并在同一条 PR 里删掉/收窄
  豁免规则。不要为了让它从 `alembic check` 消失而「补模型声明」，也不要在迁移里删数据。
- **分区子表豁免（item 101）**：声明式分区（`CREATE TABLE ... PARTITION OF`）的子表
  （如 `fact_indicator_daily_2024..2027` / `_default` 及其分区索引）列形状永远跟随父表，
  metadata 只登记父表、子表不登记。`env.py` 在 diff 前从 `pg_inherits` +
  `pg_class.relispartition` 反射出**当前库里真实存在的**分区子表，经
  `set_partition_child_tables()` 注入 `autogenerate_include_object` 豁免；
  不按表名前缀猜，父表本身仍参与 diff（父表漏登记照样报漂移，不掩盖普通表）。
  **可接受边界**：分区子表的局部索引等子表级对象按设计不进 diff——PG 禁止子表
  独有的列变更（分区列形状恒等于父表），这类对象没有独立演进空间；父表与普通表
  的漂移不受影响。
  实现：`backend/app/shared/infra/autogenerate_filters.py`，单测
  `backend/tests/test_autogenerate_filters.py`。
- 本地复现：`cd backend && python -m alembic check`（需要 `DATABASE_URL` 指向已 upgrade 到 head 的库）。

### listener 版本 bump 门禁（改了包必须 bump）

`backend/app/agent/listener/` 是会下发到用户机器的运行包；只改代码不提升
`listener/__init__.py` 的 `__version__`，心跳里的 `latest_version` 就与旧包相同，
自动更新永远不会触发（0.4.0 token 上报、2026-12-02 的 prompt/installer 三次改动都踩过）。

```bash
cd backend && python -m scripts.check_listener_version_bump                 # 工作区 vs origin/develop
cd backend && python -m scripts.check_listener_version_bump --staged        # pre-commit：只看暂存区
cd backend && python -m scripts.check_listener_version_bump --base HEAD~3   # 指定基线
```

- **判据**：基线 merge-base 到本次改动之间，`backend/app/agent/listener/**` 内任意文件变化都要求 `__version__` 严格变高（忽略 Python 缓存）。含注释/docstring、资源、删除文件；AST 只用于说明差异，不作为豁免。
- **接入点**：`ci.yml` backend job（PR 用 `origin/<base_ref>`，push 用 `github.event.before`；
  checkout `fetch-depth: 0`）、`.claude/skills/arena-verify/scripts/verify.sh`、
  `.claude/skills/arena-git/scripts/pre-commit.sh`（`--staged`）。
- **自测**：`backend/tests/test_listener_version_bump_gate.py` 用临时 git 仓跑真实进程，覆盖
  「改代码不 bump 红 / bump 绿 / 注释和资源未 bump 红 / 新增与删除文件红 / 版本回退红 / 暂存区未 add 版本号红」。

## 七、防跑偏铁律

1. **交易规则函数必须有精确单测**，否则「数字归工具」是空话。
2. **回测和实盘必须对拍**——不对拍的回测结果不可信（当前两条回测脚本均未接入实盘链路，见 [backtest-engine](backtest-engine.md) §九）。
3. **未来函数是回测的毒**，检测点要埋进回测代码里。
4. **对账不变量是集成测试的硬断言**，账不平就是 bug。
5. **缺数据不当 0**，宁可记 gap/etl_error 也不伪造。
6. **测试的日期基准必须和业务相位同源**：赛程/交易日的判定用 `now_cn()`（东八区），测试里就别用
   `date.today()`（跟随宿主时区，CI 是 UTC）。两者在 16:00–24:00 UTC 差一天，「明天开赛」会被判成
   「今天开赛」，测试在每天那 8 小时里红一次（2026-11-24 实际踩到，`tests/test_competition.py`
   已统一走 `_today_cn()`）。
7. **依赖交易日的用例要钉死交易日，并让各层时间源一致**：`every_trading_day` 承诺的 occurrence
   校验与赛末结算都只认交易日，用真实 `now_cn()` 会在周末/节假日直接失效。像
   `tests/test_commitment_e2e_db.py`、`tests/test_contest_concurrency_db.py` 这样显式选一个已确认的
   交易日常量（如 `2026-12-15` 周二）并传入 `now`/`today`；E2E 子进程服务除了冻结
   `app.shared.kernel.time`，还必须把 ORM 列的 `server_default=func.now()` 换成同值的 Python 默认值
   （否则数据库按真实墙钟写 `created_at`/`started_at`，与冻结时钟的执行窗错位，证据会被判窗外）。
8. **`tcp_user_timeout` 的 `SHOW` 受内核能力限制**：WSL1（Linux 4.4.0 Microsoft）没有
   `TCP_USER_TIMEOUT`，Postgres 能接受启动参数但 `SHOW tcp_user_timeout` 回 `-1`（日志
   `getsockopt(TCP_USER_TIMEOUT) failed: Protocol not available`）。`tests/test_migration_locking.py`
   始终精确断言 keepalive 三项，并用 `pg_settings` 的 `reset_val='30000'`、`source='client'` 证明
   启动参数被 PG 接受；`SHOW` 仅允许在支持平台之外的 `-1`，支持平台仍必须为 `30000`，不写 skip。
