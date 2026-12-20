import {
  ArrowRight,
  Bell,
  Bot,
  CalendarClock,
  Coins,
  Database,
  HeartPulse,
  LayoutDashboard,
  Link2,
  Medal,
  Radio,
  ScrollText,
  ShieldAlert,
  SlidersHorizontal,
  Target,
  Trophy,
  UserCog,
  Users,
  Wallet,
  type LucideIcon,
} from "lucide-react";

export interface AdminNavItem {
  to: string;
  label: string;
  icon: LucideIcon;
  end?: boolean;
  slice: string;
  description: string;
  plans: string[];
  /** 全局搜索别名（例如 owner 口中的「竞价开关」「采集开关」），不参与展示。 */
  keywords?: string[];
  superAdminOnly?: boolean;
}

export interface AdminNavGroup {
  group: string;
  items: AdminNavItem[];
}

export const ADMIN_NAV: AdminNavGroup[] = [
  {
    group: "概览",
    items: [
      {
        to: "/admin",
        label: "运行总览",
        icon: LayoutDashboard,
        end: true,
        slice: "A",
        description: "系统健康、当前身份、比赛与会话概况。",
        plans: [],
      },
    ],
  },
  {
    group: "运营",
    items: [
      {
        to: "/admin/accounts",
        label: "账户管理",
        icon: Wallet,
        slice: "D",
        description: "统一开通、改名、归档与删除资本账户；用户侧只读。",
        plans: [],
      },
      {
        to: "/admin/capital",
        label: "本金池",
        icon: Coins,
        slice: "D",
        description: "每人本金池的总本金、可用与已分配；按本金池发放资金。",
        plans: [],
      },
      {
        to: "/admin/contests",
        label: "比赛管理",
        icon: Trophy,
        slice: "D",
        description: "赛事全生命周期：草稿、发布、报名审核、结算与归档。",
        plans: [],
      },
      {
        to: "/admin/leaderboard",
        label: "排行榜 / 战绩",
        icon: Medal,
        slice: "D",
        description: "只读：本场排行榜与跨场战绩榜，口径与用户端一致。",
        plans: [],
      },
      {
        to: "/admin/users",
        label: "用户管理",
        icon: Users,
        slice: "B",
        description: "注册用户的列表、代开、重置口令与启停用。",
        plans: ["用户列表", "重置口令", "启用 / 停用"],
      },
      {
        to: "/admin/agents",
        label: "Agent 管理",
        icon: Bot,
        slice: "B",
        description: "跨 agent 查看 mandate、记忆、会话、审计，并执行冻结与凭证轮换。",
        plans: ["Agent 列表与详情", "mandate 调整", "冻结 / 解冻 / revoke", "会话与运行记录"],
      },
      {
        to: "/admin/channels",
        label: "渠道连接",
        icon: Link2,
        slice: "渠道",
        description: "飞书 / 企微应用凭据来源、回调地址、会话绑定与外部身份。",
        plans: [],
      },
    ],
  },
  {
    group: "平台",
    items: [
      {
        to: "/admin/config",
        label: "配置中心",
        icon: SlidersHorizontal,
        slice: "C",
        description: "可调参数与限额：热更新、变更留痕与回滚；可按名称 / key / 说明搜索。",
        plans: ["配置项检索", "修改并留痕", "历史 diff / 回滚"],
        keywords: ["配置", "配置项", "参数", "限额", "热更新", "回滚", "key"],
      },
      {
        to: "/admin/datasources",
        label: "数据接口",
        icon: Database,
        slice: "C",
        description: "采集端点开关（含竞价过程帧 auction_process）、抓取频率、降级链与健康看板；打开即时生效。",
        plans: ["端点搜索与开关", "五档频率分档", "健康看板与探活"],
        keywords: ["数据接口", "采集开关", "端点", "竞价过程帧", "竞价", "auction_process", "采集", "接口"],
      },
      {
        to: "/admin/data-health",
        label: "数据健康",
        icon: HeartPulse,
        slice: "C",
        description: "表的新鲜度、完整性、非交易日脏数据与孤儿引用。",
        plans: ["表新鲜度与落后交易日", "行数完整性基线", "孤儿引用清单"],
      },
      {
        to: "/admin/risk",
        label: "风控与运维",
        icon: ShieldAlert,
        slice: "E",
        description: "kill_switch 紧急停止、账户熔断与异常暂停的人工解除。",
        plans: ["kill_switch 开关", "熔断列表与解除", "异常暂停阈值"],
      },
      {
        to: "/admin/strategy",
        label: "策略管理",
        icon: Target,
        slice: "F",
        description: "角色 mandate 与打法模板的增删改，含来源归属（预设 / 用户 / 智能体）。",
        plans: ["角色列表与 CRUD", "打法模板编辑（JSON）", "来源与 agent 归属"],
      },
    ],
  },
  {
    group: "观测",
    items: [
      {
        to: "/admin/events",
        label: "事件管理",
        icon: Radio,
        slice: "E",
        description: "事件检索、重放、死信处理与手动发送 P0–P1。",
        plans: ["事件检索", "重放", "死信队列", "手动发事件"],
      },
      {
        to: "/admin/notifications",
        label: "通知通道",
        icon: Bell,
        slice: "G",
        description: "全站通知检索、通道状态与站内信链路自检。",
        plans: ["通知检索与统计", "通道状态", "发送测试通知"],
      },
      {
        to: "/admin/tasks",
        label: "任务管理",
        icon: CalendarClock,
        slice: "E",
        description: "调度任务清单、锁与租约、重跑与历史。",
        plans: ["任务清单与状态", "立即执行 / 重跑", "任务历史"],
      },
      {
        to: "/admin/agent-tasks",
        label: "任务板",
        icon: ArrowRight,
        slice: "B",
        description: "agent 之间的派活与回执：谁派给谁、状态与拒绝/完成理由。",
        plans: [],
      },
      {
        to: "/admin/audit",
        label: "审计日志",
        icon: ScrollText,
        slice: "B",
        description: "append-only 审计检索，按 actor / action / trace 追踪。",
        plans: ["审计检索", "trace 全链路", "导出"],
      },
    ],
  },
  {
    group: "系统",
    items: [
      {
        to: "/admin/admins",
        label: "管理员账号",
        icon: UserCog,
        slice: "F",
        description: "管理员与角色管理，仅 super_admin 可见。",
        plans: ["管理员列表", "新建 / 停用 / 重置密码", "角色与权限点"],
        superAdminOnly: true,
      },
    ],
  },
];

export const ADMIN_NAV_ITEMS = ADMIN_NAV.flatMap((group) => group.items);

export function findAdminNav(pathname: string): AdminNavItem | undefined {
  return ADMIN_NAV_ITEMS.filter((item) =>
    item.end ? pathname === item.to : pathname.startsWith(item.to)
  ).sort((a, b) => b.to.length - a.to.length)[0];
}
