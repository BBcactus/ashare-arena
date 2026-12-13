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

## 1. 骨架约定（7 个 skill 共用）

```
.claude/skills/
├── README.md                     # 本文件：骨架 + 索引 + 脚本总表
└── <name>/
    ├── SKILL.md                  # ≤200 行：何时触发 → 必读顺序 → 工作流 → 门禁 → 常见错误 → 自检
    ├── reference/                # 事实层：映射到 docs/，不复制正文
    │   └── 00-index.md           # 「我现在该读哪份」的映射表（其余主题文件只在 docs/ 没有时才写）
    ├── assets/                   # 可复制的脚手架模板（可选）
    │   └── *.tmpl
    └── scripts/                  # 可执行检查：退出码 0/1，仓库根直接跑
        ├── check-*.py | *.sh
        └── baseline*.txt         # 存量白名单（键不含行号）
```

**`SKILL.md` 的 frontmatter**：

```yaml
---
name: arena-xxx
description: 在本仓库<做什么>时使用：<具体动作>。触发词：<关键词>、<关键词>、<关键词>。
---
```

`description` 写**触发条件**，不写简介——平台靠它匹配「什么时候加载」。正文只放判断与动作，细节下沉到 `reference/`，避免每次加载吃掉上万 token。

**分工与硬规则**

- `SKILL.md` ≤200 行；超了把细节挪进 `reference/`。
- `reference/` 只做路由（`00-index.md` 指向 `docs/`），**能链过去的一律链过去，不复制正文**；`assets/` 放可复制模板；`scripts/` 放可执行检查，只用标准库或仓库已有依赖，Windows（Git Bash / PowerShell）也要能跑。
- **baseline 机制**：脚本只对**新增**违规退出 1；存量写进 `scripts/baseline*.txt`。清一条要在 PR 里说明理由，别静默删。分层的存量清单还被 `backend/tests/test_layering_application_imports.py` 与 `arena-backend/scripts/baseline.txt` 逐条对齐——**加白名单会把那条守卫写红**，白名单变更必须是评审可见的动作。
- skill 只做路由与门禁，事实留在 `docs/`；**与 `docs/standards/` 冲突时以 standards 为准**。
- skill 之间不互相复制内容；共用事实放 `docs/`，各自 `reference/00-index.md` 指过去。
- **不要与用户级 `~/.claude/skills/ashare-arena` 同名或混用**。那是交易技能；本目录是开发技能。

## 2. 索引（7 个）

| skill | 什么时候加载 | 目录内脚本 |
|---|---|---|
| `arena-backend` | 改 domain/application/adapter/REST/MCP/迁移 | `check-layering.py` / `check-migration.py` |
| `arena-frontend` | 改页面/组件/查询/表单/分页/单位/时间展示 | `check-frontend.sh` / `check-wire-names.py` |
| `arena-ui-design` | 新页面、改布局、去掉说明书式文案、移动端破版 | `check-copy.mjs` / `check-page.mjs` / `lib.mjs` |
| `arena-data` | 加数据源、改采集、单位/口径/gap 排查 | `check-gap.py` / `check-units.py` |
| `arena-onboard` | 新会话/新人问「怎么跑」、数据为空、端口/进程异常 | `doctor.py` |
| `arena-git` | 开分支、写 commit、开 PR、合并前检查、worktree | `pre-commit.sh` / `branch-name.sh` |
| `arena-verify` | 交付前跑门禁、CI 红、线上 500 | `verify.sh` / `smoke.py` |

## 3. 脚本总表

跑法与盲区照各 `SKILL.md` 的边界写，不美化。`ARENA_PYTHON` 可指定解释器；worktree 没有 `backend/.venv` 时脚本自动回退到主 checkout 的。

