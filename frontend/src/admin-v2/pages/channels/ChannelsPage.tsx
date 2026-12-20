/**
 * 渠道连接页（`/admin-v2/channels`，T3.2 / item 610，parity #18）。
 *
 * 结构（旧 `AdminChannelsPage.tsx` 口径，设计文档 `docs/design/admin-console-redesign.md`）：
 * - 顶部 `PageHeader`：标题 + 只读徽标 + `LastUpdated`（30s 轮询）+ 三 tab（`?tab=`）；
 * - 投递状态条：挂载徽标 / 最近投递 / 绑定数 / 身份数（`gap` 原样展示，缺数据不填 0）；
 * - Provider 卡（飞书 / 企微）：凭据状态、启停、编辑凭据（`FormSheet`，只写不回读）、导入 .env、测试连接；
 * - 当前 tab 内容：会话绑定 / 外部身份 / 投递（`mobileLayout="cards"`，窄屏降级卡片）。
 *
 * 权限（`backend/app/notification/api/channel_admin_routes.py`）：
 * 读 `notification:notification:read`（路由级）；身份/投递写 `notification:notification:write`；
 * 平台应用凭据写 `notification:*`。无权限只收敛展示并给出可见原因，不整页 403。
 * 轮询在编辑凭据抽屉或解除确认框打开期间暂停（`paused`）。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import {
  adminMeQueryOptions,
  fetchAdminChannelApps,
  fetchAdminChannelBindings,
  fetchAdminChannelDeliveries,
  fetchAdminChannelIdentities,
  fetchAdminChannelStatus,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { useLiveQuery } from "../../api/use-live-query";
import { useUrlListState } from "../../api/use-url-list-state";
import { asyncErrorRequestId } from "../../ui/async-content";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { PageTabs, tabFromSearch } from "../../ui/page-tabs";
import {
  CardSkeleton,
  EmptyState,
  ErrorState,
  UpdatingNotice,
} from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import { BindingsTab } from "./BindingsTab";
import { DeliveriesTab } from "./DeliveriesTab";
import { IdentitiesTab } from "./IdentitiesTab";
import { ProviderCard } from "./ProviderCard";
import {
  CHANNEL_DEFAULT_TAB,
  CHANNEL_DELIVERY_FILTER_KEYS,
  CHANNEL_PAGE_SIZE,
  CHANNEL_PERMISSIONS,
  CHANNEL_POLL_INTERVAL_MS,
  CHANNEL_TABS,
  normalizeDeliveryProvider,
  normalizeDeliveryStatus,
  resolveChannelTab,
} from "./channels-model";

export function ChannelsPage() {
  const [searchParams] = useSearchParams();
  const activeTab = resolveChannelTab(tabFromSearch(searchParams));
  const [modalOpen, setModalOpen] = useState(false);

  const meQuery = useQuery(adminMeQueryOptions);
  const principal = meQuery.data;
  const canWrite = can(principal, CHANNEL_PERMISSIONS.write);
  const canManageApps = can(principal, CHANNEL_PERMISSIONS.apps);
  const readOnly = principal !== undefined && !canWrite && !canManageApps;

  const list = useUrlListState({ filterKeys: CHANNEL_DELIVERY_FILTER_KEYS });
  const provider = normalizeDeliveryProvider(list.filters.provider);
  const status = normalizeDeliveryStatus(list.filters.status);

  const appsQuery = useLiveQuery({
    queryKey: qk.channels.apps(),
    queryFn: fetchAdminChannelApps,
    intervalMs: CHANNEL_POLL_INTERVAL_MS,
    paused: modalOpen,
  });

  const statusQuery = useLiveQuery({
    queryKey: qk.channels.status(),
    queryFn: fetchAdminChannelStatus,
    intervalMs: CHANNEL_POLL_INTERVAL_MS,
    paused: modalOpen,
  });

  const bindingsQuery = useLiveQuery({
    queryKey: qk.channels.bindings({
      page: list.page,
      pageSize: CHANNEL_PAGE_SIZE,
    }),
    queryFn: () =>
      fetchAdminChannelBindings({
        page: list.page,
        page_size: CHANNEL_PAGE_SIZE,
      }),
    intervalMs: CHANNEL_POLL_INTERVAL_MS,
    paused: modalOpen,
    enabled: activeTab === "bindings",
  });

  const identitiesQuery = useLiveQuery({
    queryKey: qk.channels.identities({
      page: list.page,
      pageSize: CHANNEL_PAGE_SIZE,
    }),
    queryFn: () =>
      fetchAdminChannelIdentities({
        page: list.page,
        page_size: CHANNEL_PAGE_SIZE,
      }),
    intervalMs: CHANNEL_POLL_INTERVAL_MS,
    paused: modalOpen,
    enabled: activeTab === "identities",
  });

  const deliveriesQuery = useLiveQuery({
    queryKey: qk.channels.deliveries({
      provider: provider || undefined,
      status: status || undefined,
      page: list.page,
      pageSize: CHANNEL_PAGE_SIZE,
    }),
    queryFn: () =>
      fetchAdminChannelDeliveries({
        provider: provider || undefined,
        status: status || undefined,
        page: list.page,
        page_size: CHANNEL_PAGE_SIZE,
      }),
    intervalMs: CHANNEL_POLL_INTERVAL_MS,
    paused: modalOpen,
    enabled: activeTab === "deliveries",
  });

  const activeLastUpdatedAt =
    activeTab === "bindings"
      ? bindingsQuery.lastUpdatedAt
      : activeTab === "identities"
        ? identitiesQuery.lastUpdatedAt
        : deliveriesQuery.lastUpdatedAt;
  const activeFetching =
    activeTab === "bindings"
      ? bindingsQuery.isFetching
      : activeTab === "identities"
        ? identitiesQuery.isFetching
        : deliveriesQuery.isFetching;

  const lastUpdatedAt = Math.max(
    appsQuery.lastUpdatedAt,
    statusQuery.lastUpdatedAt,
    activeLastUpdatedAt,
  );
  const refreshing =
    appsQuery.isFetching || statusQuery.isFetching || activeFetching;

  const refreshAll = () => {
    void appsQuery.refetch();
    void statusQuery.refetch();
    if (activeTab === "bindings") void bindingsQuery.refetch();
    else if (activeTab === "identities") void identitiesQuery.refetch();
    else void deliveriesQuery.refetch();
  };

  /* ---------------- 档案数据（Provider 卡） ---------------- */

  const appsData = appsQuery.data;
  const appsStaleError = appsData ? appsQuery.error : null;
  const appsError = appsData ? null : appsQuery.error;
  const appsFirstLoading = appsQuery.isLoading && !appsData;

  /* ---------------- 投递状态条 ---------------- */

  const statusData = statusQuery.data;
  const statusStaleError = statusData ? statusQuery.error : null;
  const statusError = statusData ? null : statusQuery.error;

  /* ---------------- 当前 tab 列表 ---------------- */

  const bindingsStaleError = bindingsQuery.data ? bindingsQuery.error : null;
  const bindingsError = bindingsQuery.data ? null : bindingsQuery.error;
  const identitiesStaleError = identitiesQuery.data
    ? identitiesQuery.error
    : null;
  const identitiesError = identitiesQuery.data ? null : identitiesQuery.error;
  const deliveriesStaleError = deliveriesQuery.data
    ? deliveriesQuery.error
    : null;
  const deliveriesError = deliveriesQuery.data ? null : deliveriesQuery.error;

  return (
    <div data-slot="channels-page" className="space-y-4">
      <PageHeader
        title="渠道连接"
        purpose="飞书 / 企业微信凭据、会话绑定与外部身份映射。"
        badges={
          readOnly ? <StatusBadge tone="neutral">只读</StatusBadge> : undefined
        }
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={lastUpdatedAt}
            isFetching={refreshing}
            onRefresh={refreshAll}
            intervalMs={CHANNEL_POLL_INTERVAL_MS}
          />
        }
        tabs={
          <PageTabs tabs={CHANNEL_TABS} defaultValue={CHANNEL_DEFAULT_TAB} />
        }
      />

      <section
        data-slot="channels-status"
        aria-label="投递状态"
        className="space-y-2"
      >
        {statusData ? (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
            <StatusBadge
              tone={statusData.dispatch.mounted ? "success" : "neutral"}
            >
              {statusData.dispatch.mounted ? "投递任务已挂载" : "投递任务未挂载"}
            </StatusBadge>
            <span>
              最近投递{" "}
              <span className="font-medium tabular-nums text-foreground">
                {formatBeijingTime(statusData.last_delivery_at, { date: true })}
              </span>
            </span>
            <span>
              绑定{" "}
              <span className="font-medium tabular-nums text-foreground">
                {statusData.counts.bindings}
              </span>
            </span>
            <span>
              身份{" "}
              <span className="font-medium tabular-nums text-foreground">
                {statusData.counts.identities}
              </span>
            </span>
            {statusData.gap ? (
              <span data-slot="channels-status-gap">{statusData.gap}</span>
            ) : null}
            {statusStaleError ? (
              <StatusBadge tone="warning">非最新</StatusBadge>
            ) : null}
          </div>
        ) : statusQuery.isLoading ? (
          <p className="text-xs text-muted-foreground">投递状态加载中…</p>
        ) : null}
        {statusStaleError ? (
          <ErrorState
            inline
            message={adminErrorMessage(statusStaleError)}
            requestId={asyncErrorRequestId(statusStaleError)}
            onRetry={() => void statusQuery.refetch()}
          />
        ) : statusError ? (
          <ErrorState
            message={adminErrorMessage(statusError)}
            requestId={asyncErrorRequestId(statusError)}
            onRetry={() => void statusQuery.refetch()}
          />
        ) : null}
      </section>

      <section
        data-slot="channels-providers"
        aria-label="渠道应用"
        className="space-y-3"
      >
        {appsStaleError ? (
          <div className="flex flex-wrap items-center gap-2">
            <ErrorState
              inline
              message={adminErrorMessage(appsStaleError)}
              requestId={asyncErrorRequestId(appsStaleError)}
              onRetry={() => void appsQuery.refetch()}
            />
            <StatusBadge tone="warning">非最新</StatusBadge>
          </div>
        ) : null}

        {appsFirstLoading ? (
          <CardSkeleton
            cards={2}
            className="gap-3 sm:grid-cols-2 lg:grid-cols-2"
          />
        ) : appsError ? (
          <ErrorState
            message={adminErrorMessage(appsError)}
            requestId={asyncErrorRequestId(appsError)}
            onRetry={() => void appsQuery.refetch()}
          />
        ) : appsData && appsData.items.length === 0 ? (
          <EmptyState message="还没有配置渠道应用" />
        ) : (
          <>
            {appsQuery.isFetching && appsData ? <UpdatingNotice /> : null}
            <div className="grid gap-3 md:grid-cols-2">
              {(appsData?.items ?? []).map((app) => (
                <ProviderCard
                  key={app.provider}
                  app={app}
                  canManageApps={canManageApps}
                  onModalOpenChange={setModalOpen}
                />
              ))}
            </div>
          </>
        )}
      </section>

      {activeTab === "bindings" ? (
        <BindingsTab
          data={bindingsQuery.data}
          isLoading={bindingsQuery.isLoading && !bindingsQuery.data}
          isFetching={bindingsQuery.isFetching}
          error={bindingsError}
          staleError={bindingsStaleError}
          page={list.page}
          pageSize={CHANNEL_PAGE_SIZE}
          onPageChange={list.setPage}
          onRetry={() => void bindingsQuery.refetch()}
        />
      ) : activeTab === "identities" ? (
        <IdentitiesTab
          data={identitiesQuery.data}
          isLoading={identitiesQuery.isLoading && !identitiesQuery.data}
          isFetching={identitiesQuery.isFetching}
          error={identitiesError}
          staleError={identitiesStaleError}
          page={list.page}
          pageSize={CHANNEL_PAGE_SIZE}
          canWrite={canWrite}
          onPageChange={list.setPage}
          onRetry={() => void identitiesQuery.refetch()}
          onModalOpenChange={setModalOpen}
        />
      ) : (
        <DeliveriesTab
          data={deliveriesQuery.data}
          isLoading={deliveriesQuery.isLoading && !deliveriesQuery.data}
          isFetching={deliveriesQuery.isFetching}
          error={deliveriesError}
          staleError={deliveriesStaleError}
          page={list.page}
          pageSize={CHANNEL_PAGE_SIZE}
          provider={provider}
          status={status}
          hasActiveFilters={provider !== "" || status !== ""}
          canWrite={canWrite}
          onProviderChange={(value) => list.setFilter("provider", value)}
          onStatusChange={(value) => list.setFilter("status", value)}
          onClearFilters={list.reset}
          onPageChange={list.setPage}
          onRetry={() => void deliveriesQuery.refetch()}
        />
      )}
    </div>
  );
}

export default ChannelsPage;
