# Alembic 迁移

> 正文：`CONTRIBUTING.md`「门禁」、`backend/CLAUDE.md` §8。本页写「怎么不出事故」。

## 写之前

```bash
cd backend
<venv python> -m alembic heads        # 拿到当前唯一 head，抄下 revision id
```

**`down_revision` 写死成它**，不要依赖 autogenerate 猜、不要写 `None`、不要用元组。
worktree 并行时 head 会变，写死才能保证串在链上。

## 五条硬规矩

| # | 规矩 | 为什么 |
|---|---|---|
| 1 | 历史迁移**只加不改** | 别人已经跑过；改它等于线上 / 本地不同构 |
| 2 | 迁移里**不许 import `app.*`** | `alembic upgrade head --sql` 离线模式要在无 DB 下 import 迁移，import 应用代码会拉 `result.all()` 直接炸 |
| 3 | **必须单头** | 多头时 `alembic upgrade head` 报 `Multiple head revisions` |
| 4 | 回填用**纯 SQL** | 需要纯函数就**复制进迁移文件**（别 import） |
| 5 | 改完跑**降级腿** | `alembic upgrade head` 只跑升级；降级写错（约束名被命名约定补前缀等）永远不会暴露 |

## 第 2 条为什么现在才提上来

它此前只躺在 `docs/changelog.md` 的 20261120 事故记录里：`20261120_e96689f307e0_security_pinyin_and_sector_meta.py`
的 `_backfill_pinyin()` 里 `from app.shared.kernel.pinyin import pinyin_of`，导致
`alembic upgrade head --sql` 不可用。**这是唯一一条存量白名单**，新迁移不许再犯。

## 命令

```bash
cd backend

# 新建
<venv python> -m alembic revision -m "add_xxx"

# 升级 + 单头断言
<venv python> -m alembic upgrade head
heads=$(<venv python> -m alembic heads | wc -l); test "$heads" -eq 1

# 全链往返（upgrade → 逐条 downgrade 回 base → 再 upgrade；自建随机 schema，不碰开发库）
<venv python> -m scripts.alembic_roundtrip_smoke

# 离线 SQL（第 2 条守住才跑得通）
<venv python> -m alembic upgrade head --sql > /tmp/migration.sql
```

## 常见错误

| 报错 | 原因 | 修法 |
|---|---|---|
| `Multiple head revisions` | 两个迁移同父 | 改一个 `down_revision` 串链，跑 `check-migration.py` 确认 |
| `Can't locate revision identified by 'xxx'` | `down_revision` 指向不存在 | `alembic heads` 抄真实 id |
| `Constraint ... does not exist`（downgrade 才炸） | 命名约定把 `check` 名又补了前缀 | 见 item 185；`drop_constraint` 传最终名 |
| `--sql` 报 `ResourceClosedError: This result object ... result.all()` | 迁移 import 了应用代码 | 改纯 SQL / 复制函数进迁移 |
| 迁移跑完表结构不对 | autogenerate 漏了 `server_default` / 索引 | 手写 op，跑 roundtrip 对拍 |

## 自检

```bash
python .claude/skills/arena-backend/scripts/check-migration.py
cd backend && <venv python> -m scripts.alembic_roundtrip_smoke
```
