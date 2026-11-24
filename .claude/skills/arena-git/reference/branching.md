# 分支模型

> 事实来源：`CONTRIBUTING.md`「分支与 commit 规范」「PR 流程」。本页只写判断。

## 两条长分支

| 分支 | 角色 | 谁能推 |
|---|---|---|
| `main` | 生产，永远可发布 | 只从 `develop` 合入 |
| `develop` | 集成分支，PR 默认目标 | 通过 PR squash 合入 |

## 短分支命名

| 前缀 | 用途 | 例子 |
|---|---|---|
| `feature/<slug>` | 新功能 | `feature/chat-presence-ack` |
| `fix/<slug>` | 修 bug | `fix/ci-green` |
| `chore/<slug>` | 杂事 | `chore/bump-deps` |
| `docs/<slug>` | 纯文档 | `docs/skills-plan` |
| `refactor/<slug>` | 重构 | `refactor/split-matcher` |
| `test/<slug>` | 补测试 | `test/matcher-t2` |
| `<GitHub 用户名>/<slug>` | 并行开发（本仓库常用） | `BBcactus/item-196` |

- slug 只能小写字母 / 数字 / 点 / 下划线 / 连字符，首字符是字母或数字。
- 合并临时分支（`merge-129` / `merge/130b`）允许存在，合完就删。

## 判据

- 名字里**不该**出现 `test` / `tmp` / `new` / `wip` 这种无信息词。
- 一个分支只做一件事；做两件事就拆两个 PR。
- 不 force-push 共享分支（`develop` / `main` / 别人的分支）。

跑 `bash .claude/skills/arena-git/scripts/branch-name.sh` 校验当前分支。
