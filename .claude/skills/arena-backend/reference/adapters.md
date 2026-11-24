# 新增数据源 / 适配器

> 正文：`docs/data-source-adapter.md` 的「二、六步接入」与「三、15 个 Port 的字段契约」。
> **以那份为准**，本页只做「六步现在到哪一步」的检查清单。

## 三层

```
domain/<ctx>/ports.py      # Port：Protocol，纯 Python
infrastructure/.../adapter  # Adapter：实现 Port，一个源一个类
infrastructure/.../registry # 注册表：source 名 → Adapter
```

## 六步（逐条问答）

| 步 | 动作 | 完成判据 |
|---|---|---|
| 1 | 复制模板到 `infrastructure/<源>/` | 目录里只有一个新 adapter 文件 |
| 2 | 填方法实现 Port | 每个方法都有超时 / 重试 / 空结果分支 |
| 3 | 登记到注册表 | `source` 名能被 `settings` 选中 |
| 4 | 配 `app/core/config.py` 的 Settings | 不散写 `os.environ` |
| 5 | 跑 conformance 测试 | `pytest tests/.../test_<port>_conformance.py` 全绿 |
| 6 | 起服务验端点 | 对应只读接口 200，`smoke.py` 通过 |

## 三条写死的口径（见 doc「三条写死的口径」）

1. 空结果 vs 缺少数据要能区分（写 gap，不当 0）。
2. 单位：ratio 0.2 = 20%；金额元；股数股；百分比不混。
3. 双时间戳 `as_of` + `ingested_at` 都由 adapter 填好。

## 判据

- 一个源一个 adapter，不在 adapter 里写业务规则。
- 降级链（主源失败切备源）在注册表层配，不写在 adapter 里。
- 新增 Port 才需要动 `domain/ports.py`；只是换源/加源不需要。

## 自检

```bash
python .claude/skills/arena-backend/scripts/check-layering.py
cd backend && <venv python> -m pytest tests -q -rs -k conformance
```
