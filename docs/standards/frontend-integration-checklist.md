---
title: 前端对接检查清单
aliases: [Integration Checklist, 对接清单, 检查表]
status: stable
updated: 2026-11-24
tags: [doc/reference, domain/frontend, doc/standards]
code_anchor: [frontend/src/lib, docs/standards]
---

# 前端对接检查清单

> **一页纸。每接一个页面 / 一个接口，逐条打勾，再提 PR。**
> 每条都能回答「违反了没有」——没有「注意优雅」这种话。

## 提交前

复制下面整段，把 `[ ]` 改成 `[x]`。

```markdown
## 接口
- [ ] 我调的每个接口，参数名与后端路由签名逐字一致
- [ ] 每个日期参数用的是规范名 `trade_date`（`date` 是历史别名，能跑但新代码不写）
- [ ] 分页参数是 `page`/`page_size`（不是临时自造的 `pageIndex`/`size`）
- [ ] 多值参数用的是重复 key（`?status=a&status=b`），不是逗号拼接
- [ ] 布尔参数发的是 `true`/`false` 字面量
- [ ] 没有把「响应字段名」当「请求参数名」用（响应里叫 `trade_date` 不代表请求能这么传——反过来也一样）

## 类型与单位
- [ ] 每个 `Numeric` 字段在 TS 里是 `string`，没有当 `number` 用
- [ ] 每个数字字段过 `toNumber()` / `format.ts`，没有裸 `.toFixed()` / `.toLocaleString()`
- [ ] 每个比例字段确认是 ratio（乘 100）还是百分数原值（不乘），写在注释里
- [ ] 金额是元、数量是股，没有在后端做万/手换算

## 时间
- [ ] 每个时间字段走 `time.ts`，显示为北京时间
- [ ] 没有 `iso.slice(11, 16)` / `iso.slice(0, 10)`
- [ ] 没有 `new Date(str).toLocaleString()`
- [ ] `trade_date` 原样显示，没有 `new Date()` 解析
- [ ] `first_seal`（`"HH:mm:ss"`）没有当时区转换
- [ ] 页面标了「数据时间」（`as_of` / 截止到哪天），用户能判断新鲜度

## 标签
- [ ] 每个枚举都有中文 label，页面上没有裸 code
- [ ] label 从 `labels.ts` 取，页面里没有本地 `*_LABEL` 定义
- [ ] 用的是 `labelOf(MAP, value)`，不是 `MAP[value]`
- [ ] 原始 code 保留在 `title` 或小字里
- [ ] 未知值原样显示，不出现 `undefined`

## 状态
- [ ] 加载态：`TableSkeleton` 或等价骨架，不是白屏
- [ ] 空态：`EmptyState` + 「还没有<对象>」文案（不带句号）
- [ ] 错误态：`ErrorState` + 重试，错误文案来自 `(err as Error).message`
- [ ] 没有 `data ?? []` 把错误变成空态
- [ ] 没有 `catch {}` 吞异常
- [ ] 后端给了 `gap` 字段的，显示它，不吞成空态
- [ ] 真 0 显示 `0.00`，不是 `-`

## 交互
- [ ] 「新建」按钮是 `新建<对象>` + `<Plus />`（不写 className）+ `size="sm"`，在右上角
- [ ] 弹窗提交按钮是「创建」（新建）/「保存」（编辑）/「确认」（确认），不是「新建」（`npm run lint` 已自动查）
- [ ] 每个 `size="icon"` 按钮都有 `aria-label` + `Tooltip`（`aria-label` 已自动查；`Tooltip` 仍靠人眼）
- [ ] 危险操作（删除/熔断）是 `variant="destructive"` + `Dialog` 二次确认
- [ ] 没有 `window.confirm`
- [ ] 表单错误在输入框下方，带 `aria-invalid` + `aria-describedby`
- [ ] 表格数字列 `text-right tabular-nums`

## 门闸
- [ ] `cd backend && .venv/Scripts/python.exe ../scripts/check_docs.py` 通过
- [ ] `cd frontend && npx tsc --noEmit` 通过
- [ ] `cd backend && .venv/Scripts/python.exe -m pytest tests/test_labels_inventory.py` 通过
```

## 怎么核对参数名（贴出来看）

**不要凭印象。跑这两条，把输出贴进 PR。**

