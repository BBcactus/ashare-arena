## 改了什么

## 为什么

## 怎么验证

<!-- 贴门禁原始输出，别只说「跑过了」 -->

## 影响哪些域

<!-- backend/app/ 下的九领域：marketdata / trading / identity / agent / competition / analysis / strategy / system / notification -->

---

合并前自检：

- [ ] `pytest tests -q` 全绿（贴数量）
- [ ] `ruff check app tests` 干净
- [ ] `ruff check scripts` 干净（CI 不覆盖，本地验收）
- [ ] `alembic heads` 单头
- [ ] `python scripts/check_docs.py` 0 error 0 warning
- [ ] `python scripts/check_holidays.py` 0 error（休市表年份覆盖 / 格式 / 预估年份）
- [ ] 改了前端则 `npx tsc -b --noEmit` + `npm run build` 通过
- [ ] 改了 API / 数据模型 / MCP 工具则同步了 `docs/`
