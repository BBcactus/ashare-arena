import { useQuery } from "@tanstack/react-query";
import {
  Activity,
  ArrowRight,
  CalendarClock,
  Database,
  ShieldCheck,
  Trophy,
  Users,
  type LucideIcon,
} from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";

import { ADMIN_NAV_ITEMS } from "@/components/admin/admin-nav";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { apiGet } from "@/lib/api";
import {
  adminMeQueryOptions,
  fetchHealth,
  listAdminSessions,
} from "@/lib/admin-api";
import { CONTEST_STATUS_LABEL, labelOf } from "@/lib/labels";

interface ContestSummary {
  id: number;
  name: string;
  status: string;
  start_date: string;
  end_date?: string | null;
}

interface ContestList {
  items: ContestSummary[];
  count: number;
}

/* 状态中文名用 `lib/labels.ts` 的 `CONTEST_STATUS_LABEL`：这里以前另写了一份，
   键还是旧的 `pending`，导致 draft/published/applying/settling/archived 裸露英文。 */

/**
 * 切片进度：与 `admin-nav.ts` 的 slice 编号一一对应。
 * 状态以实际交付为准——已交付的别再挂「待建设」，未做的收敛到最后一条。
 */
const SLICES = [
  {
    key: "A",
    title: "认证底座",
    detail: "登录 / 会话 / 改密 / 路由守卫",
    done: true,
  },
  {
    key: "B",
    title: "只读运营台",
    detail: "Dashboard / Agent 只读 / 审计只读检索",
    done: true,
  },
  {
    key: "C",
    title: "配置与数据接口",
    detail: "配置中心 / 数据接口",
    done: true,
  },
  {
    key: "D",
    title: "比赛与账户",
    detail: "比赛全流程 / 账户管理",
    done: true,
  },
  {
    key: "E",
    title: "事件 / 任务 / 风控",
    detail: "事件管理 / 任务管理 / kill_switch 与熔断解除",
    done: true,
  },
  {
    key: "F",
    title: "账号与策略",
    detail:
      "管理员账号 / 审计 trace·导出·来源 IP / 龙头识别打分卡（候选池）/ Role·Playbook 管理",
    done: true,
  },
  {
    key: "G",
    title: "通知通道",
    detail: "通知通道（站内信 ✅ 投递+管理端 / 邮件短信待做）",
    done: true,
  },
  {
    key: "—",
    title: "待建设",
    detail: "watch 自选 · listener 运维化 · 行情遗留与 CI · 优化项",
    done: false,
  },
];

function StatCard({
  title,
  icon: Icon,
  children,
}: {
  title: string;
  icon: LucideIcon;
  children: ReactNode;
}) {
  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
        <CardTitle className="text-sm font-medium text-muted-foreground">
          {title}
        </CardTitle>
        <Icon className="h-4 w-4 text-muted-foreground" />
      </CardHeader>
      <CardContent>{children}</CardContent>
    </Card>
  );
}