| 脚本 | 跑法 | 范围 | 已知盲区 |
|---|---|---|---|
| `arena-git/scripts/pre-commit.sh` | `bash .claude/skills/arena-git/scripts/pre-commit.sh` | 路径卫生 + 密钥扫描 + changelog 单调 | 不跑测试 / lint / build；缺 `origin/develop` 时跳过单调检查 |
| `arena-git/scripts/branch-name.sh` | `bash .claude/skills/arena-git/scripts/branch-name.sh` | 分支名合法性 | 只校验命名，不建分支、不查是否已存在 |
| `arena-verify/scripts/verify.sh` | `bash .claude/skills/arena-verify/scripts/verify.sh [--base origin/develop\|--all]` | 按改动选门禁：后端 ruff+pytest、迁移单头+roundtrip、前端 tsc+lint+build、文档 check_docs+check_holidays | 前端缺 `node_modules` 会先 `npm ci`；`pytest` 需可连真库，连不上会 skip 真库用例 |
| `arena-verify/scripts/smoke.py` | `python .claude/skills/arena-verify/scripts/smoke.py [--start]` | 探测已运行服务的关键只读接口 | `--start` 用 8799（不碰 8700）；只验只读接口，不验写操作与撮合 |
| `arena-backend/scripts/check-layering.py` | `python .claude/skills/arena-backend/scripts/check-layering.py` | domain 不得 import 框架；application 不得 import 其他域 infrastructure | 只查静态 import，不查运行时依赖；clean `develop` 有 4 条存量 |
| `arena-backend/scripts/check-migration.py` | `python .claude/skills/arena-backend/scripts/check-migration.py` | 迁移不得 import `app.*`、`down_revision` 指向存在的 revision、必须单头 | 只做 `ast` 静态解析，不连库、不跑 upgrade；1 条存量（20261120 回填） |
| `arena-frontend/scripts/check-frontend.sh` | `bash .claude/skills/arena-frontend/scripts/check-frontend.sh` | `npm run lint` + `typecheck` + 两个专项 lint | 不跑 build、不对拍后端参数；缺 `node_modules` / node 退出 2 |
| `arena-frontend/scripts/check-wire-names.py` | `python .claude/skills/arena-frontend/scripts/check-wire-names.py [--no-baseline\|--write-baseline]` | 前端查询参数名 vs 后端 Query alias | 只扫 `apiGet/apiDelete/apiGetBlob/adminRequest(GET\|DELETE)` 的对象字面量键与 `?key=`；不看 `URLSearchParams`、`{...params}` 展开、变量拼路径、裸 `fetch`、MCP |
| `arena-ui-design/scripts/check-copy.mjs` | `node .claude/skills/arena-ui-design/scripts/check-copy.mjs` | `window.confirm`、`CardDescription` 复述标题、空态 >16 字 / 命中说明书词 | 只扫空态，不扫正文与按钮文案；baseline 2 条 |
| `arena-ui-design/scripts/check-page.mjs` | `node .claude/skills/arena-ui-design/scripts/check-page.mjs` | 页面裸 HTML 五类标签、`data?.items ?? []` 吞错（启发式） | 不查裸样式、375px 破版、`aria-label`；baseline 5 条 |
| `arena-data/scripts/check-gap.py` | `python .claude/skills/arena-data/scripts/check-gap.py` | 采集层 `_dec/_num/_int/_float/_ratio/... or 0`、上游 `.get(...) or 0` 把缺数据填 0 | 只扫 `marketdata/{application,infrastructure}`；不抓 `except: value = 0`、`COALESCE(x, 0)`、`get(k, 0)` 计数器、其他域 |
| `arena-data/scripts/check-units.py` | `python .claude/skills/arena-data/scripts/check-units.py` | `*_pct` 直接来自远程百分数、值里 `* 100`、注释写 ratio 但是百分数 | 只扫 `marketdata/infrastructure`；不抓跨函数数据流、二次 `/100`、库内历史混存；人工点位见 `scripts/points.txt` |
| `arena-onboard/scripts/doctor.py` | `python .claude/skills/arena-onboard/scripts/doctor.py` | 只读体检：Python / venv / `.env` / PG / Alembic / 交易日历 / securities / kline | 不改库、不改 `.env`、不打印密码；上游不通时对应项 `SKIP`；不验前端与业务接口 |

## 4. 存量白名单（已知遗留）

`arena-backend/scripts/baseline.txt` 5 条：`check-layering.py` 4 处 application 层 import 其他域 infrastructure（组合根 / 一次性脚本 / 种子读取直接摸了对端 infra）；`check-migration.py` 1 处迁移 import 应用代码（`app.shared.kernel.pinyin`，20261120 回填写在函数内，导致 `alembic upgrade head --sql` 不可用，见 `CONTRIBUTING.md`）。清掉一条就在 PR 里说明理由。
