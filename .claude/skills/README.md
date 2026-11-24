# 项目级 Skill（`.claude/skills/`）

> 给**改这个仓库的 agent** 用的开发技能包。只做路由与门禁，事实仍在 `docs/`。
> 交易技能（给被平台唤醒的 agent 用）在用户级 `~/.claude/skills/ashare-arena`，与本目录是两回事，**不要混用、不要同名**。

## 0. 发现机制：实测结论（item 196 片 2 地基）

**结论：项目内 `.claude/skills/<name>/SKILL.md` 会被 Claude Code 发现。** 不需要装到 home 目录。

实测方式（本机 Windows，Claude Code 2.1.331）。探针 `SKILL.md` 内容：

```markdown
---
name: arena-smoke
description: 仅在验证项目级 skill 发现机制时使用。触发词：arena-smoke、smoke test、发现机制验证。
---

# arena-smoke
smoke test ok
```

```bash
# 1. 开新会话，问它有哪些 skill
$ cd <仓库根>
$ claude -p "列出你当前可用的 skill 名称，每行一个，只列名字，不要解释。特别注意有没有叫 arena-smoke 的。"
...
ashare-arena
arena-smoke          # ← 项目内 skill 出现了
acp-cache
archaeology
...

# 2. 二次确认（名字 + description 都能读到）
$ claude -p "你的可用 skill 里有没有 arena-smoke？只回答 有 或 没有，然后一行写出它的 description。"
有
仅在验证项目级 skill 发现机制时使用。触发词：arena-smoke、smoke test、发现机制验证。
```

- Orca 的 `orca skills list` 只列它自带的 skill（`jira-tickets` / `orca-cli` 等），**不**列项目 skill；但 Orca 派发的 worker 本身就是 Claude Code / Codex，走的是 agent 自己的发现逻辑，所以项目 skill 照样生效。
- 验证完探针已删除；本目录只留真正要用的 skill。

## 1. 骨架（三个 skill 共用）

```
.claude/skills/
├── README.md                     # 本文件：骨架 + 铁律 + 索引
└── <name>/
    ├── SKILL.md                  # ≤200 行：何时触发 → 必读顺序 → 工作流 → 门禁 → 常见错误 → 自检
    ├── reference/                # 事实层：映射到 docs/，不复制正文
    │   ├── 00-index.md           # 「我现在该读哪份」的映射表
    │   └── <topic>.md            # 只在 docs/ 没有、且必须新写时才写
    ├── assets/                   # 可复制的脚手架模板（可选）
    │   └── *.tmpl
    └── scripts/                  # 可执行检查（退出码 0/1，仓库根直接跑）
        └── check-*.py | *.sh
```

**`SKILL.md` 的 frontmatter**：

```yaml
---
name: arena-xxx
description: 在本仓库<做什么>时使用：<具体动作>。触发词：<关键词>、<关键词>、<关键词>。
---
```

`description` 写**触发条件**，不写简介——平台靠它匹配「什么时候加载」。正文只放判断与动作，细节下沉到 `reference/`，避免每次加载吃掉上万 token。

## 2. 铁律（违反就是第二个真相）

1. **skill 只做路由与门禁，事实留在 `docs/`**。能链过去的一律链过去，不复制正文。
2. **与 `docs/standards/` 冲突时以 standards 为准**。skill 只补充「怎么判断、什么时候跑」的动作层。
3. **skill 之间不互相复制内容**。共用的事实放 `docs/`，各自 `reference/00-index.md` 指过去。
4. **`SKILL.md` ≤200 行**。超了就把细节挪进 `reference/`。
5. **脚本只用标准库或仓库已有依赖**，退出码 0/1，Windows（Git Bash / PowerShell）也要能跑。
6. **不要与用户级 `~/.claude/skills/ashare-arena` 同名或混用**。那是交易技能；本目录是开发技能。

## 3. 索引

| skill | 服务谁 | 触发 |
|---|---|---|
| `arena-git` | 所有 agent | 开分支 / 写 commit / 开 PR / 合并前检查 / worktree |
| `arena-verify` | 所有 agent | 交付前跑门禁 / CI 红 / 线上 500 / 不确定该跑什么 |
| `arena-backend` | 改后端的 agent | 改 domain/application/adapter/REST/MCP/迁移 |

后续片（不在本片）：`arena-frontend` / `arena-ui-design` / `arena-data` / `arena-onboard`。新加一个 skill 照第 1 节骨架复制，并更新本表。

## 4. 存量白名单（已知遗留）

`arena-backend/scripts/check-*.py` 在 clean 的 `develop` 上会命中若干历史遗留；本片不改业务代码，
把它们写进 `arena-backend/scripts/baseline.txt`（5 条）：

| 脚本 | 已知存量 | 原因 |
|---|---|---|
| `check-layering.py` | 4 处 application 层 import 其他域 infrastructure | 组合根 / 一次性脚本 / 种子读取直接摸了对端 infra |
| `check-migration.py` | 1 处迁移 import 应用代码（`app.shared.kernel.pinyin`） | 20261120 回填写在函数内；`alembic upgrade head --sql` 因此不可用（见 CONTRIBUTING.md） |

脚本只对**新增**违规退出 1。清掉一条就在 PR 里说明理由，别静默删。

## 5. 怎么跑

```bash
# 分层 / 迁移（仓库任意目录）
python .claude/skills/arena-backend/scripts/check-layering.py
python .claude/skills/arena-backend/scripts/check-migration.py

# 交付前门禁（按改动选命令；--all 全量）
bash .claude/skills/arena-verify/scripts/verify.sh
bash .claude/skills/arena-verify/scripts/verify.sh --all

# 冒烟（探测已运行的服务；--start 自己拉起）
python .claude/skills/arena-verify/scripts/smoke.py

# 提交前（路径卫生 + 密钥 + changelog）
bash .claude/skills/arena-git/scripts/pre-commit.sh

# 分支名
bash .claude/skills/arena-git/scripts/branch-name.sh
```

> 本机 worktree 没有 `backend/.venv`：脚本会自动回退到主 checkout（`git worktree list` 第一项）的
> `backend/.venv`，也可用 `ARENA_PYTHON` 指定解释器。
