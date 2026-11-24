# Commit message

> 格式来源：`CONTRIBUTING.md`。本页只补正反例。

## 格式

```
type(scope): 中文描述
```

| 字段 | 取值 |
|---|---|
| `type` | `feat` / `fix` / `chore` / `docs` / `refactor` / `test` |
| `scope` | 领域名：`trading` / `marketdata` / `agent` / `identity` / `competition` / `analysis` / `strategy` / `system` / `notification` / `shared`；跨域用 `docs` / `chore` |
| 描述 | 中文，一句话说清「改了什么、为什么」 |

正文（可选）写**为什么**，不写「改了什么」——diff 已经说了改什么。

## 好例

```
fix(trading): 撮合时盘口年龄闸门漏判停牌股
feat(agent): 工具卡片首帧补终态，turn 收尾兜底
docs(quickstart): 本地快速开始与跨平台启动器
refactor(marketdata): 采集器锁改租约，避免死锁
```

## 坏例

| 坏 | 为什么 |
|---|---|
| `update` | 没有 type/scope，不知道动了哪 |
| `fix: bug` | 没说什么 bug |
| `feat: 改了三个模块` | 不原子；拆开 |
| `fix(trading): Fix the matcher bug` | 中文语境；且没说清现象 |
| `chore: wip` | 半成品不进 `develop` |

## 判据

- 一条 commit 能单独 revert 而不牵连别的功能。
- `git log --oneline` 扫一眼能看出这条分支干了什么。
