/**
 * 异常列表：每条异常说明问题 + 修复建议模式 + 可归档的孤儿资金账户入口。
 *
 * 只有 orphan 资金账户且管理员有 `config:param:write` 时才出现「归档该账户」；
 * 只读账号看得到异常，但不会被引导去点一个注定 403 的按钮。
 */
import { AlertTriangle, Loader2, XCircle } from "lucide-react";
import type { AdminDataHealthAnomaly } from "@/lib/admin-api";
import type { AccountId } from "@/lib/identity-ids";
import { REPAIR_MODE_LABEL, labelOf } from "@/lib/labels";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { EmptyState } from "../../ui/states";
import { STATUS_TEXT_CLASS, StatusBadge } from "../../ui/status-badge";
import {
  anomalyAccountId,
  anomalyKey,
  repairModeTone,
  severityTone,
} from "./model";

function severityLabel(severity: AdminDataHealthAnomaly["severity"]): string {
  if (severity === "fail") return "异常";
  if (severity === "warn") return "告警";
  return "正常";
}

export function AnomaliesCard({
  anomalies,
  canWrite,
  archiveBusy,
  onArchive,
}: {
  readonly anomalies: readonly AdminDataHealthAnomaly[];
  readonly canWrite: boolean;
  readonly archiveBusy: boolean;
  readonly onArchive: (accountId: AccountId) => void;
}) {
  return (
    <Card data-slot="data-health-anomalies" id="anomalies">
      <CardHeaderRow>
        <CardTitle>
          异常
          {anomalies.length > 0 ? (
            <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
              {anomalies.length}
            </span>
          ) : null}
        </CardTitle>
      </CardHeaderRow>
      <CardContent>
        {anomalies.length === 0 ? (
          <EmptyState message="没有发现异常" inline className="justify-start" />
        ) : (
          <ul className="divide-y" data-slot="anomaly-list">
            {anomalies.map((anomaly, index) => {
              const Icon = anomaly.severity === "fail" ? XCircle : AlertTriangle;
              const accountId = anomalyAccountId(anomaly);
              const tone = severityTone(anomaly.severity);
              return (
                <li
                  key={anomalyKey(anomaly, index)}
                  data-slot="anomaly-row"
                  data-severity={anomaly.severity}
                  className="flex flex-wrap items-start gap-3 py-2.5 first:pt-0 last:pb-0"
                >
                  <Icon
                    className={cn(
                      "mt-0.5 size-4 shrink-0",
                      STATUS_TEXT_CLASS[tone],
                    )}
                    aria-hidden="true"
                  />
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <p className="break-words text-sm text-foreground">
                      {anomaly.message}
                    </p>
                    {anomaly.repair.mode === "manual" &&
                    anomaly.repair.action ? (
                      <p className="break-words text-xs text-muted-foreground">
                        {anomaly.repair.action}
                      </p>
                    ) : null}
                  </div>
                  <div className="flex shrink-0 flex-wrap items-center justify-end gap-1.5">
                    <StatusBadge tone={repairModeTone(anomaly.repair.mode)}>
                      {labelOf(REPAIR_MODE_LABEL, anomaly.repair.mode)}
                    </StatusBadge>
                    <StatusBadge tone={tone}>
                      {severityLabel(anomaly.severity)}
                    </StatusBadge>
                    {accountId && canWrite ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={archiveBusy}
                        aria-busy={archiveBusy || undefined}
                        onClick={() => onArchive(accountId)}
                      >
                        {archiveBusy ? (
                          <Loader2
                            className="size-3.5 animate-spin"
                            aria-hidden="true"
                          />
                        ) : null}
                        归档该账户
                      </Button>
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
