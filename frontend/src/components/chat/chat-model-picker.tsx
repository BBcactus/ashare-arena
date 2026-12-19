import { useState } from "react";
import { Check, ChevronDown, Cpu, Loader2, RefreshCw } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import type { ModelSelectionResult } from "@/lib/agent-types";
import {
  useModelSelection,
  useRefreshModelSelection,
  useSetModelSelection,
} from "@/lib/agent-queries";
import type { AgentId } from "@/lib/identity-ids";
import {
  canRefreshModelCatalog,
  modelChoiceNote,
  modelPickerLabel,
  modelRefreshLabel,
  modelSections,
  modelSourceNote,
} from "@/lib/model-selection";
import { cn } from "@/lib/utils";

export interface ModelPickerPopoverProps {
  view?: ModelSelectionResult;
  loading?: boolean;
  loadFailed?: boolean;
  onRetry?: () => void;
  saving?: boolean;
  saveError?: string | null;
  onSelect: (value: string) => void;
  /** 手动触发执行端预检（仅 `preflight_supported` 时展示）。 */
  onRefresh?: () => void;
  refreshing?: boolean;
  refreshError?: string | null;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}

/** 模型选择弹层（纯展示）：只渲染执行端最近广告的目录；未知/不支持时不出选项。 */
export function ModelPickerPopover({
  view,
  loading = false,
  loadFailed = false,
  onRetry,
  saving = false,
  saveError = null,
  onSelect,
  onRefresh,
  refreshing = false,
  refreshError = null,
  open,
  onOpenChange,
}: ModelPickerPopoverProps) {
  const label = modelPickerLabel(view, loading, loadFailed);
  const supported = Boolean(view?.supported && (view.models.length > 0 || view.groups.length > 0));
  const sections = view ? modelSections(view) : [];
  const sourceNote = modelSourceNote(view);
  const refreshable = canRefreshModelCatalog(view) && Boolean(onRefresh);
  const refreshPending = Boolean(view?.refresh_pending || refreshing);

  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 max-w-[42vw] shrink-0 gap-1 px-1.5 text-xs sm:max-w-52 sm:px-2"
          aria-label={`切换模型：${label}`}
          title={`模型：${label}`}
        >
          <Cpu className="size-3.5 shrink-0" />
          <span className="truncate">{label}</span>
          <ChevronDown className="hidden size-3 shrink-0 text-muted-foreground sm:block" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        className="w-64 max-w-[calc(100vw-2rem)] p-2"
        aria-label="切换模型"
      >
        <div className="space-y-1.5">
          {loading ? (
            <p className="px-2 py-1.5 text-xs text-muted-foreground">读取中…</p>
          ) : null}
          {!loading && loadFailed ? (
            <div className="flex items-center justify-between gap-2 px-2 py-1.5">
              <span role="alert" className="text-xs text-destructive">
                读取模型失败
              </span>
              {onRetry ? (
                <Button type="button" size="sm" variant="outline" onClick={onRetry}>
                  重试
                </Button>
              ) : null}
            </div>
          ) : null}
          {!loading && !loadFailed && view ? (
            <>
              {sourceNote || refreshable ? (
                <div className="flex items-center justify-between gap-2 px-2 py-0.5">
                  <span className="text-[10px] text-muted-foreground">
                    {sourceNote}
                  </span>
                  {refreshable ? (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="h-6 gap-1 px-1.5 text-[11px]"
                      disabled={refreshPending}
                      aria-label="刷新模型目录"
                      title="刷新模型目录"
                      onClick={onRefresh}
                    >
                      <RefreshCw
                        className={cn(
                          "size-3 shrink-0",
                          refreshPending && "animate-spin",
                        )}
                      />
                      {modelRefreshLabel(view, refreshing)}
                    </Button>
                  ) : null}
                </div>
              ) : null}
              {refreshError ? (
                <p
                  role="alert"
                  className="px-2 py-0.5 text-[11px] text-destructive"
                >
                  {refreshError}
                </p>
              ) : null}
              {!supported ? (
                <p role="status" className="px-2 py-1.5 text-xs text-muted-foreground">
                  {view.reason || "执行端未广告可切换模型"}
                </p>
              ) : (
                <>
                  {!view.selection_valid ? (
                    <p role="alert" className="px-2 py-1 text-[11px] text-destructive">
                      当前选择已失效，请重选
                    </p>
                  ) : null}
                  <div className="max-h-[min(60vh,24rem)] space-y-1.5 overflow-y-auto">
                    {sections.map((section) => (
                      <div key={section.key} className="space-y-0.5">
                        {section.title ? (
                          <div className="px-2 pt-1 text-[10px] font-medium text-muted-foreground">
                            {section.title}
                          </div>
                        ) : null}
                        {section.options.map((choice) => {
                          const selected = view.selected_value === choice.value;
                          const note = modelChoiceNote(view, choice);
                          return (
                            <Button
                              key={choice.value}
                              type="button"
                              variant={selected ? "secondary" : "ghost"}
                              size="sm"
                              className="h-auto w-full justify-start gap-1.5 px-2 py-1.5 text-left"
                              aria-pressed={selected}
                              disabled={saving}
                              title={choice.description || choice.value}
                              onClick={() => onSelect(choice.value)}
                            >
                              <Check
                                className={cn(
                                  "size-3.5 shrink-0",
                                  selected ? "opacity-100" : "opacity-0",
                                )}
                              />
                              <span className="min-w-0 flex-1 truncate text-xs">
                                {choice.name}
                              </span>
                              {note ? (
                                <span className="shrink-0 text-[10px] text-muted-foreground">
                                  {note}
                                </span>
                              ) : null}
                            </Button>
                          );
                        })}
                      </div>
                    ))}
                  </div>
                </>
              )}
              {saving ? (
                <div className="flex items-center gap-1 px-2 pt-1 text-[11px] text-muted-foreground">
                  <Loader2 className="size-3 animate-spin" />
                  保存中…
                </div>
              ) : null}
              {saveError ? (
                <p role="alert" className="px-2 pt-1 text-[11px] text-destructive">
                  {saveError}
                </p>
              ) : null}
            </>
          ) : null}
        </div>
      </PopoverContent>
    </Popover>
  );
}

/** 对话页头的模型切换：服务端持久化，刷新后仍是同一份选择。 */
export function ChatModelPicker({ agentId }: { agentId: AgentId }) {
  const [open, setOpen] = useState(false);
  const selection = useModelSelection(agentId);
  const mutation = useSetModelSelection(agentId);
  const refreshMutation = useRefreshModelSelection(agentId);
  const loadFailed = selection.isError && !selection.data;
  const saveError =
    mutation.error instanceof Error
      ? mutation.error.message
      : mutation.error
        ? "保存失败"
        : null;
  const refreshError =
    refreshMutation.error instanceof Error
      ? refreshMutation.error.message
      : refreshMutation.error
        ? "刷新失败"
        : null;

  return (
    <ModelPickerPopover
      view={selection.data}
      loading={selection.isPending && !selection.data}
      loadFailed={loadFailed}
      onRetry={() => {
        void selection.refetch();
      }}
      saving={mutation.isPending}
      saveError={saveError}
      onSelect={(value) => mutation.mutate(value)}
      onRefresh={() => refreshMutation.mutate()}
      refreshing={refreshMutation.isPending}
      refreshError={refreshError}
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) {
          mutation.reset();
          refreshMutation.reset();
          void selection.refetch();
        }
      }}
    />
  );
}
