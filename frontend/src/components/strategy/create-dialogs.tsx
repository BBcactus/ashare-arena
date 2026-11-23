/**
 * 弹窗内新建角色 / 打法（agent 编辑弹窗复用）。
 *
 * 不跳页、不关外层弹窗：创建成功后回调新条目，调用方刷新下拉并自动选中。
 */
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { AiDraftBox } from "@/components/strategy/ai-draft-box";
import {
  buildRoleBody,
  EMPTY_ROLE_FORM,
  RoleFields,
  roleToForm,
  type RoleForm,
} from "@/components/strategy/role-form";
import {
  buildPlaybookBody,
  draftToPlaybookForm,
  EMPTY_PLAYBOOK_FORM,
  PlaybookFields,
  type PlaybookForm,
} from "@/components/strategy/playbook-form";
import {
  aiDraftPlaybook,
  aiDraftRole,
  createPlaybook,
  createRole,
  listPlaybooks,
} from "@/lib/strategy-api";
import type {
  StrategyPlaybook,
  StrategyPlaybookCreateBody,
  StrategyRoleCreateBody,
} from "@/lib/strategy-types";

const ROLES_KEY = ["strategy", "roles"] as const;
const PLAYBOOKS_KEY = ["strategy", "playbooks"] as const;

export function RoleCreateDialog({
  open,
  onOpenChange,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: (name: string) => void;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<RoleForm>({ ...EMPTY_ROLE_FORM });
  const [error, setError] = useState<string | null>(null);

  const playbooks = useQuery({
    queryKey: ["strategy", "playbooks", "active"],
    queryFn: () => listPlaybooks({ status: "active" }),
    staleTime: 60_000,
    enabled: open,
  });
  const playbookItems = (playbooks.data?.fact?.items ?? []).map((item) => ({
    key: item.key,
    name: item.name,
    source: item.source,
  }));

  useEffect(() => {
    if (open) {
      setForm({ ...EMPTY_ROLE_FORM });
      setError(null);
    }
  }, [open]);

  const create = useMutation({
    mutationFn: (body: StrategyRoleCreateBody) => createRole(body),
    onSuccess: (result) => {
      const role = result.fact?.role;
      void queryClient.invalidateQueries({ queryKey: ROLES_KEY });
      onOpenChange(false);
      if (role) onCreated(role.name);
    },
    onError: (cause: Error) => setError(cause.message),
  });

  function submit() {
    setError(null);
    const body = buildRoleBody(form);
    if (typeof body === "string") {
      setError(body);
      return;
    }
    create.mutate(body);
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>新建角色</DialogTitle>
          <DialogDescription>
            角色归当前用户私有；同一用户名下所有 agent 都能用，换用户登录看不到。
          </DialogDescription>
        </DialogHeader>
        <AiDraftBox
          placeholder="一句话描述角色，如「稳健低吸，只做主线回踩」"
          onGenerate={async (prompt) => {
            const result = await aiDraftRole(prompt);
            if (!result.fact?.draft) throw new Error("模型没有返回角色草稿");
            setForm(roleToForm(result.fact.draft));
            return result.fact.warnings ?? [];
          }}
        />
        <RoleFields form={form} setForm={setForm} playbooks={playbookItems} />
        {error ? <p className="text-sm text-destructive">{error}</p> : null}
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button disabled={create.isPending} onClick={submit}>
            {create.isPending ? "创建中…" : "创建"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function PlaybookCreateDialog({
  open,
  onOpenChange,
  onCreated,
  agentId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: (playbook: StrategyPlaybook) => void;
  agentId?: number | null;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<PlaybookForm>({ ...EMPTY_PLAYBOOK_FORM });
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (open) {
      setForm({ ...EMPTY_PLAYBOOK_FORM });
      setError(null);
    }
  }, [open]);

  const create = useMutation({
    mutationFn: (body: StrategyPlaybookCreateBody) => createPlaybook(body),
    onSuccess: (result) => {
      const playbook = result.fact?.playbook;
      void queryClient.invalidateQueries({ queryKey: PLAYBOOKS_KEY });
      void queryClient.invalidateQueries({ queryKey: ["strategy", "playbooks"] });
      onOpenChange(false);
      if (playbook) onCreated(playbook);
    },
    onError: (cause: Error) => setError(cause.message),
  });

  function submit() {
    setError(null);
    const body = buildPlaybookBody(form, agentId);
    if (typeof body === "string") {
      setError(body);
      return;
    }
    create.mutate(body);
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>新建打法</DialogTitle>
          <DialogDescription>
            key 是机器标识，建成后不能改；规则写进 template，先保存为草稿再启用。
          </DialogDescription>
        </DialogHeader>
        <AiDraftBox
          placeholder="一句话描述打法，如「主线首板回踩 5 日线低吸」"
          onGenerate={async (prompt) => {
            const result = await aiDraftPlaybook(prompt);
            if (!result.fact?.draft) throw new Error("模型没有返回打法草稿");
            setForm(draftToPlaybookForm(result.fact.draft));
            return result.fact.warnings ?? [];
          }}
        />
        <PlaybookFields form={form} setForm={setForm} keyEditable />
        {error ? <p className="text-sm text-destructive">{error}</p> : null}
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button disabled={create.isPending} onClick={submit}>
            {create.isPending ? "创建中…" : "创建"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
