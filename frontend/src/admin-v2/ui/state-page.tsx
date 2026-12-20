import type { LucideIcon } from "lucide-react";
import type { ReactNode } from "react";
import { Card } from "@/components/ui/card";

/**
 * admin-v2 统一状态页（T0.3）：403 / 404 / 页面崩溃 / 后台连接失败共用。
 *
 * 只负责视觉与语义（`role="alert"` + 图标 + 标题 + 说明 + 动作区），不携带业务数据。
 * `fullPage` 用于壳外整屏页面（自带 `.admin-v2-root` 作用域），壳内状态（404、路由错误）
 * 用默认的内嵌居中布局。
 */
export interface StatePageProps {
  readonly icon: LucideIcon;
  readonly title: string;
  readonly description?: ReactNode;
  readonly detail?: ReactNode;
  readonly actions?: ReactNode;
  readonly fullPage?: boolean;
  readonly className?: string;
}

export function StatePage({
  icon: Icon,
  title,
  description,
  detail,
  actions,
  fullPage = false,
  className,
}: StatePageProps) {
  const card = (
    <Card
      role="alert"
      className={className ? `w-full max-w-md p-6 text-center ${className}` : "w-full max-w-md p-6 text-center"}
    >
      <div className="mx-auto flex size-12 items-center justify-center rounded-full bg-muted text-muted-foreground">
        <Icon className="size-6" aria-hidden="true" />
      </div>
      <h1 className="mt-4 text-xl font-semibold tracking-tight">{title}</h1>
      {description ? (
        <p className="mt-2 break-words text-sm text-muted-foreground">{description}</p>
      ) : null}
      {detail ? <div className="mt-3 text-sm text-muted-foreground">{detail}</div> : null}
      {actions ? (
        <div className="mt-6 flex flex-wrap items-center justify-center gap-2">{actions}</div>
      ) : null}
    </Card>
  );

  if (fullPage) {
    return (
      <div className="admin-v2-root flex min-h-screen items-center justify-center bg-background px-4 py-6 text-foreground">
        {card}
      </div>
    );
  }
  return (
    <div className="flex min-h-[60vh] items-center justify-center px-4 py-12">{card}</div>
  );
}
