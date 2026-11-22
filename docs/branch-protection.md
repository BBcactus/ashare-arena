---
title: 分支保护配置
aliases: [Branch Protection, 分支保护, Rulesets]
status: living
updated: 2026-11-23
tags: [doc/reference, domain/shared]
code_anchor: [.github/workflows/ci.yml, .github/CODEOWNERS]
---

# 分支保护配置

> 分支保护是 **GitHub 仓库设置，不在代码里**，仓库无法自我配置。本文记录「该怎么配」，由 owner 在 GitHub 上照着手动开启。
> 为什么必须配：仓库公开后，PR 来自不认识的账号，**CI 门禁是唯一的自动化防线**；只靠「记得先跑测试」不可靠。

## 1. 配置入口

- 单分支规则：`Settings → Branches → Add branch protection rule`
- 或统一用 Rulesets：`Settings → Rules → Rulesets → New ruleset`

两种都行；Rulesets 支持一次覆盖多个分支，推荐。

## 2. `develop` 与 `main` 都要开

| 项 | 值 | 说明 |
|---|---|---|
| Require a pull request before merging | 开 | 禁止直接 push |
| Required approvals | **1** | 开源初期维护者只有一人，1 个即可 |
| Require status checks to pass | 开 | 选 `backend` / `frontend` / `check-docs` |
| Require branches to be up to date before merging | 开 | 避免「绿了但已经落后」 |
| Require conversation resolution | 开 | review 意见必须点掉 |
| Do not allow bypassing the above settings | 开 | owner 也不例外 |
| Allow force pushes | **关** | 禁止改写历史 |
| Allow deletions | **关** | 禁止删分支 |

> `check-docs` 来自 `.github/workflows/docs.yml`，只在 `docs/**` 等路径变更时触发。GitHub 对「路径过滤导致没跑」的 check 会视为通过（skipped），不会阻塞 PR；真正的文档契约校验另有 `ci.yml` 的 backend job 兜底。

## 3. `main` 额外限制

`main` 只接受来自 `develop` 的 PR。GitHub 没有「只允许某源分支」的原生开关，两种落地方式：

1. **Ruleset 的 target 分支模式**：给 `main` 建独立 ruleset，Require a pull request + `Required approvals: 1`，并在团队约定里写明只从 `develop` 合入；直接 push 已被禁，PR 源分支靠人工与 review 把关。
2. **团队约定 + 自动化**：加一个小 workflow 校验 `github.event.pull_request.base.ref == 'main'` 时 `head.ref == 'develop'`，不满足直接 fail（本片未落地，属于后续可选项）。

推荐先用 1，规则简单、不会误挡 hotfix；确有需要再补 2。

## 4. 开完之后怎么验证

1. 用一个非 owner 账号向 `develop` 直接 push → 应被拒。
2. 开一个故意改坏 `backend/app` 的 PR → `backend` check 应红、合并按钮禁用。
3. 开一个只改 `docs/` 的 PR → `check-docs` 应跑（`backend` 也会跑，因为 `ci.yml` 不过滤路径）。

任何一项不符合，说明规则没生效，回设置页核对。
