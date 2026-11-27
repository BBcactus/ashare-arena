# MCP 工具

> 正文：`docs/tool-descriptions.md`（七段模板）、`docs/mcp-tools.md`（全量工具清单，数字以该文档与 `test_mcp_tools_inventory.py` 为准）、
> `CLAUDE.md` §6「新增 MCP 工具」。本页只写「必须返回什么」。

## 位置

- 用例在各自领域 `api/` 暴露。
- 统一在 **`agent` 领域**注册进 MCP Server（`app/agent/.../mcp_server`）。
- 不要在前端 `api/` 里另写一份——REST 与 MCP 并行但**不混用**（见 `docs/api-reference.md`）。

## 返回契约

每个工具返回统一四元组：

```python
{
  "fact":     {...},     # 数字 / 结论
  "gap":      [...],     # 缺什么（缺就写，别当 0）
  "evidence": [...],     # 数据来源 / 原始字段 / trace 线索
  "as_of":    "2026-11-25T09:30:00+08:00",  # 数据本身的时点
}
```

- `as_of` 用 `to_beijing_iso`。
- 工具描述按 `docs/tool-descriptions.md` 的七段模板写：**描述 = prompt**，agent 只看描述决定怎么用。
- 文档从代码生成，改工具顺手改描述。

## 交易 6 工具

下单类工具与券商柜台对齐（`docs/mcp-tools.md`）。**下单 = 入队非成交**，撮合由 matcher 每 3 秒扫。
不要在下单工具里直接改账户余额。

## 判据

- 工具名 `动词_名词`，全局唯一。
- 只读工具不产生写事件；写工具必须落审计（append-only + `trace_id`）。
- 权限：owner 指令 full / 平台事件 held 不可下单（见 `docs/agent-listener.md`）。

## 自检

- [ ] 返回四元组齐全，`as_of` 是北京时区 ISO
- [ ] 描述按七段模板，能从描述判断「什么时候调、返回什么」
- [ ] 写操作有 `trace_id` + 审计
- [ ] 没在前端 REST 里重写一份
