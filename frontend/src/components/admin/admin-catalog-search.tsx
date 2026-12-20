import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { Search } from "lucide-react";

import { ADMIN_NAV } from "@/components/admin/admin-nav";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  listAdminConfig,
  listAdminDatasources,
  type AdminPrincipal,
} from "@/lib/admin-api";
import {
  buildAdminCatalog,
  searchAdminCatalog,
  type AdminCatalogHit,
} from "@/lib/admin-catalog";
import { hasAdminPermission, isSuperAdmin } from "@/lib/admin-permissions";
import { CONFIG_GROUP_LABEL } from "@/lib/labels";
import { CONFIG_LABELS } from "@/lib/config-labels";

const GROUP_ORDER: AdminCatalogHit["group"][] = ["页面", "配置项", "数据接口"];

/**
 * 后台统一搜索（顶栏入口 + Dialog + cmdk）：
 * 一处搜页面、配置项 key/名称/说明、数据接口端点 id/功能名称，选中即跳转直达并高亮。
 *
 * 权限：按 `config:param:read` / `datasource:endpoint:read` 决定是否请求与展示，
 * 没有权限的分组既不发请求也不出现在结果里；`superAdminOnly` 页面仅超管可见。
 */
export function AdminCatalogSearch({ principal }: { principal: AdminPrincipal }) {
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");

  const canConfig = hasAdminPermission(principal.permissions, "config:param:read");
  const canDatasources = hasAdminPermission(principal.permissions, "datasource:endpoint:read");

  const configQuery = useQuery({
    queryKey: ["admin", "catalog", "config"],
    queryFn: () => listAdminConfig(),
    enabled: open && canConfig,
    staleTime: 30_000,
  });
  const datasourcesQuery = useQuery({
    queryKey: ["admin", "catalog", "datasources"],
    queryFn: listAdminDatasources,
    enabled: open && canDatasources,
    staleTime: 30_000,
  });

  const nav = useMemo(
    () =>
      ADMIN_NAV.flatMap((section) =>
        section.items.map((item) => ({ ...item, group: section.group }))
      ),
    []
  );

  const catalog = useMemo(
    () =>
      buildAdminCatalog({
        nav,
        superAdmin: isSuperAdmin(principal),
        configLabels: CONFIG_LABELS,
        configGroupLabels: CONFIG_GROUP_LABEL,
        configEntries: canConfig ? configQuery.data?.items : undefined,
        datasources: canDatasources ? datasourcesQuery.data?.items : undefined,
      }),
    [
      nav,
      principal,
      canConfig,
      canDatasources,
      configQuery.data?.items,
      datasourcesQuery.data?.items,
    ]
  );

  const hits = useMemo(() => searchAdminCatalog(catalog, query), [catalog, query]);
  const grouped = useMemo(
    () =>
      GROUP_ORDER.map((group) => ({
        group,
        items: hits.filter((hit) => hit.group === group),
      })).filter((section) => section.items.length > 0),
    [hits]
  );

  const errors = [
    canConfig && configQuery.isError
      ? `配置项：${adminErrorMessage(configQuery.error)}`
      : null,
    canDatasources && datasourcesQuery.isError
      ? `数据接口：${adminErrorMessage(datasourcesQuery.error)}`
      : null,
  ].filter((message): message is string => Boolean(message));
  const loading =
    (canConfig && configQuery.isLoading) ||
    (canDatasources && datasourcesQuery.isLoading);

  const close = () => {
    setOpen(false);
    setQuery("");
  };

  return (
    <>
      <Button
        type="button"
        size="sm"
        variant="outline"
        className="text-muted-foreground"
        aria-label="搜索页面、配置项、数据接口"
        onClick={() => setOpen(true)}
      >
        <Search />
        <span className="hidden lg:inline">搜索页面 / 配置项 / 数据接口</span>
      </Button>

      <Dialog
        open={open}
        onOpenChange={(next) => {
          if (next) setOpen(true);
          else close();
        }}
      >
        <DialogContent className="overflow-hidden p-0 sm:max-w-lg">
          <DialogTitle className="sr-only">搜索管理后台</DialogTitle>
          <DialogDescription className="sr-only">
            按名称、配置项 key 或说明、数据接口端点 id 搜索页面、配置项与数据接口，回车直达并高亮定位。
          </DialogDescription>
          <Command shouldFilter={false}>
            <CommandInput
              value={query}
              onValueChange={setQuery}
              placeholder="搜索页面、配置项 key/说明、数据接口（如 竞价、auction_process）"
              aria-label="搜索页面、配置项、数据接口"
            />
            <CommandList className="max-h-[360px]">
              {loading ? (
                <p role="status" className="px-3 py-2 text-xs text-muted-foreground">
                  正在加载配置项与数据接口…
                </p>
              ) : null}
              {errors.length > 0 ? (
                <div className="px-3 py-2">
                  <ErrorState
                    inline
                    message={`部分目录加载失败（${errors.join("；")}）`}
                    onRetry={() => {
                      if (canConfig) void configQuery.refetch();
                      if (canDatasources) void datasourcesQuery.refetch();
                    }}
                  />
                </div>
              ) : null}
              {!loading && hits.length === 0 ? (
                <div className="px-3 py-4">
                  <EmptyState
                    inline
                    message={
                      query.trim()
                        ? `没有匹配「${query.trim()}」的页面、配置项或数据接口`
                        : "暂无可搜索的条目"
                    }
                    onClear={query.trim() ? () => setQuery("") : undefined}
                    actionLabel="清除搜索"
                  />
                </div>
              ) : null}
              {grouped.map((section) => (
                <CommandGroup key={section.group} heading={section.group}>
                  {section.items.map((hit) => (
                    <CommandItem
                      key={hit.id}
                      value={hit.id}
                      onSelect={() => {
                        close();
                        navigate(hit.to);
                      }}
                      className="flex items-start gap-2"
                    >
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm">{hit.title}</span>
                        <span className="block truncate text-xs text-muted-foreground">
                          {hit.subtitle}
                        </span>
                      </span>
                      {hit.group === "页面" ? (
                        <span className="shrink-0 text-[10px] text-muted-foreground">
                          页面
                        </span>
                      ) : null}
                    </CommandItem>
                  ))}
                </CommandGroup>
              ))}
            </CommandList>
          </Command>
        </DialogContent>
      </Dialog>
    </>
  );
}
