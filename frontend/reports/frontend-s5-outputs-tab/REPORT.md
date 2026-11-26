# S5 agent 详情页「产出」tab

实现范围仅 `frontend/`，未修改后端、依赖或锁文件。功能分支 `feature/s5-agent-outputs` 从 fetch 时的 `origin/develop`（`7fdc08e`，含 #78、#79）创建；任务中的 `ff70fed` 实际是 #77，尚不含 #78，因此以远端实际 develop 为准。PR base 为 develop，不合并。

## 组件结构

- `agent-tabs.ts` 仍是 tab 与 URL 白名单的唯一来源；加入 outputs，详情页挂 `AgentOutputs`。
- `components/agents/outputs-tab.tsx`：列表、5 类及全部筛选、显式提交关键词搜索、标题/徽标/北京时间/摘要；详情原位切换并提供返回列表；新建 Dialog、可见性编辑、删除确认 Dialog。
- 复用 `Card`、`Badge`、`Button`、`DropdownMenu`、`Input`、`Textarea`、`Label`、`Dialog`；空/错/加载复用 `data-state.tsx` 的 `EmptyState`、`ErrorState`、`TableSkeleton`（该模块没有导出 LoadingRows，因此使用实际已有骨架）。
- `agent-outputs.ts`：TanStack Query list/read/create/delete hooks，可见性通过同一个 POST upsert 实现；所有请求用 owner JWT，不附加 agent 通道头。query key 隔离 agent、筛选条件与 slug，成功后失效列表/详情，删除后清理详情缓存。
- `agent-types.ts`：完整列表/详情与实际 REST 写入字段；`agent-output-utils.ts`：slug、房间 ID、research 确认、错误提示以及可见性 upsert 正文保留；标签进入统一 `labels.ts`。
- `api-error.ts` 让通用 API 错误保留 HTTP status 与 `data.code`，继续兼容已有 `Error.message` 消费方，从而按稳定业务码映射提示，而不是匹配后端自然语言。

## Markdown 与实际契约

复用现有 `components/ui/markdown.tsx`（react-markdown + remark-gfm），未引入依赖。现有渲染器支持研究文档中的 GFM 表格、任务列表、引用及代码块；不启用原始 HTML 注入。真实手检确认标题、加粗、表格渲染，详见 `ui-detail.txt`、`detail-desktop.png`、`detail-mobile.png`。

后端 #78 的实际 `OutputWriteBody` 必填字段为 `content`，源路径字段为 `path`；读接口返回 `content_md/source_path`。与任务摘要中的写字段名不同，本片按 `backend/app/agent/api/routes.py` 的已合入代码对接，协调者已确认。可见性保存前重新 GET 完整正文，再携带原 `kind/title/slug/content/source_path → path/as_of` POST，避免把摘要写回全文，也适用于 >256KB 由后端从盘上读出的正文。

新增前用 GET slug 检查是否已存在；发现已存在时拒绝覆盖并提示更换 slug，因为后端 POST 是 upsert。并发请求之间仍有竞争窗口，见剩余风险。

## 可见性规则如何呈现

| 值 | UI 文案与行为 |
| --- | --- |
| private | 默认「私密 · agent + owner 可见」，不误称仅 agent 可见 |
| owner | 「owner 已确认」 |
| room | 「房间内共享」，出现必填房间 ID，要求正整数且在 JS 安全整数范围内 |

列表与详情均显示可见性徽标，room 另显示房间编号。所有 kind 共用同一个三态控件；owner 用户可以设 room。research 设 owner/room 时出现明确版权分享确认复选框，未勾选禁用提交；切换类型、可见性或房间后确认重新置空，仅当前 research 分享且明确勾选才发送 `confirm_share=true`。改回 private 不需要确认且清空 room_id。

`output.visibility_forbidden` 显示「agent 不能设 room；请使用 owner 用户身份操作」；`output.share_confirmation_required` 显示「research 分享需确认；请勾选确认后重试」。前者由针对真实 envelope 结构的单测验证，后者还通过请求故障注入去掉 confirm_share 后触发真实后端 403，并在浏览器实际看到映射提示（`ui-403-share-confirmation.txt`）。故障注入只存在于临时浏览器会话，随后 reload 清除，未提交进产品代码。

