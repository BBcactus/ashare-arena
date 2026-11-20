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
  CardDescription,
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

const CONTEST_STATUS_LABEL: Record<string, string> = {
  pending: "未开始",
  running: "进行中",
  finished: "已结束",
  cancelled: "已取消",
};

const SLICES = [
  { key: "A", title: "认证底座", detail: "登录 / 会话 / 改密 / 路由守卫", done: true },
  { key: "B", title: "只读运营台", detail: "Dashboard / Agent / 审计", done: false },
  { key: "C", title: "配置与数据接口", detail: "热更新 / 回滚 / 五档分档", done: false },
  { key: "D", title: "比赛全流程", detail: "七态流转 / 审核 / 结算", done: false },
  { key: "E", title: "事件 / 任务 / 风控", detail: "重放 / 死信 / kill_switch", done: false },
  { key: "F", title: "账号与导出", detail: "管理员 / trace / 导出", done: false },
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
        <p className="text-sm text-muted-foreground">
          只读视图，数据来自后端实时接口；写操作将在后续切片逐个开放。
        </p>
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
            <CardDescription>
              后端每个请求都会重新校验；前端仅做展示与隐藏。
            </CardDescription>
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
            <CardDescription>按 docs/admin-console.md 的交付顺序推进。</CardDescription>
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
          <CardDescription>当前可用的后台模块。</CardDescription>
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
          <CardDescription>按创建时间倒序，最多 5 场。</CardDescription>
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
                  {CONTEST_STATUS_LABEL[contest.status] || contest.status}
                </Badge>
              </div>
            ))
          )}
        </CardContent>
      </Card>
    </div>
  );
}