export function AdminDashboardPage() {
  const { data: principal } = useQuery(adminMeQueryOptions);
  const health = useQuery({
    queryKey: ["admin", "health"],
    queryFn: fetchHealth,
    refetchInterval: 30_000,
  });
  const contests = useQuery({
    queryKey: ["admin", "contests-overview"],
    queryFn: () => apiGet<ContestList>("/contests", { limit: 20 }),
    retry: 1,
  });
  const sessions = useQuery({
    queryKey: ["admin", "sessions"],
    queryFn: listAdminSessions,
  });

  const contestItems = contests.data?.items ?? [];
  const running = contestItems.filter((item) => item.status === "running").length;
  const activeSessions = (sessions.data?.sessions ?? []).filter(
    (item) => !item.revoked_at && new Date(item.idle_expires_at) > new Date()
  );

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">运行总览</h1>
      </div>

      {health.isError && (
        <Alert variant="destructive">
          <ShieldCheck className="h-4 w-4" />
          <AlertTitle>后端未连通</AlertTitle>
          <AlertDescription>{(health.error as Error).message}</AlertDescription>
        </Alert>
      )}

      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard title="系统健康" icon={Activity}>
          {health.isLoading ? (
            <Skeleton className="h-7 w-20" />
          ) : health.data?.ok ? (
            <div className="space-y-1">
              <Badge>正常</Badge>
              <p className="text-xs text-muted-foreground">
                {health.data.app} · {health.data.env}
              </p>
            </div>
          ) : (
            <div className="space-y-1">
              <Badge variant="destructive">异常</Badge>
              <p className="text-xs text-muted-foreground">健康检查未通过</p>
            </div>
          )}
        </StatCard>

        <StatCard title="当前身份" icon={Users}>
          <p className="text-lg font-semibold">
            {principal?.admin.display_name || principal?.admin.username || "—"}
          </p>
          <p className="text-xs text-muted-foreground">
            {principal?.role.name || "—"} · {principal?.permissions.length ?? 0} 个权限点
          </p>
        </StatCard>

        <StatCard title="比赛" icon={Trophy}>
          {contests.isLoading ? (
            <Skeleton className="h-7 w-16" />
          ) : contests.isError ? (
            <p className="text-sm text-muted-foreground">数据未取到</p>
          ) : (
            <div className="space-y-1">
              <p className="text-lg font-semibold">{contests.data?.count ?? 0} 场</p>
              <p className="text-xs text-muted-foreground">{running} 场进行中</p>
            </div>
          )}
        </StatCard>

        <StatCard title="我的活跃会话" icon={CalendarClock}>
          {sessions.isLoading ? (
            <Skeleton className="h-7 w-12" />
          ) : sessions.isError ? (
            <p className="text-sm text-muted-foreground">数据未取到</p>
          ) : (
            <div className="space-y-1">
              <p className="text-lg font-semibold">{activeSessions.length} 个</p>
              <p className="text-xs text-muted-foreground">
                {activeSessions.find((item) => item.current)?.ip || "当前设备"}
              </p>
            </div>
          )}
        </StatCard>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>权限点</CardTitle>
          </CardHeader>
          <CardContent>
            <div className="flex flex-wrap gap-1.5">
              {(principal?.permissions ?? []).map((permission) => (
                <Badge key={permission} variant="outline" className="font-mono text-xs">
                  {permission}
                </Badge>
              ))}
              {principal?.permissions.length === 0 && (
                <p className="text-sm text-muted-foreground">无授权</p>
              )}
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>切片进度</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2">
            {SLICES.map((slice) => (
              <div
                key={slice.key}
                className="flex items-center justify-between gap-3 rounded-md border px-3 py-2"
              >
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium">
                    {slice.key} · {slice.title}
                  </p>
                  <p className="truncate text-xs text-muted-foreground">{slice.detail}</p>
                </div>
                <Badge variant={slice.done ? "default" : "secondary"}>
                  {slice.done ? "已交付" : "待建设"}
                </Badge>
              </div>
            ))}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>快捷入口</CardTitle>
        </CardHeader>
        <CardContent>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            {ADMIN_NAV_ITEMS.filter((item) => !item.end).map((item) => (
              <Link
                key={item.to}
                to={item.to}
                className="flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm transition-colors hover:bg-accent"
              >
                <span className="flex min-w-0 items-center gap-2">
                  <item.icon className="h-4 w-4 shrink-0 text-muted-foreground" />
                  <span className="truncate">{item.label}</span>
                </span>
                <Badge variant="outline">切片 {item.slice}</Badge>
                <ArrowRight className="h-4 w-4 shrink-0 text-muted-foreground" />
              </Link>
            ))}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>最近比赛</CardTitle>
        </CardHeader>
        <CardContent className="space-y-2">
          {contests.isLoading ? (
            <>
              <Skeleton className="h-10 w-full" />
              <Skeleton className="h-10 w-full" />
            </>
          ) : contests.isError ? (
            <Alert>
              <Database className="h-4 w-4" />
              <AlertTitle>比赛数据未取到</AlertTitle>
              <AlertDescription>{(contests.error as Error).message}</AlertDescription>
            </Alert>
          ) : contestItems.length === 0 ? (
            <p className="text-sm text-muted-foreground">暂无比赛。</p>
          ) : (
            contestItems.slice(0, 5).map((contest) => (
              <div
                key={contest.id}
                className="flex items-center justify-between gap-3 rounded-md border px-3 py-2"
              >
                <div className="min-w-0">
                  <p className="truncate text-sm font-medium">{contest.name}</p>
                  <p className="text-xs text-muted-foreground">
                    {contest.start_date}
                    {contest.end_date ? ` → ${contest.end_date}` : ""}
                  </p>
                </div>
                <Badge variant="secondary">
                  {labelOf(CONTEST_STATUS_LABEL, contest.status)}
                </Badge>
              </div>
            ))
          )}
        </CardContent>
      </Card>
    </div>
  );
}
