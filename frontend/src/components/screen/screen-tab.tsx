/**
 * 「一句话选股」/「指标选股」tab 的主体（design §7.1）。
 *
 * 动态分组只活在本地（`screen-groups`，localStorage），组内结果每次按 DSL 现查；
 * 组标题 = 用户原话（ask）或条件摘要（manual），副标题 = 条件数 + 创建时间。
 * 排序、改条件后的重查都走引擎（`buildScreenQuery`），不在前端排序。
 */
import { useState } from "react";
import { Pencil, Plus, Trash2 } from "lucide-react";

import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { ScreenDialog, type SavedScreen } from "@/components/screen/screen-dialog";
import { ScreenResultView } from "@/components/screen/result-table";
import { ManualGroupEditor } from "@/components/screen/manual-group-editor";
import { useAgentAccounts } from "@/lib/account-queries";
import { useScreenFields } from "@/lib/screen-queries";
import { useScreenGroups } from "@/lib/screen-groups";
import { buildScreenQuery, conditionText, toggleSort } from "@/lib/screen-conditions";
import type { MyAgent } from "@/lib/user-auth";
import { formatBeijingTime } from "@/lib/time";

export function ScreenTab({ mode, agents }: { mode: "ask" | "manual"; agents: MyAgent[] }) {
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [accountAgentId, setAccountAgentId] = useState("");
  const [accountId, setAccountId] = useState("");
  const accountsQuery = useAgentAccounts(accountAgentId || null);
  const bindings = accountsQuery.data?.items ?? [];
  const accountContext =
    accountAgentId && accountId ? { agentId: accountAgentId, accountId } : null;
  const fields = useScreenFields();
  const groups = useScreenGroups((state) => state.groups);
  const addGroup = useScreenGroups((state) => state.add);
  const removeGroup = useScreenGroups((state) => state.remove);
  const updateQuery = useScreenGroups((state) => state.updateQuery);
  const updateGroup = useScreenGroups((state) => state.updateGroup);

  const modeGroups = groups.filter((group) => group.mode === mode);
  const fieldMap = new Map((fields.data?.fact?.fields ?? []).map((field) => [field.name, field]));
  const actionLabel = mode === "ask" ? "一句话选股" : "指标选股";

  if (fields.isLoading && !fields.data) return <Skeleton className="h-40 w-full" />;
  if (fields.isError && !fields.data) {
    return (
      <ErrorState
        inline
        message={fields.error instanceof Error ? fields.error.message : "字段目录加载失败"}
        onRetry={() => void fields.refetch()}
      />
    );
  }

  const handleSaved = (saved: SavedScreen) => {
    addGroup({
      mode: saved.mode,
      title: saved.title,
      question: saved.question,
      agent_id: saved.agentId,
      agent_name: saved.agentName,
      conditions: saved.conditions,
      query: saved.query,
      logic: saved.logic,
    });
  };

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-sm text-muted-foreground">{modeGroups.length} 组</span>
        <div className="flex flex-wrap items-center gap-2">
          <Select
            aria-label="选股 Agent"
            className="h-8 w-auto max-w-40"
            value={accountAgentId}
            onChange={(event) => {
              setAccountAgentId(event.target.value);
              setAccountId("");
            }}
          >
            <option value="">通用选股</option>
            {agents.map((agent) => (
              <option key={agent.agent_id} value={agent.agent_id}>
                {agent.name}
              </option>
            ))}
          </Select>
          {accountAgentId ? (
            <Select
              aria-label="选股账户"
              className="h-8 w-auto max-w-40"
              value={accountId}
              onChange={(event) => setAccountId(event.target.value)}
            >
              <option value="">选择账户</option>
              {bindings.map((binding) => (
                <option key={binding.account_id} value={binding.account_id}>
                  {binding.name}
                </option>
              ))}
            </Select>
          ) : null}
          <Button variant="outline" size="sm" onClick={() => setDialogOpen(true)}>
            <Plus />
            {actionLabel}
          </Button>
        </div>
      </div>

      {modeGroups.length === 0 ? (
        <EmptyState
          message={mode === "ask" ? "还没有选股" : "还没有手工条件"}
          action={
            <Button onClick={() => setDialogOpen(true)}>
              <Plus />
              {actionLabel}
            </Button>
          }
        />
      ) : null}

      {modeGroups.map((group) => (
        <Card key={group.id} className="gap-2 p-3">
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0">
              <div className="truncate font-medium">{group.title}</div>
              <div className="text-xs text-muted-foreground">
                {group.conditions.length} 条条件 · {formatBeijingTime(group.created_at)}
                {group.agent_name ? ` · ${group.agent_name}` : ""}
                {group.logic === "or" ? " · 任一满足" : ""}
              </div>
            </div>
            <div className="flex shrink-0 items-center gap-0.5">
              {mode === "manual" && editingId !== group.id ? (
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-7"
                  aria-label={`修改条件 ${group.title}`}
                  onClick={() => setEditingId(group.id)}
                >
                  <Pencil className="size-3.5" />
                </Button>
              ) : null}
              <Button
                variant="ghost"
                size="icon"
                className="size-7"
                aria-label={`删除选股 ${group.title}`}
                onClick={() => removeGroup(group.id)}
              >
                <Trash2 className="size-3.5" />
              </Button>
            </div>
          </div>

          {editingId === group.id ? (
            <ManualGroupEditor
              key={group.id}
              conditions={group.conditions}
              logic={group.logic ?? "and"}
              sectorKind={group.query.sector_kind}
              fields={fieldMap}
              onCancel={() => setEditingId(null)}
              onSave={(conditions, logic, sectorKind) => {
                const usesSector = conditions.some(
                  (condition) => fieldMap.get(condition.field)?.params?.sector,
                );
                const query = buildScreenQuery(
                  group.query,
                  conditions,
                  logic,
                  usesSector ? sectorKind : undefined,
                );
                const title =
                  conditions
                    .map((condition) => conditionText(fieldMap.get(condition.field), condition, fieldMap))
                    .join(" · ") || "手工条件";
                updateGroup(group.id, { conditions, query, logic, title });
                setEditingId(null);
              }}
            />
          ) : (
            <div className="flex flex-wrap gap-1.5">
              {group.conditions.map((condition, index) => (
                <span
                  key={`${condition.field}-${index}`}
                  className="rounded-md border px-1.5 py-0.5 text-xs text-muted-foreground"
                >
                  {conditionText(fieldMap.get(condition.field), condition, fieldMap)}
                </span>
              ))}
            </div>
          )}

          <ScreenResultView
            query={group.query}
            fields={fieldMap}
            accountContext={accountContext}
            onSort={(column) =>
              updateQuery(group.id, {
                ...group.query,
                order_by: toggleSort(group.query, column),
              })
            }
          />
        </Card>
      ))}

      <ScreenDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        mode={mode}
        agents={agents}
        fields={fields.data?.fact?.fields ?? []}
        onSaved={handleSaved}
      />
    </div>
  );
}
