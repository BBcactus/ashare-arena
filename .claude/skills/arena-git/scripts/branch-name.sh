#!/usr/bin/env bash
# 分支名校验：只允许「说得清做了什么」的名字。
#
# 规则来源：CONTRIBUTING.md「分支与 commit 规范」——从 develop 切
# `feature/<slug>` / `fix/<slug>` / `hotfix/<slug>`；本仓库并行开发用 `<GitHub 用户名>/<slug>`
# （如 `BBcactus/arena-skill-skeleton`）。`main` / `develop` 是长分支。
#
# 为什么要有这个：分支名是 PR 列表里唯一稳定的人类可读标识；`test` / `tmp` /
# `new` 这种名字合并后无法回溯。这里只做格式门禁，不判断语义。
#
# 用法：
#   bash .claude/skills/arena-git/scripts/branch-name.sh              # 查当前分支
#   bash .claude/skills/arena-git/scripts/branch-name.sh fix/xxx      # 查指定名
#
# 退出码：0 合法；1 不合法或 detached。
set -uo pipefail

name="${1:-$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo HEAD)}"

if [ "$name" = "HEAD" ]; then
  echo "✗ 当前是 detached HEAD，先切回具名分支" >&2
  exit 1
fi

long_branch='^(main|develop)$'
prefixed='^(feature|fix|hotfix|chore|docs|refactor|test|BBcactus)/[a-z0-9][a-z0-9._-]*$'

if [[ "$name" =~ $long_branch ]]; then
  echo "✓ $name（长分支）"
  exit 0
fi

if [[ "$name" =~ $prefixed ]]; then
  echo "✓ $name（<type>/<slug>）"
  exit 0
fi

if [[ "$name" =~ ^merge[-/_a-z0-9.]+$ ]]; then
  echo "! $name：合并临时分支，确认合并后删除"
  exit 0
fi

cat >&2 <<EOF
✗ 分支名不合法：$name
  合法形式：
    main | develop
    feature/<slug> | fix/<slug> | hotfix/<slug> | chore/<slug> | docs/<slug> | refactor/<slug> | test/<slug>
    <你的 GitHub 用户名>/<slug>   （本仓库并行开发约定，如 BBcactus/item-196）
  slug 只能是小写字母、数字、点、下划线、连字符，且首字符是字母或数字。
EOF
exit 1
