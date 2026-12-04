import { hasAdminPermission } from "@/lib/admin-permissions";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Files, Plus } from "lucide-react";
import { toast } from "sonner";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Markdown } from "@/components/ui/markdown";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { adminMeQueryOptions } from "@/lib/admin-api";
import { deleteAdminContestPromptPreset, listAdminContestPromptPresets, saveAdminContestPromptPreset, type AdminContestPromptPreset } from "@/lib/admin-contest-api";
import { cn } from "@/lib/utils";

function PresetEditor({ preset, canWrite, onSaved, onDuplicate }: { preset: AdminContestPromptPreset | null; canWrite: boolean; onSaved: (saved?: AdminContestPromptPreset) => void; onDuplicate: (preset: AdminContestPromptPreset) => void }) {
  const [name, setName] = useState(preset?.name ?? "");
  const [text, setText] = useState(preset?.text ?? "");
  const [mode, setMode] = useState("edit");
  const [deleteOpen, setDeleteOpen] = useState(false);
  const save = useMutation({
    mutationFn: () => saveAdminContestPromptPreset({ key: preset?.key || undefined, name, text, expected_version: preset?.version ?? 0 }),
    onSuccess: (saved) => { toast.success("模板已保存"); onSaved(saved); },
  });
  const remove = useMutation({
    mutationFn: () => deleteAdminContestPromptPreset(preset!),
    onSuccess: () => { setDeleteOpen(false); toast.success(preset?.builtin ? "已恢复默认模板" : "模板已删除"); onSaved(); },
  });
  return <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="flex items-center gap-2"><span className="text-sm font-medium">{preset?.key ? "编辑模板" : "新建模板"}</span>{preset?.key ? <Badge variant="outline">{preset.builtin ? "内置" : "自定义"}{preset.version > 0 ? ` · v${preset.version}` : ""}</Badge> : null}</div>
      <SegmentedControl value={mode} onValueChange={setMode} options={[{ value: "edit", label: "编辑" }, { value: "preview", label: "预览" }]} />
    </div>
    <div className="space-y-1.5"><Label htmlFor="preset-name">模板名称</Label><Input id="preset-name" maxLength={64} value={name} onChange={(event) => setName(event.target.value)} readOnly={!canWrite} /></div>
    <div className="min-h-0 flex-1 space-y-1.5">
      <Label htmlFor="preset-text">提示词正文</Label>
      {mode === "edit" ? <Textarea id="preset-text" value={text} onChange={(event) => setText(event.target.value)} maxLength={100000} readOnly={!canWrite} className="h-[40vh] resize-none font-mono text-xs" /> : <div className="h-[40vh] overflow-y-auto rounded-md border p-4"><Markdown>{text || "暂无正文"}</Markdown></div>}
    </div>
    <p className="text-xs text-muted-foreground">保存仅影响后续套用；已有赛事的提示词保持原样。</p>
    {save.isError ? <p role="alert" className="text-xs text-destructive">{save.error.message}</p> : null}
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="flex gap-1">{preset?.key && canWrite ? <>
        <Button size="sm" variant="ghost" onClick={() => onDuplicate({ ...preset, name, text })}>另存为新模板</Button>
        {preset.customized ? <Button size="sm" variant="ghost" className="text-destructive" onClick={() => setDeleteOpen(true)}>{preset.builtin ? "恢复默认" : "删除"}</Button> : null}
      </> : null}</div>
      {canWrite ? <Button size="sm" disabled={save.isPending || !name.trim() || !text.trim() || (Boolean(preset?.key) && name === preset?.name && text === preset?.text)} onClick={() => save.mutate()}>{save.isPending ? "保存中…" : "保存模板"}</Button> : null}
    </div>
    <Dialog open={deleteOpen} onOpenChange={setDeleteOpen}><DialogContent><DialogHeader><DialogTitle>{preset?.builtin ? "恢复默认模板" : "删除模板"}「{preset?.name}」？</DialogTitle><DialogDescription>{preset?.builtin ? "此模板的自定义修改将丢失。" : "模板删除后不可恢复。"}已有赛事的提示词不受影响。</DialogDescription></DialogHeader>
      {remove.isError ? <p className="text-xs text-destructive">{remove.error.message}</p> : null}
      <DialogFooter><Button variant="outline" onClick={() => setDeleteOpen(false)}>取消</Button><Button variant="destructive" disabled={remove.isPending} onClick={() => remove.mutate()}>{remove.isPending ? "提交中…" : preset?.builtin ? "恢复默认" : "删除"}</Button></DialogFooter>
    </DialogContent></Dialog>
  </div>;
}

export function AdminContestPromptPresetsDialog() {
  const [open, setOpen] = useState(false);
  const [selection, setSelection] = useState<AdminContestPromptPreset | "new" | null>(null);
  const queryClient = useQueryClient();
  const query = useQuery({ queryKey: ["admin", "contest-prompt-presets"], queryFn: listAdminContestPromptPresets, enabled: open });
  const me = useQuery(adminMeQueryOptions);
  const canWrite = hasAdminPermission(me.data?.permissions, "contest:contest:write");
  const current = selection === "new" ? null : selection ?? query.data?.[0] ?? null;
  return <Dialog open={open} onOpenChange={(value) => { setOpen(value); if (!value) setSelection(null); }}>
    <DialogTrigger asChild><Button size="sm" variant="outline"><Files />提示词模板</Button></DialogTrigger>
    <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-4xl">
      <DialogHeader><DialogTitle>提示词模板管理</DialogTitle><DialogDescription className="sr-only">管理比赛提示词模板，支持编辑、预览与另存。</DialogDescription></DialogHeader>
      {query.isPending ? <Skeleton className="h-80 w-full" /> : query.isError ? <ErrorState message={query.error.message} onRetry={() => void query.refetch()} /> : <div className="grid min-h-0 gap-4 sm:grid-cols-[180px_minmax(0,1fr)]">
        <div className="space-y-2 sm:border-r sm:pr-4">
          {canWrite ? <Button size="sm" variant="outline" className="w-full" onClick={() => setSelection("new")}><Plus />新建模板</Button> : null}
          <div className="flex gap-1 overflow-x-auto sm:max-h-[50vh] sm:flex-col sm:overflow-y-auto">
            {query.data?.map((preset) => <Button key={preset.key} size="sm" variant={current?.key === preset.key ? "secondary" : "ghost"} className={cn("shrink-0 justify-start", "sm:w-full")} onClick={() => setSelection(preset)}>{preset.name}</Button>)}
          </div>
          {!query.data?.length && selection !== "new" ? <EmptyState message="还没有模板" /> : null}
        </div>
        <PresetEditor key={current ? `${current.key}-${current.version}-${current.name}` : "new"} preset={current} canWrite={canWrite} onSaved={async (saved) => { await queryClient.invalidateQueries({ queryKey: ["admin", "contest-prompt-presets"] }); setSelection(saved ?? null); }} onDuplicate={(preset) => setSelection({ ...preset, key: "", name: `${preset.name} 副本`, version: 0, builtin: false, customized: false })} />
      </div>}
    </DialogContent>
  </Dialog>;
}
