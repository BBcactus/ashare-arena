/**
 * 提示词模板管理抽屉（T2.3）：旧 `AdminContestPromptPresetsDialog` 收敛为 `DetailSheet`。
 *
 * - 左列模板列表 + 「新建模板」，右列编辑器（编辑/预览切换、保存、另存为、恢复默认/删除）；
 * - 保存带乐观锁版本号 `expected_version`；删除/恢复默认走 `ConfirmDialog`；
 * - 只读管理员（无 `contest:contest:write`）可看模板与预览，但输入与保存按钮禁用；
 * - 「保存仅影响后续套用；已有赛事的提示词保持原样。」属于不写会误判的约束，保留。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Files, Plus } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { AdminMarkdown as Markdown } from "../../ui/markdown";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  deleteAdminContestPromptPreset,
  listAdminContestPromptPresets,
  saveAdminContestPromptPreset,
  type AdminContestPromptPreset,
} from "@/lib/admin-contest-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../ui/async-content";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DetailSheet } from "../../ui/detail-sheet";
import { Field } from "../../ui/field";
import { EmptyState, ErrorState } from "../../ui/states";
import {
  buildPromptPresetSaveInput,
  canSavePromptPreset,
  duplicatePromptPreset,
} from "./contest-model";

type PromptPresetEditorMode = "edit" | "preview";
type PresetSelection = "new" | AdminContestPromptPreset | null;

const EDITOR_MODE_OPTIONS = [
  { value: "edit", label: "编辑" },
  { value: "preview", label: "预览" },
] as const;

export interface PromptPresetsSheetProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly canWrite: boolean;
}

export function PromptPresetsSheet({
  open,
  onOpenChange,
  canWrite,
}: PromptPresetsSheetProps) {
  const presets = useQuery({
    queryKey: qk.contests.promptPresets(),
    queryFn: listAdminContestPromptPresets,
    enabled: open,
  });
  const [selection, setSelection] = React.useState<PresetSelection>(null);
  const data = presets.data ?? [];
  const current =
    selection === "new" ? null : (selection ?? data[0] ?? null);
  const showEditor = selection === "new" || current !== null;

  const handleOpenChange = (next: boolean) => {
    if (!next) setSelection(null);
    onOpenChange(next);
  };

  return (
    <DetailSheet
      open={open}
      onOpenChange={handleOpenChange}
      title="提示词模板管理"
      description={
        <span className="sr-only">
          管理比赛提示词模板，支持编辑、预览与另存。
        </span>
      }
      width="lg"
    >
      <DetailSheet.Body className="grid gap-4 sm:grid-cols-[180px_minmax(0,1fr)]">
        <div className="space-y-2" aria-label="模板列表">
          {canWrite ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="w-full justify-start gap-1"
              aria-pressed={selection === "new"}
              onClick={() => setSelection("new")}
            >
              <Plus aria-hidden="true" />
              新建模板
            </Button>
          ) : null}

          {presets.isLoading ? (
            <Skeleton className="h-8 w-full" />
          ) : presets.isError ? (
            <ErrorState
              message={adminErrorMessage(presets.error)}
              requestId={asyncErrorRequestId(presets.error)}
              onRetry={() => void presets.refetch()}
            />
          ) : data.length === 0 ? (
            <EmptyState message="还没有模板" inline />
          ) : (
            <div className="flex flex-col gap-1" role="list">
              {data.map((preset) => {
                const active = selection !== "new" && current?.key === preset.key;
                return (
                  <Button
                    key={preset.key}
                    type="button"
                    size="sm"
                    variant={active ? "secondary" : "ghost"}
                    className="justify-start"
                    role="listitem"
                    aria-pressed={active}
                    onClick={() => setSelection(preset)}
                  >
                    {preset.name}
                  </Button>
                );
              })}
            </div>
          )}
        </div>

        <div className="min-w-0">
          {showEditor ? (
            <PresetEditor
              key={`${current?.key ?? "new"}-${current?.version ?? 0}-${current?.name ?? ""}`}
              preset={current}
              canWrite={canWrite}
              onSaved={(saved) => setSelection(saved ?? null)}
              onDuplicate={(draft) => setSelection(draft)}
            />
          ) : presets.isLoading ? (
            <Skeleton className="h-64 w-full" />
          ) : presets.isError ? null : (
            <EmptyState message="还没有模板" />
          )}
        </div>
      </DetailSheet.Body>
    </DetailSheet>
  );
}

export interface PresetEditorProps {
  readonly preset: AdminContestPromptPreset | null;
  readonly canWrite: boolean;
  readonly onSaved: (saved: AdminContestPromptPreset | null) => void;
  readonly onDuplicate: (draft: AdminContestPromptPreset) => void;
}

export function PresetEditor({
  preset,
  canWrite,
  onSaved,
  onDuplicate,
}: PresetEditorProps) {
  const [name, setName] = React.useState(preset?.name ?? "");
  const [text, setText] = React.useState(preset?.text ?? "");
  const [mode, setMode] = React.useState<PromptPresetEditorMode>("edit");
  const [saveError, setSaveError] = React.useState<string | null>(null);
  const [deleteError, setDeleteError] = React.useState<string | null>(null);
  const [deleteOpen, setDeleteOpen] = React.useState(false);
  const builtin = Boolean(preset?.builtin);

  const save = useAdminMutation<AdminContestPromptPreset, void>({
    mutationFn: () =>
      saveAdminContestPromptPreset(buildPromptPresetSaveInput(preset, name, text)),
    invalidates: () => adminInvalidationKeys("contests.savePromptPreset"),
    successToast: "模板已保存",
    toastOnError: false,
    onSuccess: (saved) => {
      setSaveError(null);
      onSaved(saved);
    },
    onError: (cause) => setSaveError(adminErrorMessage(cause)),
  });

  const remove = useAdminMutation<
    { key: string; restored_default: boolean },
    void
  >({
    mutationFn: () => {
      if (!preset) {
        return Promise.reject(new Error("没有可删除的模板"));
      }
      return deleteAdminContestPromptPreset(preset);
    },
    invalidates: () => adminInvalidationKeys("contests.deletePromptPreset"),
    successToast: builtin ? "已恢复默认模板" : "模板已删除",
    toastOnError: false,
    onSuccess: () => {
      setDeleteError(null);
      setDeleteOpen(false);
      onSaved(null);
    },
    onError: (cause) => setDeleteError(adminErrorMessage(cause)),
  });

  const submitSave = () => {
    if (!canWrite) return;
    if (!canSavePromptPreset(preset, name, text, save.isPending)) return;
    setSaveError(null);
    save.mutate();
  };

  const openDelete = () => {
    setDeleteError(null);
    setDeleteOpen(true);
  };

  const confirmDelete = () => {
    if (!canWrite || !preset || remove.isPending) return;
    remove.mutate();
  };

  return (
    <div data-slot="contest-prompt-preset-editor" className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold text-foreground">
          {preset?.key ? "编辑模板" : "新建模板"}
        </h3>
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge variant="outline">{builtin ? "内置" : "自定义"}</Badge>
          {preset?.version != null ? (
            <Badge variant="outline">v{preset.version}</Badge>
          ) : null}
        </div>
      </div>

      <SegmentedControl<PromptPresetEditorMode>
        options={EDITOR_MODE_OPTIONS}
        value={mode}
        onValueChange={setMode}
      />

      <Field label="模板名称" htmlFor="preset-name">
        <Input
          id="preset-name"
          value={name}
          maxLength={64}
          readOnly={!canWrite}
          onChange={(event) => setName(event.target.value)}
        />
      </Field>

      <Field
        label="提示词正文"
        htmlFor="preset-text"
        hint="保存仅影响后续套用；已有赛事的提示词保持原样。"
      >
        {mode === "edit" ? (
          <Textarea
            id="preset-text"
            value={text}
            onChange={(event) => setText(event.target.value)}
            readOnly={!canWrite}
            rows={16}
            maxLength={100000}
            className="h-[40vh] resize-none overflow-y-auto font-mono text-xs"
          />
        ) : (
          <div className="h-[40vh] overflow-y-auto rounded-md border bg-muted/20 p-4">
            <Markdown>{text || "暂无正文"}</Markdown>
          </div>
        )}
      </Field>

      {saveError ? (
        <p role="alert" className="text-sm text-destructive">
          {saveError}
        </p>
      ) : null}

      <div className="flex flex-wrap items-center justify-between gap-2 pt-2">
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!canWrite}
            onClick={() => onDuplicate(duplicatePromptPreset(preset, name, text))}
          >
            另存为新模板
          </Button>
          {preset?.customized ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="text-destructive hover:text-destructive"
              disabled={!canWrite}
              onClick={openDelete}
            >
              {builtin ? "恢复默认" : "删除"}
            </Button>
          ) : null}
        </div>
        <Button
          type="button"
          size="sm"
          disabled={
            !canWrite || !canSavePromptPreset(preset, name, text, save.isPending)
          }
          aria-busy={save.isPending || undefined}
          onClick={submitSave}
        >
          {save.isPending ? "保存中…" : "保存模板"}
        </Button>
      </div>

      <ConfirmDialog
        open={deleteOpen}
        onOpenChange={(next) => {
          if (!next) {
            if (remove.isPending) return;
            setDeleteOpen(false);
            setDeleteError(null);
          }
        }}
        title={`${builtin ? "恢复默认模板" : "删除模板"}「${name}」？`}
        impact={
          <>
            {builtin ? "此模板的自定义修改将丢失。" : "模板删除后不可恢复。"}
            已有赛事的提示词不受影响。
          </>
        }
        confirmLabel={builtin ? "恢复默认" : "删除模板"}
        tone="danger"
        isPending={remove.isPending}
        confirmDisabled={!canWrite || !preset}
        pendingLabel={builtin ? "恢复中…" : "删除中…"}
        error={deleteError}
        onConfirm={confirmDelete}
      />
    </div>
  );
}

/** 页头「提示词模板」按钮 + 模板管理 `DetailSheet`。 */
export function ContestPromptPresetsButton({
  canWrite,
}: {
  readonly canWrite: boolean;
}) {
  const [open, setOpen] = React.useState(false);
  return (
    <>
      <Button type="button" variant="outline" size="sm" onClick={() => setOpen(true)}>
        <Files className="size-3.5" aria-hidden="true" />
        提示词模板
      </Button>
      <PromptPresetsSheet open={open} onOpenChange={setOpen} canWrite={canWrite} />
    </>
  );
}
