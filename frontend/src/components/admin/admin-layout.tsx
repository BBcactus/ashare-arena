import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { LogOut } from "lucide-react";
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router";

import { AdminCatalogSearch } from "@/components/admin/admin-catalog-search";
import { ADMIN_NAV, findAdminNav } from "@/components/admin/admin-nav";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ErrorBoundary } from "@/components/ui/error-boundary";
import {
  adminMeQueryOptions,
  logoutAdmin,
  type AdminPrincipal,
} from "@/lib/admin-api";
import { isSuperAdmin } from "@/lib/admin-permissions";
import { adminRoleLabel } from "@/lib/labels";
import { cn } from "@/lib/utils";

const roleLabel = adminRoleLabel;

function NavItems({ principal }: { principal: AdminPrincipal }) {
  return (
    <>
      {ADMIN_NAV.map((group) => {
        const items = group.items.filter(
          (item) => !item.superAdminOnly || isSuperAdmin(principal)
        );
        if (items.length === 0) return null;
        return (
          <div key={group.group} className="space-y-1">
            <p className="px-2 pb-1 text-xs font-medium text-muted-foreground">
              {group.group}
            </p>
            {items.map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  cn(
                    "flex items-center gap-2 rounded-md px-2 py-1.5 text-sm transition-colors",
                    isActive
                      ? "bg-primary text-primary-foreground"
                      : "text-muted-foreground hover:bg-accent hover:text-accent-foreground"
                  )
                }
              >
                <item.icon className="h-4 w-4 shrink-0" />
                <span className="truncate">{item.label}</span>
              </NavLink>
            ))}
          </div>
        );
      })}
    </>
  );
}

export function AdminLayout() {
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { data: principal } = useQuery(adminMeQueryOptions);
  const current = findAdminNav(location.pathname);

  const logout = useMutation({
    mutationFn: logoutAdmin,
    onSettled: () => {
      queryClient.clear();
      navigate("/admin/login", { replace: true });
    },
  });

  if (!principal) return null;

  return (
    <div className="min-h-screen bg-background md:flex md:h-screen md:overflow-hidden">
      <aside className="hidden w-56 shrink-0 flex-col border-r bg-muted/30 md:flex">
        <div className="flex h-14 items-center border-b px-4">
          <Link to="/admin" className="flex min-w-0 items-center gap-2">
            <span className="truncate font-semibold">缅A竞技台</span>
            <Badge variant="outline">管理后台</Badge>
          </Link>
        </div>
        <nav className="flex-1 space-y-4 overflow-y-auto p-2">
          <NavItems principal={principal} />
        </nav>
        <div className="border-t p-2">
          <Button variant="ghost" size="sm" className="w-full justify-start" asChild>
            <Link to="/chat">返回交易台</Link>
          </Button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col md:overflow-hidden">
        <header className="flex h-14 shrink-0 items-center justify-between gap-3 border-b px-4">
          <div className="min-w-0">
            <p className="truncate text-sm font-medium md:hidden">管理后台</p>
            <p className="hidden truncate text-sm font-medium leading-tight md:block">
              {current?.label || "管理后台"}
            </p>
            {current?.description ? (
              <p
                className="hidden truncate text-xs leading-tight text-muted-foreground md:block"
                title={current.description}
              >
                {current.description}
              </p>
            ) : null}
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <AdminCatalogSearch principal={principal} />
            <Badge variant="secondary" className="hidden sm:inline-flex">
              {roleLabel(principal.role.name)}
            </Badge>
            <span className="hidden max-w-36 truncate text-sm sm:inline">
              {principal.admin.display_name || principal.admin.username}
            </span>
            <Button
              variant="ghost"
              size="sm"
              disabled={logout.isPending}
              onClick={() => logout.mutate()}
            >
              <LogOut />
              退出
            </Button>
          </div>
        </header>

        <nav className="flex gap-1 overflow-x-auto border-b px-2 py-2 md:hidden">
          {ADMIN_NAV.flatMap((group) => group.items)
            .filter((item) => !item.superAdminOnly || isSuperAdmin(principal))
            .map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  cn(
                    "shrink-0 rounded-md px-3 py-1.5 text-sm",
                    isActive
                      ? "bg-primary text-primary-foreground"
                      : "text-muted-foreground hover:bg-accent"
                  )
                }
              >
                {item.label}
              </NavLink>
            ))}
        </nav>

        <main className="min-w-0 flex-1 p-4 md:overflow-y-auto">
          <div className="mx-auto w-full max-w-[1200px]">
            <ErrorBoundary key={location.pathname}>
              <Outlet />
            </ErrorBoundary>
          </div>
        </main>
      </div>
    </div>
  );
}