```bash
# 1. 后端声明了什么（wire 名看 alias）
cd backend && .venv/Scripts/activate
python -c "
import ast, pathlib
for p in sorted(pathlib.Path('app').rglob('routes.py')):
    t = ast.parse(p.read_text(encoding='utf-8'))
    for n in ast.walk(t):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in n.decorator_list:
                if isinstance(d, ast.Call) and getattr(d.func, 'attr', '') in ('get','post','put','patch','delete'):
                    print(p, d.func.attr.upper(), d.args[0].value, '->', n.name)
"

# 2. 前端传了什么
grep -rn 'apiGet<\|apiPost<\|apiPatch<\|apiPut<\|apiDelete<' frontend/src/lib | grep -o '"[^"]*"' | sort -u
```

**逐条比**：第 2 条里出现的每个路径，在第 1 条里找到对应端点；然后**打开那个 handler**，看形参上的 `Query(alias=...)`——**alias 优先于形参名**。

## 三个最容易犯的错（真实发生过的）

| 错 | 症状 | 为什么难发现 |
|---|---|---|
| 参数名与后端 `Query(alias=)` 不一致 | HTTP 200，数据是默认值（今天 / 第 1 页） | FastAPI 静默忽略未知参数 |
| 把 `Decimal` 字段当 `number` 调 `.toFixed()` | 生产白屏（`e282b2e`） | 开发环境 `tsc` 不报（`types.ts` 写错了） |
| 用 `iso.slice(11,16)` 显示时间 | 少 8 小时，显示 `01:25` 而非 `09:25` | 代码「看起来对」，且对 `+08:00` 恰好对、对 `+00:00` 错 |

**第四条（2026-11-23 新增）**：**同一个字段名，两张表两种单位**。`turnover_pct`（ratio）与 `candidates.turnover`（百分数原值）差 100 倍；`/market/search` 同一个响应里 `change_pct` 在 `stocks[]` 是 ratio、在 `indexes[]` 是百分数。**没有任何编译期或运行期信号**，只能查 [api-contract](api-contract.md) §5.2。

## 这张表由什么保证

清单本身靠**人工勾**，但下面这些**已经被机器守着**：

| 检查项 | 自动化方式 | 状态 |
|---|---|---|
| 参数名一致（前端写的键必须被后端声明） | `backend/tests/test_query_param_contract.py:286` `test_frontend_query_keys_are_declared_by_backend` | ✅ 已生效 |
| 日期参数双名都收 | `backend/tests/test_query_param_contract.py:94` `test_every_date_parameter_accepts_both_names` | ✅ 已生效 |
| 冲突日期显式 422 | `backend/tests/test_query_param_contract.py:47` `test_resolve_rejects_conflicting_names` | ✅ 已生效 |
| 标签全集（事件 / 审计 / 权限 / 通知 / 前端 `labels.ts`） | `backend/tests/test_labels_inventory.py`（11 个测试） | ✅ 已生效 |
| 文档 frontmatter 与代码锚点 | `scripts/check_docs.py` | ✅ 已生效 |
| Decimal 字段 TS 声明为 `string` | 类型对拍测试 | ⬜ 待实现 |
| 前端不再新写 `date` | `grep -rn 'date=' frontend/src/lib` 为空 | ⬜ 待实现 |
| 时间走 `time.ts` | `frontend/scripts/lint-time-usage.mjs`（禁 `toLocale*` / 时间串切片，0 违规） | ✅ 已生效 |
| 图标按钮有 `aria-label` | `frontend/scripts/lint-ui-standards.mjs`（46/46；`asChild` 也要写在 `<Button>` 上） | ✅ 已生效 |
| 页面里不再新写 `Record<string,string>` 的 `*_LABEL` | `test_labels_inventory.py` 第 6 层 | ⬜ 待实现 |
| 三件套齐全 | 代码评审清单（本页） | ✅ 现在就能用 |

清单里凡是标了 ✅ 的，**PR 描述里要贴执行结果**；标 ⬜ 的，等对应测试落地后同样要贴。

> **为什么「参数名一致」这条最重要**：它是**唯一一条能在合并前挡住「数据静默错误」的门闸**。其它几条最多让代码丑或让类型不对；这条不挡，就是「URL 看起来对、数据永远是旧的」。`bac7e03` 和 `96` 号切片都是它的受害者。