删除使用明确对象名及软删除后果的 Dialog，确认后调用 DELETE；真实 200 后返回列表，被删项不再出现。

## 门禁

以下四项均在本 worktree 的 `frontend/` 真实运行。完整原始输出在本报告末尾及同目录 `typecheck.txt/lint.txt/build.txt/test.txt`，没有减少已有测试；从 205 项增加到 210 项，新增 5 项覆盖 slug、分享确认、room 校验、完整大正文/路径/时点保留、业务码提示，原 tab 枚举断言扩展到新结构。

| 命令 | 结果 |
| --- | --- |
| npm run typecheck | exit 0 |
| npm run lint | exit 0；时间 0 违规，55 图标按钮 / 0 违规 |
| npm run build | exit 0；2791 modules transformed；现有大 bundle 警告保留 |
| npm test | exit 0；210 passed / 0 failed / 0 skipped |
| 真实交互手检 | 列表、详情 Markdown、筛选空态、research 确认、room 字段、软删除、375px 无横向溢出通过；新增/改可见性成功回执 blocked-by-backend，修复后由协调者统一补验 |

额外运行 `check-copy.mjs`、`check-page.mjs`、`check-wire-names.py` 均 exit 0，无新增问题（同目录 extra 输出）。未修改 baseline。

## 真实交互证据与后端阻塞

使用本 worktree 前端 5286、同 worktree 后端 8795、真实本地 PostgreSQL、一次性 owner 与 agent 8061；没有 mock 列表或写入成功响应。后端共享环境缺 S4/S5 表时运行已存在迁移至 `20261240_output01`，未改迁移代码。测试 API 使用 lifespan=off 避免重复启动共享库后台任务。

- `ui-list.txt`：2 条真实产出标题、类型、可见性、时点、摘要。
- `ui-detail.txt` 与桌面/手机 PNG：点击列表后渲染 heading、strong、table。
- `ui-delete.txt`：确认删除真实成功后只剩另外一条。
- `ui-filter-empty.txt`：切换 research 后 0 条与 EmptyState。
- `ui-research-room-confirm.txt`、`research-room-mobile.png`：research + room 房间必填与显式确认，未确认时创建按钮禁用。
- `mobile-width.txt`：viewport=375，document.scrollWidth=375。
- `ui-create-blocked.txt`、`ui-visibility-blocked.txt`、`backend-key-error.txt`、`api-integration.txt`：真实 POST 返回 500，根因 `routes.py:1257` 读取 `fact["trace_id"]`，但原 `WriteOutput.execute` 返回字典缺键。原后端在异常前已经提交产出，因此刷新能看到内容；本片没有把失败响应当成功，也没有为此修改后端。
- `api-integration.txt`：GET 200、research 未确认 POST 403、可见性 POST 500、DELETE 200、清理后 GET count=0。无凭证写入报告；一次性 agent 产出已清理。

协调者已确认后端缺陷并通过 #81 合入 develop（`d8e3b46`），明确要求本片继续开 PR、修复后集成补验由协调者统一执行。因此本报告不将旧实例上的 500 说成已验证成功；成功创建与 private→owner→room→private 全链路仍标为待补验。

## 剩余风险

1. 后端修复 #81 后的成功创建和可见性三态完整成功回执尚待协调者在更新环境统一补验；本片保留原失败证据。
2. POST 是无版本前置条件的 upsert：新增的预查及可见性保存前重读只能缩小竞争窗口，不能消除同时写同一 slug 导致的覆盖；彻底解决需要后端原子 create-only/版本条件契约，超出本片前端范围。
3. >256KB 正文保留逻辑已有单测，未另建大文档进行浏览器性能基准；没有前端截断正文。列表遵从服务端 Top-N 上限，达到 limit 时明确显示「当前仅显示最近…」；搜索局限展示后端 gap，不虚构分页或全量搜索。
4. build 提示现有 bundle >500KB；本片未引入依赖。浏览器顶部行情轮询在 lifespan=off 环境曾提示 RuntimeError，与产出接口无关，截图以手机内容区为主要布局证据。

## 原始门禁输出

