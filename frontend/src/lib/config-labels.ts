/**
 * 配置中心已知 key 的中文名与说明。
 *
 * 唯一用途是界面展示与后台搜索（配置项列表 / 全局搜索共用）：后端 `listAdminConfig`
 * 仍会返回原始 key 与 description，这里只给常见可调参数补人话名字；未收录的 key
 * 回退显示原始 key。
 */
export const CONFIG_LABELS: Record<string, { name: string; description: string }> = {
  "agent.allow_web": { name: "允许联网搜索", description: "按 agent 独立配置（scope=agent id，缺行=开）；日常在「我的 Agent → 设置 → 联网」改，这里只做兜底。" },
  "agent.local_tools_allowed": { name: "允许本机工具", description: "控制执行端读写文件、执行命令和联网；不影响 MCP 工具。" },
  "risk.default.max_daily_loss_pct": { name: "默认单日亏损上限", description: "触及亏损线后，当日仅可平仓。" },
  "risk.default.max_gross_pct": { name: "默认总仓位上限", description: "持仓市值占账户净值的最高比例。" },
  "risk.default.max_position_pct": { name: "默认单票仓位上限", description: "单只股票占账户净值的最高比例。" },
  "risk.default.max_trades_per_day": { name: "默认每日交易笔数", description: "单个交易日允许的最大交易笔数。" },
  "risk.kill_switch": { name: "紧急停止开关", description: "紧急停止开关（熔断）：由风控与运维统一管理。" },
};
