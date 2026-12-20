/**
 * 配置项版本历史（T1.4）：`DetailSheet` + `AuditTrail`。
 *
 * 历史查询只在打开某个配置项的历史时才挂载（`ConfigHistoryContent`），
 * 这样列表页 SSR 测试不必为每个配置项预置 history 查询。
 */
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  listAdminConfigHistory,
  type AdminConfigEntry,
  type AdminConfigVersion,
} from "@/lib/admin-api";
import { AuditTrail, type AuditTrailEntry } from "../../ui/audit-trail";
import { DetailSheet } from "../../ui/detail-sheet";
import { TableSkeleton, ErrorState, UpdatingNotice } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import { qk } from "../../api/query-keys";
import {
  configActorLabel,
  configEntryName,
  configHistoryFailureMessage,
  formatConfigValue,
} from "./config-model";

export interface ConfigHistorySheetProps {
  readonly open: boolean;
  readonly entry: AdminConfigEntry | null;
  readonly onOpenChange: (open: boolean) => void;
  readonly canRollback: boolean;
  readonly onRequestRollback: (
    entry: AdminConfigEntry,
    version: AdminConfigVersion,
  ) => void;
}

interface ConfigHistoryContentProps {
  readonly entry: AdminConfigEntry;
  readonly canRollback: boolean;
  readonly onRequestRollback: (
    entry: AdminConfigEntry,
    version: AdminConfigVersion,
  ) => void;
}

function ConfigHistoryContent({
  entry,
  canRollback,
  onRequestRollback,
}: ConfigHistoryContentProps) {
  const history = useQuery({
    queryKey: qk.config.history(entry.key),
    queryFn: () => listAdminConfigHistory(entry.key, entry.scope),
    retry: false,
  });

  const versions = history.data?.items ?? [];
  const rollbackAllowed = canRollback && entry.editable;

  if (history.isLoading && history.data === undefined) {
    return (
      <DetailSheet.Body>
        <TableSkeleton rows={4} />
      </DetailSheet.Body>
    );
  }

  if (history.error && history.data === undefined) {
    return (
      <DetailSheet.Body>
        <ErrorState
          inline
          message={configHistoryFailureMessage(history.error)}
          onRetry={() => {
            void history.refetch();
          }}
        />
      </DetailSheet.Body>
    );
  }

  const entries: AuditTrailEntry[] = versions.map((version) => ({
    at: version.created_at ?? "",
    actor: (
      <span>
        {configActorLabel(version.actor_type)}
        {version.actor_id ? (
          <span className="ml-1 font-mono">{version.actor_id}</span>
        ) : null}
      </span>
    ),
    action: (
      <span className="inline-flex flex-wrap items-center gap-1.5">
        <span className="font-mono">v{version.version}</span>
        {version.rollback_from !== null &&
        version.rollback_from !== undefined ? (
          <StatusBadge tone="info">
            回滚自 v{version.rollback_from}
          </StatusBadge>
        ) : null}
      </span>
    ),
    summary: (
      <>
        {version.reason ? (
          <span className="block">原因：{version.reason}</span>
        ) : null}
        <code className="mt-1 block whitespace-pre-wrap break-all rounded-md border p-2 font-mono text-xs text-foreground">
          {formatConfigValue(version.new_value)}
        </code>
        {rollbackAllowed ? (
          <span className="mt-2 block">
            <Button
              type="button"
              size="sm"
              variant="outline"
              aria-label={`回滚到 v${version.version}`}
              onClick={() => onRequestRollback(entry, version)}
            >
              回滚
            </Button>
          </span>
        ) : null}
      </>
    ),
  }));

  return (
    <DetailSheet.Body>
      {history.error ? (
        <ErrorState
          inline
          message={configHistoryFailureMessage(history.error)}
          onRetry={() => {
            void history.refetch();
          }}
        />
      ) : null}
      {history.isFetching && history.data !== undefined ? (
        <UpdatingNotice />
      ) : null}
      <AuditTrail entries={entries} emptyMessage="还没有变更记录" />
    </DetailSheet.Body>
  );
}

export function ConfigHistorySheet({
  open,
  entry,
  onOpenChange,
  canRollback,
  onRequestRollback,
}: ConfigHistorySheetProps) {
  return (
    <DetailSheet
      open={open && entry !== null}
      onOpenChange={(next) => {
        if (!next) onOpenChange(false);
      }}
      title={entry ? configEntryName(entry.key) : "版本历史"}
      description="版本历史（新的在前）· 回滚同样写审计，不删除历史"
      width="lg"
    >
      {entry ? (
        <ConfigHistoryContent
          entry={entry}
          canRollback={canRollback}
          onRequestRollback={onRequestRollback}
        />
      ) : null}
    </DetailSheet>
  );
}