<!-- 下方由实际运行日志原样附入，含 exit code。 -->
```text

> ashare-arena-web@0.1.0 typecheck
> tsc -b


EXIT_CODE=0
```

```text

> ashare-arena-web@0.1.0 lint
> node scripts/lint-time-usage.mjs && node scripts/lint-ui-standards.mjs


时间出口 lint：0 处违规 （口径 docs/standards/time.md §4.2；时间出口是 src/lib/time.ts，别处不许另算时区）

UI 标准 lint：55 个图标按钮 / 0 处违规 （口径 docs/standards/ui-components.md §6.3 §7）

EXIT_CODE=0
```

```text

> ashare-arena-web@0.1.0 build
> tsc -b && vite build

vite v5.4.21 building for production...
transforming...
✓ 2791 modules transformed.
rendering chunks...
computing gzip size...
dist/index.html                     0.41 kB │ gzip:   0.30 kB
dist/assets/index-XGqhEC2K.css     59.67 kB │ gzip:  11.60 kB
dist/assets/index-3oLTZaQX.js   2,474.57 kB │ gzip: 763.32 kB

(!) Some chunks are larger than 500 kB after minification. Consider:
- Using dynamic import() to code-split the application
- Use build.rollupOptions.output.manualChunks to improve chunking: https://rollupjs.org/configuration-options/#output-manualchunks
- Adjust chunk size limit for this warning via build.chunkSizeWarningLimit.
✓ built in 8.90s

EXIT_CODE=0
```

