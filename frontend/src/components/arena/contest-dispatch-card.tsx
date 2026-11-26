import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { ContestAnnouncementFact } from "@/lib/competition-types";
import {
  dispatchRows,
  dispatchStatusText,
  dispatchSummary,
} from "@/lib/contest-announcements";
import { formatBeijingTime } from "@/lib/time";

interface ContestDispatchCardProps {
  fact: ContestAnnouncementFact | null;
  /** agent_id → 名称；缺名字时退回 `#id`，不编一个假名。 */
  agentNames: Record<number, string>;
  loading?: boolean;
  /** 拉取失败要说失败：「还没有报名」和「查不到」是两件事。 */
  error?: Error | null;
}

/**
 * 提示词下发状态（item 173）：每个报名 agent 一行，已下发/未下发 + 下发时间。
 *
 * 数据是事件记录（`contest.announced`）的读侧聚合——「已下发」就是事件落库了，
 * 不是另存了一份状态。未下发在前，因为这块要回答的是「谁还没收到」。
 */
export function ContestDispatchCard({
  fact,
  agentNames,
  loading = false,
  error = null,
}: ContestDispatchCardProps) {
  const rows = dispatchRows(fact);
  const summary = dispatchSummary(rows);

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0 pb-3">
        <CardTitle className="text-base">下发状态</CardTitle>
        {error ? null : (
          <span className="text-xs tabular-nums text-muted-foreground">
            {summary.total === 0
              ? "还没有报名"
              : `${summary.delivered}/${summary.total} 已下发`}
          </span>
        )}
      </CardHeader>
      <CardContent>
        {error ? (
          <p className="py-6 text-center text-sm text-muted-foreground">
            拉取失败：{error.message}
          </p>
        ) : loading ? (
          <Skeleton className="h-24 w-full" />
        ) : rows.length === 0 ? (
          <p className="py-6 text-center text-sm text-muted-foreground">
            还没有报名
          </p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>agent</TableHead>
                <TableHead className="w-20">状态</TableHead>
                <TableHead className="text-right tabular-nums">下发时间</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => (
                <TableRow key={row.agentId}>
                  <TableCell className="font-medium">
                    {agentNames[row.agentId] ?? `#${row.agentId}`}
                  </TableCell>
                  <TableCell>
                    <Badge
                      variant={row.announced ? "secondary" : "outline"}
                      className={
                        row.announced ? undefined : "text-muted-foreground"
                      }
                    >
                      {dispatchStatusText(row)}
                    </Badge>
                  </TableCell>
                  <TableCell className="text-right text-xs tabular-nums text-muted-foreground">
                    {row.announcedAt
                      ? formatBeijingTime(row.announcedAt, {
                          date: true,
                          seconds: true,
                        })
                      : "—"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  );
}
