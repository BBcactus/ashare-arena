import { ExternalLink } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { AdminDatasourceItem } from "@/lib/admin-api";
import { DetailSheet } from "../../ui/detail-sheet";
import { KeyValueList } from "../../ui/key-value-list";
import { EmptyState, TableSkeleton } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  atPointText,
  chainText,
  formatMilliseconds,
  formatParamValue,
  formatResult,
  formatSeconds,
  formatStamp,
  healthLabel,
  healthTone,
  PARAM_LABELS,
  paramKeys,
} from "./datasource-model";

export interface EndpointDetailSheetProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly endpointId: string | null;
  readonly item: AdminDatasourceItem | null;
  readonly isLoading?: boolean;
}

/**
 * 端点详情抽屉（T1.6）：由 URL `?endpoint=` 驱动，30s 轮询刷新时自动跟着最新列表走。
 * 旧页的详情 Dialog 收敛到这里；参数表、限制提示、最近一次健康与配置键全部只读展示。
 */
export function EndpointDetailSheet({
  open,
  onOpenChange,
  endpointId,
  item,
  isLoading = false,
}: EndpointDetailSheetProps) {
  const title = item?.description ?? endpointId ?? "端点详情";
  const health = item?.health;

  return (
    <DetailSheet
      open={open}
      onOpenChange={onOpenChange}
      title={title}
      description={
        item ? <span className="font-mono text-xs">{item.id}</span> : undefined
      }
      width="lg"
      footer={
        <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
          关闭
        </Button>
      }
    >
      <DetailSheet.Body>
        {!item ? (
          isLoading ? (
            <TableSkeleton rows={4} />
          ) : (
            <EmptyState
              inline
              message={`未找到采集端点「${endpointId ?? ""}」（可能已下线或被重命名）`}
            />
          )
        ) : (
          <>
            <DetailSheet.Section title="概况">
              <KeyValueList
                items={[
                  { label: "功能模块", value: item.kind },
                  {
                    label: "数据源",
                    value: `${item.source_label}（${item.source}）`,
                  },
                  {
                    label: "接口",
                    value: item.url ? (
                      <a
                        href={item.url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex max-w-full items-center gap-1 break-all text-primary underline-offset-2 hover:underline"
                      >
                        <span>{item.url}</span>
                        <ExternalLink className="size-3 shrink-0" aria-hidden="true" />
                      </a>
                    ) : (
                      "—"
                    ),
                  },
                  {
                    label: "时点",
                    value: `${atPointText(item)}${
                      item.weekly ? "（本周未成功时按交易日补跑）" : ""
                    }`,
                  },
                  {
                    label: "采集任务",
                    value: item.job_names.length ? item.job_names.join(" · ") : "—",
                    mono: true,
                  },
                  { label: "降级链", value: chainText(item) },
                  {
                    label: "状态",
                    value: (
                      <StatusBadge
                        tone={item.effective.enabled === false ? "warning" : "running"}
                      >
                        {item.effective.enabled === false ? "已暂停" : "运行中"}
                      </StatusBadge>
                    ),
                  },
                  {
                    label: "默认值",
                    value: `默认${item.defaults.enabled ? "开" : "关"}`,
                  },
                ]}
              />
            </DetailSheet.Section>

            {item.note ? (
              <DetailSheet.Section title="备注">
                <p className="text-sm text-muted-foreground">{item.note}</p>
              </DetailSheet.Section>
            ) : null}

            <DetailSheet.Section title="参数（生效 / 覆盖 / 默认）">
              <div className="overflow-x-auto rounded-md border">
                <Table className="text-sm">
                  <TableHeader>
                    <TableRow>
                      <TableHead>参数</TableHead>
                      <TableHead>生效</TableHead>
                      <TableHead>覆盖</TableHead>
                      <TableHead>默认</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {paramKeys(item).map((param) => (
                      <TableRow key={param}>
                        <TableCell className="font-medium">
                          {PARAM_LABELS[param as keyof typeof PARAM_LABELS] ?? param}
                          <div className="font-mono text-[11px] text-muted-foreground">
                            {param}
                          </div>
                        </TableCell>
                        <TableCell className="tabular-nums">
                          {formatParamValue(param, item.effective[param])}
                        </TableCell>
                        <TableCell className="tabular-nums text-muted-foreground">
                          {formatParamValue(param, item.stored[param])}
                        </TableCell>
                        <TableCell className="tabular-nums text-muted-foreground">
                          {formatParamValue(param, item.defaults[param])}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
              {item.limits?.interval_seconds?.min !== undefined ? (
                <p className="text-xs text-muted-foreground">
                  间隔下限 {formatSeconds(item.limits.interval_seconds.min)}
                  {item.limits.interval_seconds.reason
                    ? ` · ${item.limits.interval_seconds.reason}`
                    : ""}
                </p>
              ) : null}
              {item.limits?.timeout_ms?.min !== undefined ||
              item.limits?.timeout_ms?.max !== undefined ? (
                <p className="text-xs text-muted-foreground">
                  超时区间 {formatMilliseconds(item.limits.timeout_ms.min)} –{" "}
                  {formatMilliseconds(item.limits.timeout_ms.max)}
                </p>
              ) : null}
            </DetailSheet.Section>

            <DetailSheet.Section title="最近一次">
              {health ? (
                <div className="space-y-2">
                  <KeyValueList
                    items={[
                      {
                        label: "状态",
                        value: (
                          <span className="inline-flex flex-wrap items-center gap-2">
                            <StatusBadge tone={healthTone(health.state)}>
                              {healthLabel(health.state)}
                            </StatusBadge>
                            <span className="tabular-nums text-muted-foreground">
                              {formatMilliseconds(health.duration_ms)}
                            </span>
                          </span>
                        ),
                      },
                      {
                        label: "任务",
                        value:
                          health.job ??
                          (item.job_names.length ? item.job_names.join(" · ") : "—"),
                        mono: true,
                      },
                      { label: "开始", value: formatStamp(health.started_at) },
                      { label: "结束", value: formatStamp(health.finished_at) },
                      {
                        label: "最近成功",
                        value: health.last_success_at
                          ? formatStamp(health.last_success_at)
                          : "还没有成功记录",
                      },
                      ...(health.error
                        ? [
                            {
                              label: "错误",
                              value: (
                                <span className="text-destructive">{health.error}</span>
                              ),
                            },
                          ]
                        : []),
                    ]}
                  />
                  {health.result !== null && health.result !== undefined ? (
                    <pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded-md bg-muted/50 p-2 font-mono text-[11px]">
                      {formatResult(health.result)}
                    </pre>
                  ) : null}
                </div>
              ) : (
                <EmptyState inline message="还没有健康记录" />
              )}
            </DetailSheet.Section>

            <DetailSheet.Section title="配置键">
              {Object.keys(item.config_keys ?? {}).length > 0 ? (
                <KeyValueList
                  items={Object.entries(item.config_keys).map(([param, key]) => ({
                    label:
                      PARAM_LABELS[param as keyof typeof PARAM_LABELS] ?? param,
                    value: key,
                    mono: true,
                  }))}
                />
              ) : (
                <p className="text-xs text-muted-foreground">没有配置键映射</p>
              )}
            </DetailSheet.Section>
          </>
        )}
      </DetailSheet.Body>
    </DetailSheet>
  );
}
