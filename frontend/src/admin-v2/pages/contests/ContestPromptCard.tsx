/**
 * 比赛提示词卡片（T2.3）：展示/编辑某场比赛绑定的提示词正文。
 *
 * - 只读态（已开赛或无写入权限）用统一 `Markdown` 渲染；可编辑态显示模板按钮 +
 *   等宽 `Textarea`，保存按钮仅在正文非空且与已存正文不同时可用；
 * - 不改变提示词生成/正文逻辑，只把旧页的加载/错误/空态收敛到 v2 六态原语；
 * - 错误统一经 `adminErrorMessage`，不再直接暴露后端原始 message。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { AdminMarkdown as Markdown } from "../../ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  getAdminContestPrompt,
  listAdminContestPromptPresets,
  updateAdminContestPrompt,
  type AdminContestPrompt,
  type AdminContestPromptPreset,
} from "@/lib/admin-contest-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../ui/async-content";
import { ErrorState } from "../../ui/states";
import { PromptPresetButtons } from "./ContestForms";
import { canSaveContestPrompt } from "./contest-model";

export interface ContestPromptCardProps {
  readonly contestId: number;
  readonly canWrite: boolean;
}

export function ContestPromptCard({
  contestId,
  canWrite,
}: ContestPromptCardProps) {
  const prompt = useQuery({
    queryKey: qk.contests.prompt(contestId),
    queryFn: () => getAdminContestPrompt(contestId),
  });
  const serverEditable = Boolean(prompt.data?.editable);
  const editable = serverEditable && canWrite;
  const presets = useQuery({
    queryKey: qk.contests.promptPresets(),
    queryFn: listAdminContestPromptPresets,
    staleTime: 5 * 60_000,
    enabled: editable,
  });
  const [text, setText] = React.useState<string | null>(null);
  const [selectedPresetKey, setSelectedPresetKey] = React.useState<string | null>(
    null,
  );
  const [error, setError] = React.useState<string | null>(null);

  const currentText = text ?? prompt.data?.prompt_text ?? "";
  const hasText = currentText.trim() !== "";

  const save = useAdminMutation<AdminContestPrompt, void>({
    mutationFn: () => updateAdminContestPrompt(contestId, currentText),
    invalidates: () =>
      adminInvalidationKeys("contests.updatePrompt", { contestId }),
    successToast: "比赛提示词已保存",
    toastOnError: false,
    onSuccess: () => {
      setText(null);
      setError(null);
    },
    onError: (cause) => setError(adminErrorMessage(cause)),
  });

  const applyPreset = (preset: AdminContestPromptPreset) => {
    setText(preset.text);
    setSelectedPresetKey(preset.key);
    toast.success(`已套用 ${preset.name} 模板，可继续修改`);
  };

  const submit = () => {
    if (!canSaveContestPrompt(prompt.data?.prompt_text, currentText, save.isPending)) {
      return;
    }
    setError(null);
    save.mutate();
  };

  return (
    <Card data-slot="contest-prompt-card">
      <CardHeader className="flex flex-row items-center justify-between gap-2 space-y-0">
        <CardTitle className="text-base">比赛提示词</CardTitle>
        {prompt.data?.prompt_version != null ? (
          <Badge variant="outline">v{prompt.data.prompt_version}</Badge>
        ) : null}
      </CardHeader>
      <CardContent className="space-y-3">
        {prompt.isLoading ? (
          <div data-slot="contest-prompt-loading" className="space-y-2">
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-40 w-full" />
          </div>
        ) : prompt.isError ? (
          <ErrorState
            message={adminErrorMessage(prompt.error)}
            requestId={asyncErrorRequestId(prompt.error)}
            onRetry={() => void prompt.refetch()}
          />
        ) : (
          <>
            {editable ? (
              <PromptPresetButtons
                presets={presets.data ?? []}
                loading={presets.isLoading}
                activeKey={selectedPresetKey ?? undefined}
                onApply={applyPreset}
              />
            ) : (
              <p className="text-xs text-muted-foreground">
                {serverEditable
                  ? "当前管理员没有比赛写入权限，仅可查看"
                  : "已开赛不可修改"}
              </p>
            )}

            {hasText ? (
              editable ? (
                <Textarea
                  value={currentText}
                  onChange={(event) => setText(event.target.value)}
                  rows={10}
                  maxLength={100000}
                  className="max-h-96 resize-y overflow-y-auto font-mono text-xs"
                  aria-label="比赛提示词内容"
                />
              ) : (
                <div className="max-h-80 overflow-y-auto rounded-md border bg-muted/20 p-4">
                  <Markdown>{currentText}</Markdown>
                </div>
              )
            ) : (
              <p className="rounded-md border border-dashed p-4 text-sm text-muted-foreground">
                尚未生成
              </p>
            )}

            {error ? (
              <p role="alert" className="text-sm text-destructive">
                {error}
              </p>
            ) : null}

            {editable ? (
              <div className="flex justify-end">
                <Button
                  type="button"
                  size="sm"
                  disabled={!canSaveContestPrompt(
                    prompt.data?.prompt_text,
                    currentText,
                    save.isPending,
                  )}
                  aria-busy={save.isPending || undefined}
                  onClick={submit}
                >
                  {save.isPending ? "保存中…" : "保存提示词"}
                </Button>
              </div>
            ) : null}
          </>
        )}
      </CardContent>
    </Card>
  );
}