```text

> ashare-arena-web@0.1.0 test
> node --test "src/**/*.test.ts"

✔ 账户绑定了 agent：作用域 = 账户 + 绑定的 agent (1.847ms)
✔ 账户没绑定 agent：返回 null（查不了），不退化成「不带 agent」去读默认账户 (0.3591ms)
✔ 账户还没加载出来（undefined / null）：返回 null，查询先不发 (0.1786ms)
✔ filterActivity 不动顺序，只收窄 (2.0637ms)
✔ filterActivity 按分类筛选 (0.2186ms)
✔ filterActivity 按 agent 筛选 (0.185ms)
✔ filterActivity 两个维度叠加，不互相清空 (0.1976ms)
✔ itemAgentId 聚合视图用条目自身的 agent (0.2153ms)
✔ itemAgentId 单聊视图回落到面板的 agent (0.1408ms)
✔ itemAgentLabel 名字为空时退回 #id (0.2321ms)
✔ agentFilterValue 只认正整数与 all (0.1929ms)
✔ agentFilterOptions 带上每个 agent 的条数，没活动的也列 (0.3926ms)
✔ run 与 note 合成倒序流水，被 run 挂过的 note 不单独成行 (2.4047ms)
✔ 有判断 = 带 note 产出的 run + 独立 note 行 (0.4774ms)
✔ 有动手 / 有排程 / 异常 只看 run (0.3403ms)
✔ 标题优先触发原因，产出摘要按 kind 计数 (0.438ms)
✔ 日期按北京时间分组，跨午夜不串天 (0.3681ms)
✔ slug rejects numeric/path/traversal and accepts Chinese/date slugs (3.0709ms)
✔ all research shares require fresh explicit confirmation; private does not (0.3895ms)
✔ room shares require a positive safe integer; private ignores stale room (0.2363ms)
✔ visibility upsert preserves complete large markdown, source path and as_of (1.6979ms)
✔ domain codes survive the envelope and map to actionable Chinese errors (0.4551ms)
✔ 内容 tab = 概览 / 动态 / 记忆 / 任务 / 产出 (5.6289ms)
✔ 新 tab 原样返回，缺省/未知回概览 (0.8199ms)
✔ 事件 / 行动 合流到 dynamic (0.2855ms)
✔ 日记带 filter=notes 混进 dynamic (0.1903ms)
✔ 旧日历落到 dynamic 的月历视图 (0.5993ms)
✔ 订阅 / 管理落到概览并打开设置抽屉 (0.2059ms)
✔ 旧链接改写后的 URL：替换不追加、顺手清掉作废参数 (0.8949ms)
✔ filter 只认白名单 (0.2155ms)
✔ 缓存命中率包含写缓存输入，输出不参与分母 (1.0918ms)
✔ 缺明细、无输入时不给虚构的 0% (0.2363ms)
✔ 开：平台可代下单，但写明仍受档位与额度约束 (2.1328ms)
✔ 关：只提醒不下单，但手动指令仍可执行 (0.4411ms)
✔ 徽章与开关同源，不出现第三种状态 (0.3339ms)
✔ cardOf：议程与唤醒只认后端 kind，不按 agenda: 前缀猜 (1.521ms)
✔ groupCalendarEntries：计划→日记→日程→唤醒→备忘，空组不出现 (1.1424ms)
✔ groupCalendarEntries：同组保持时间序（后端已排序，不再打乱） (0.2932ms)
✔ truncateText：短文本原样、长文本截断加省略号、压平空白 (0.3651ms)
✔ summarizeEntryText：短标题不生成摘要 (0.2759ms)
✔ summarizeEntryText：标题 + 摘要拼接后覆盖全文，不重复 (0.2183ms)
✔ summarizeEntryText：超长正文只留 100 字摘要并提示查看全文 (0.2925ms)
✔ summarizeEntryText：标题优先切在句读上，full 保留原样 (0.2037ms)
✔ datetime-local 补 +08:00，不按浏览器时区换算 (1.58ms)
✔ 默认时间：选中那天 09:30，否则明天 09:30（跨月/跨年不靠系统时区） (0.3303ms)
✔ 条目 id 只认 agenda: 前缀 (0.2375ms)
✔ 来源判定：只有 owner: 开头的才归我删 (0.204ms)
✔ 提交前校验与服务端同口径 (0.3759ms)
✔ 打 / 列出全部指令，前缀匹配只留命中的 (2.2928ms)
✔ 普通文本原样发，前后空白去掉 (0.2854ms)
✔ /new 不带参数是指令，带参数本地就拒 (0.3402ms)
✔ /resume 无参是列列表，带一个参数是恢复，多于一个拒 (0.2298ms)
✔ 指令大小写不敏感（CLI 侧习惯不一致，前端统一小写判断） (0.1864ms)
✔ 未知指令：不发出去，说明可用哪两条 (0.1749ms)
✔ 只打了个 / 算半成品，不发送 (0.268ms)
✔ 吞吐展示：零值给占位，上千折 k (0.1528ms)
✔ 没存过：默认全显示（不能把内容藏没了） (1.4774ms)
✔ 正常存过：按存的读 (0.207ms)
✔ 坏数据（非法 JSON / 数组 / 标量）：整份回默认，不抛 (0.2204ms)
✔ 缺字段 / 字段类型不对：逐字段回默认（旧版本只存过一个键也要能读） (0.1851ms)
✔ 序列化后能原样读回来（往返一致） (0.1889ms)
✔ 左侧栏：宽屏默认展开、窄屏默认收起 (0.1814ms)
✔ 左侧栏：没存过走断点默认，存过就以存的为准 (0.1613ms)
✔ 左侧栏：序列化往返一致 (0.1406ms)
✔ 失败行挂在失败那一轮的 user 消息之后，而不是列表末尾 (1.8112ms)
✔ 下一轮开始后（activeBatchId 已换、effect 还没重跑）不再渲染上一轮的失败行 (0.2424ms)
✔ 新一轮正常开跑时也不渲染失败行 (0.195ms)
✔ 本轮的 agent 气泡已落库：失败行让位给服务端消息 (0.2086ms)
✔ 同一轮有多条消息时挂在最后一条之后（= agent 回复位） (0.2266ms)
✔ 规则唤醒轮没有 user 消息：退回列表末尾（afterIndex -1） (0.281ms)
✔ 没有当前轮（activeBatchId 为 null）时不渲染 (0.1986ms)
✔ 没有历史页时直接复用实时页数组（避免无谓重渲染） (1.4209ms)
✔ 向上加载的页按 id 升序拼在实时页前面 (1.0739ms)
✔ 同一 id 只留一条，以实时页（最新服务端数据）为准 (0.2951ms)
✔ 乱序输入也按 id 升序输出 (0.2134ms)
✔ 游标取最早一条服务端消息；空列表返回 null (4.1349ms)
✔ 只有「还有更早 + 不在加载 + 滚到顶部附近」才触发 (0.4734ms)
✔ 每页 30 条，落在任务要求的 25–50 区间 (0.2811ms)
✔ 切换 agent 后，上一轮的 turns 不再进 pending / activeBatchId (2.685ms)
✔ 回到原 agent 时，属于它的回合仍然可用 (0.4805ms)
✔ 当前 agent 已落库的回合让位给服务端消息，不再算 pending (0.2643ms)
✔ 当前 agent 最后一条用户消息没被回复时接上它的 batch (0.2164ms)
✔ 规则唤醒：没有用户消息，服务端说还在跑就订阅它的 batch (0.199ms)
✔ 规则唤醒结束（服务端回 null）时不订阅，历史轮次不重放 (0.3596ms)
✔ 用户轮优先于服务端的在跑轮次 (0.1834ms)
✔ 未下发排在前，同组内按 agent_id 升序 (1.7987ms)
✔ 未下发不显示假时间 (0.3283ms)
✔ 汇总按已下发计数，空事实不炸 (0.4922ms)
✔ 版本号只从 prompt_version 来 (0.2799ms)
✔ sessionShortId：真实 id 取前 8 位，老数据给「未分组」 (1.6578ms)
✔ sessionCopyValue：老数据不可复制 (0.2688ms)
✔ 注入计数：只算真正发送的，unused_full 不进式子 (0.7778ms)
✔ contextSessionRow：每列都从对应字段来，缺失给 — (1.9295ms)
✔ contextSessionRow：老数据整行标灰且不显示假 id (0.3216ms)
✔ 变体徽章：未发送是独立一档，不是灰色全量 (0.2364ms)
✔ partitionPrompts：used=false 一律进未发送 (0.2242ms)
✔ 轮次行：没发送时变体徽章为空，工具数缺失给 — (0.3526ms)
✔ static hash 变更次数只认 verdict 原文前缀 (0.24ms)
✔ pickAdjacentTurnPair：跳过没发送的轮次，左旧右新 (0.4182ms)
✔ nextTurnIndex：越界停在原地，空列表给 -1 (0.2049ms)
✔ 静态段按 who → tools → closing 排，缺的不补空行 (0.3032ms)
✔ 分段区间缺失时显示 —，不当 0–0 (0.1629ms)
✔ 时长：秒 / 分 / 小时三档，null 给 — (0.2074ms)
✔ 工具结果一句话：未上报不说成空结果 (0.1889ms)
✔ originSummary：按轮数倒序，同数稳定排序 (13.2197ms)
✔ contextSessionSearch：游标分页带 limit，不带 page (0.3988ms)
✔ 空态四种标题互不相同，老分组下线有独立文案 (0.3672ms)
✔ truncateText：短文本不截，空文本给空串 (0.1472ms)
✔ 群聊与单聊在同一张列表里，群聊保留成员数 (4.5456ms)
✔ 未读取服务端值：单聊 inbox.unread、群聊 room.unread，0 保留为 0 (0.3181ms)
✔ 摘要不截断数据：长预览原样带出，由列表 CSS 负责省略号 (0.2979ms)
✔ 按最后消息时间倒序，同时间按标题 (0.2264ms)
✔ 完整 hook 事件折成一行人话 (1.6912ms)
✔ 被 4000 字截断的老数据也认得出（渲染层兜底的关键） (0.6448ms)
✔ 多行 JSONL（一拍多条事件）按条数折叠 (0.279ms)
✔ 末行被截断的 JSONL 也要折叠（真实老数据就是这种） (0.3367ms)
✔ JSONL 尾巴是散文、或中间行就截断了，都不折叠 (0.3192ms)
✔ 没有 hook_name 的 system 事件用 type:subtype 做摘要 (0.2157ms)
✔ 正常回复 / 业务 JSON / 太短的半截 JSON 都不折叠 (0.291ms)
✔ 超长无空白正文折叠成一行，普通长句不折叠 (0.4264ms)
✔ 六个格式化函数的缺失值统一显示 em dash「—」 (1.7598ms)
✔ formatPrice：两位小数 (0.2839ms)
✔ formatRatioPct：ratio → 百分比，默认带符号 (0.3235ms)
✔ formatPercent：百分数原值 → 带符号 (0.2133ms)
✔ formatAmount / formatSignedAmount：0 是合法值，不显示占位符 (0.2347ms)
✔ formatLots：股 → 手 / 万手 / 亿手 (5.3978ms)
✔ formatAmountShort：万 / 亿 / 万亿档位 (0.4187ms)
✔ 只挑出 lost 的 agent，stale 与 absent 不算失联 (2.9363ms)
✔ 已删除的 agent 不再报失联 (0.2482ms)
✔ 需要人工处理的排在前面（红条按顺序读） (0.2328ms)
✔ 静默时长短句 (0.1611ms)
✔ 最后心跳给到秒；从没心跳过不说时间 (1.0531ms)
✔ 超过 30 分钟没回来改口「需要人工处理」 (0.2766ms)
✔ 一个两个报名字，多了报数量 (1.3751ms)
✔ 历史保持后端升序，创建条目的 from 为空 (1.3517ms)
✔ 触发者：到期任务 / 唤醒轮次 / agent 主动改 (1.1993ms)
✔ 24 小时内变过才算「刚变过」 (0.3863ms)
✔ toggle 勾选与取消不改动其它 id (2.3613ms)
✔ 已选列表 = 附加 ∪ 主，主不进重复 (0.3324ms)
✔ 提交时主从附加里剔除（主为空则原样） (0.2624ms)
✔ 列表参数：空值不传，from/to 用文档里的名字，分页永远带上 (2.2116ms)
✔ 列表参数：默认分页 1 / 20，run_id 为 0 也传 (0.2428ms)
✔ 变体徽章：轮换 > 退回 > 续用/全量 (0.9692ms)
✔ system 通道徽章：null 不画成 inline，有能力走通道才给字数 (0.6142ms)
✔ 字数：千分位、负数、空值 (0.2212ms)
✔ 段占比：一位小数，总量为 0 不编 0.0% (0.1822ms)
✔ 段区间与块的 key 用同一套算法 (0.1807ms)
✔ 端口：ACP/CLI + 客户端 + listener 版本，缺项不补假值 (0.1973ms)
✔ session 前缀：空 = 新会话（不能显示成空白） (0.1391ms)
✔ 复用判定：有原文用原文，没有才回落布尔 (0.2318ms)
✔ 分段切块：按 section 切，空白间隔不单独成块 (0.3527ms)
✔ 分段切块：非空间隔保留成「无归属」块，偏移仍对得上正文 (0.1895ms)
✔ 分段切块：区间乱序 / 重叠 / 越界都整份退化成段落切块 (0.4703ms)
✔ 无分段：长段落硬切，偏移能拼回原文 (0.1968ms)
✔ 无分段：短段落按空行聚合，空正文不出块 (0.2084ms)
✔ diff 默认选同 agent 相邻两轮，左旧右新 (0.1618ms)
✔ 权限：agent:prompt:read 或 *，super_admin 直通 (0.1141ms)
✔ 空态：未上报只写「本轮无 prompt 记录」，过滤后单独一档 (0.1898ms)
✔ 空态：老 listener 与「有上报能力但这轮没快照」文案不同 (0.1393ms)
✔ diff 结论：字数变化 + 哪几段变了 (0.2035ms)
✔ diff 行着色：---/+++/@@ 是元信息，不算增删 (0.096ms)
✔ sectorFlowOrigin：只认后端 source，upstream 再按 trade_date 分实时/日频 (1.5859ms)
✔ sectorFlowStamp：本地取快照时点、日频取 trade_date、实时取 envelope as_of (1.2748ms)
✔ sectorFlowStampTitle：本地要说清成分股覆盖，不编造 (0.4002ms)
✔ localCoverageNote：只有本地口径才给覆盖行，且用的是全市场口径 (0.2109ms)
✔ reconcileNote：收盘后才有对拍，数字直接取 mismatched (0.2206ms)
✔ isUpstreamValueRow：只有本地口径下没算出来的行才标上游 (0.2904ms)
✔ rowValueHint：缺数据不当 0，上游值给出原因 (0.2886ms)
✔ localGapLabel：已知码翻人话，未知码原样留给日志对照 (0.2029ms)
✔ rowFlowRatio：本地行看 net_flow_ratio，上游行看 net_inflow_pct，都不篡改成 0 (0.2823ms)
✔ 预设恒为预设：即便管理员 can_edit=true (1.1411ms)
✔ 归属只看 can_edit：网页建（user）与 agent 建（agent）都是我的 (0.1757ms)
✔ 别人的公开条目：can_edit=false → 他人 (0.2466ms)
✔ 交易决策支持纯 JSON 与代码围栏，完整保留证据和扩展字段 (1.9908ms)
✔ 数值仓位保持原值，不擅自换算百分比 (0.2608ms)
✔ 理由支持分条输出，保留全部条目 (0.2498ms)
✔ 普通 JSON、散文、截断流和错误类型不误转成卡片 (0.3962ms)
✔ createTurnState：开跑即 streaming，batchId 与时间戳落位 (1.882ms)
✔ text / 旧 delta 都是追加，reset 清空正文与思考 (0.4545ms)
✔ thinking mode=delta 增量拼接 (0.2839ms)
✔ thinking 同一 source_event_id 重放只算一次（delta 幂等） (0.2038ms)
✔ thinking mode=snapshot 整段替换，重复到达结果不变 (0.2012ms)
✔ thinking redacted：只有长度没有正文，标记出来不展示空块 (0.118ms)
✔ tool_call / tool_result 按 call_id 配成一张卡 (1.1577ms)
✔ tool_call 二次补发 input 覆盖旧值（先 start 再 delta） (0.1699ms)
✔ tool_result 失败：status=error，且不把成功文案写进去 (0.1966ms)
✔ tool_result 自带 blocks：结构化卡片跟着结果走，重复到达替换不追加 (0.2799ms)
✔ usage 整体替换不相加，_meta.quota 兜底分项 (0.4403ms)
✔ usage measured=false：不把没报的数写成 0 (0.1431ms)
✔ done.payload.usage 收进用量，正文取 payload.text 兜底 (0.1901ms)
✔ done 不带 text 时保留已流出的正文 (0.1211ms)
✔ 未知 kind 折成一行摘要，同一事件重放只留一行 (0.1921ms)
✔ 未知 kind 不污染正文、不改变状态（白屏兜底） (0.154ms)
✔ progress：message 优先，phase 翻人话 (0.1224ms)
✔ cancel 先变「正在中断」，error 带 cancelled 落终态 (0.0991ms)
✔ error 的 timed_out 与 cancelled 分开，文案不混 (0.0777ms)
✔ 旧 block 协议的 thinking 收进 thinking 字段，trade 卡片去重 (0.1865ms)
✔ end 事件不动状态（终态已由 done/error 定） (0.0889ms)
✔ IDLE_TURN 不被归约污染（共享常量只读） (0.096ms)
✔ toolResultText 把 ACP content block 数组收成纯文本 (0.0932ms)
✔ done 时仍没有结果的工具卡收成「未回传」，不再转圈 (0.1772ms)
✔ 服务端补的终态 tool_result 走同一条配对路径，不重复开卡 (0.1878ms)
✔ 迟到结果到达后清除 unreported 标记 (0.1179ms)
✔ 终态之后才到的 tool_call 也立即收尾（乱序兜底） (0.0895ms)
✔ 合组摘要：总数 + 按首次出现顺序的名字×次数 (0.3118ms)
✔ 合组摘要：名字超过上限用「…」收掉，但总数仍是全量 (0.1231ms)
✔ 合组摘要：有工具在跑 → 组头露出正在跑的那个名字 (0.0972ms)
✔ 合组摘要：没在跑但有失败 → error；全完成 → ok (0.1559ms)
✔ 合组摘要：标题优先于 name（适配器给的人话） (0.1395ms)
✔ 合组摘要：空轮次返回零值（调用方据此不渲染） (0.094ms)
ℹ tests 210
ℹ suites 0
ℹ pass 210
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
ℹ duration_ms 612.8209

EXIT_CODE=0
```
