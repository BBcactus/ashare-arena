/**
 * Agent 列表的两个确认 / 表单对话框（T2.6，parity #7）：
 * - `AgentBindingDialog`：绑定角色与打法（只提交变化字段；可清空打法；可搜索）；
 * - `AgentDisableDialog`：停用确认（终态，写清保留什么、失去什么，danger tone）。
 */
import * as React from "react";
import type { AdminAgentBindingInput, AdminAgentRow } from "@/lib/admin-api";
import { updateAdminAgent } from "@/lib/admin-api";
import type { AgentId } from "@/lib/identity-ids";
import { SearchInput } from "@/components/ui/search-input";
import { Button } from "@/components/ui/button";
import { adminInvalidationKeys } from "../../api/invalidate";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { FormDialog } from "../../ui/form-dialog";
import { Field } from "../../ui/field";
import {
  agentBindingDirty,
  agentBindingFailureMessage,
  agentBindingFormFromRow,
  agentBindingSavedToast,
  agentRolePersona,
  buildAgentBindingInput,
  filterPlaybookOptions,
  filterRoleOptions,
  type AgentBindingFormValues,
} from "./agent-model";
import { useStrategyOptions } from "./use-strategy-options";

const BINDING_SUBMIT_LABEL = "保存";
const BINDING_PENDING_LABEL = "保存中…";

export interface AgentBindingDialogProps {
  readonly open: boolean;
  readonly agent: AdminAgentRow | null;
  readonly onOpenChange: (open: boolean) => void;
}

export function AgentBindingDialog({
  open,
  agent,
  onOpenChange,
}: AgentBindingDialogProps) {
  const { roleNames, roleByName, playbookOptions, playbookNameById, rolesLoading } =
    useStrategyOptions();
  const [form, setForm] = React.useState<AgentBindingFormValues>(() =>
    agent ? agentBindingFormFromRow(agent) : { role: "", playbookId: "" },
  );
  const [roleQuery, setRoleQuery] = React.useState("");
  const [playbookQuery, setPlaybookQuery] = React.useState("");

  // 每次换 Agent（或重新打开）按该行当前值重新起表单。
  const agentKey = agent ? `${agent.id}:${agent.role}:${agent.playbook_id ?? ""}` : "none";
  const lastKeyRef = React.useRef(agentKey);
  React.useEffect(() => {
    if (lastKeyRef.current === agentKey) return;
    lastKeyRef.current = agentKey;
    setForm(agent ? agentBindingFormFromRow(agent) : { role: "", playbookId: "" });
    setRoleQuery("");
    setPlaybookQuery("");
  }, [agentKey, agent]);

  const save = useAdminMutation({
    mutationFn: ({ agentId, input }: { agentId: AgentId; input: AdminAgentBindingInput }) =>
      updateAdminAgent(agentId, input),
    invalidates: (vars) => adminInvalidationKeys("agents.update", { agentId: vars.agentId }),
    successToast: () => agentBindingSavedToast(agent?.name),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
  });

  if (!agent) return null;

  const dirty = agentBindingDirty(agent, form);
  const filteredRoles = filterRoleOptions(
    roleNames.map((name) => ({ name, tags: [] as readonly string[] })),
    roleQuery,
  );
  const filteredPlaybooks = filterPlaybookOptions(playbookOptions, playbookQuery);
  const selectedPlaybookLabel =
    form.playbookId !== ""
      ? (() => {
          const found = playbookOptions.find((item) => String(item.id) === form.playbookId);
          if (found) return found.label;
          const id = Number(form.playbookId);
          const name = Number.isFinite(id) ? playbookNameById.get(id) : undefined;
          return name ? `${name} · #${form.playbookId}` : `#${form.playbookId}`;
        })()
      : null;
  const persona = agentRolePersona(form.role, roleByName);

  const handleSubmit = () => {
    const input = buildAgentBindingInput(agent, form);
    if (!input) {
      onOpenChange(false);
      return;
    }
    save.mutate({ agentId: agent.id, input });
  };

  return (
    <FormDialog
      open={open}
      onOpenChange={onOpenChange}
      title={`绑定 · ${agent.name}`}
      submitLabel={BINDING_SUBMIT_LABEL}
      pendingLabel={BINDING_PENDING_LABEL}
      isPending={save.isPending}
      error={save.error ? agentBindingFailureMessage(save.error) : null}
      dirty={dirty}
      onSubmit={handleSubmit}
    >
      <Field label="角色" htmlFor="agent-binding-role-search">
        <div className="space-y-2">
          <SearchInput
            id="agent-binding-role-search"
            value={roleQuery}
            onChange={(event) => setRoleQuery(event.target.value)}
            placeholder="搜索角色"
            aria-label="搜索角色"
            onClear={() => setRoleQuery("")}
            className="w-full sm:w-64"
          />
          <div
            role="group"
            aria-label="角色选项"
            className="flex max-h-36 flex-wrap gap-1.5 overflow-y-auto"
          >
            {rolesLoading ? (
              <span className="text-xs text-muted-foreground">加载中…</span>
            ) : filteredRoles.length === 0 ? (
              <span className="text-xs text-muted-foreground">
                {roleNames.length === 0 ? "暂无可选角色" : "没有匹配的角色"}
              </span>
            ) : (
              filteredRoles.map((option) => {
                const active = form.role === option.name;
                return (
                  <Button
                    key={option.name}
                    type="button"
                    size="sm"
                    variant={active ? "default" : "outline"}
                    aria-pressed={active}
                    onClick={() => setForm((prev) => ({ ...prev, role: option.name }))}
                  >
                    {option.name}
                  </Button>
                );
              })
            )}
          </div>
          {form.role ? (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => setForm((prev) => ({ ...prev, role: "" }))}
            >
              不绑定角色
            </Button>
          ) : null}
          {persona ? (
            <p className="line-clamp-2 text-xs text-muted-foreground">{persona}</p>
          ) : null}
        </div>
      </Field>

      <Field label="打法" htmlFor="agent-binding-playbook-search">
        <div className="space-y-2">
          <SearchInput
            id="agent-binding-playbook-search"
            value={playbookQuery}
            onChange={(event) => setPlaybookQuery(event.target.value)}
            placeholder="搜索打法"
            aria-label="搜索打法"
            onClear={() => setPlaybookQuery("")}
            className="w-full sm:w-64"
          />
          <div
            role="group"
            aria-label="打法选项"
            className="flex max-h-40 flex-wrap gap-1.5 overflow-y-auto"
          >
            {filteredPlaybooks.length === 0 ? (
              <span className="text-xs text-muted-foreground">
                {playbookOptions.length === 0 ? "暂无可选打法" : "没有匹配的打法"}
              </span>
            ) : (
              filteredPlaybooks.map((option) => {
                const active = form.playbookId === String(option.id);
                return (
                  <Button
                    key={option.id}
                    type="button"
                    size="sm"
                    variant={active ? "default" : "outline"}
                    aria-pressed={active}
                    onClick={() =>
                      setForm((prev) => ({ ...prev, playbookId: String(option.id) }))
                    }
                  >
                    {option.label}
                  </Button>
                );
              })
            )}
          </div>
          {form.playbookId !== "" ? (
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs text-muted-foreground">{selectedPlaybookLabel}</span>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => setForm((prev) => ({ ...prev, playbookId: "" }))}
              >
                不绑定
              </Button>
            </div>
          ) : null}
        </div>
      </Field>
    </FormDialog>
  );
}

export interface AgentDisableDialogProps {
  readonly open: boolean;
  readonly agent: AdminAgentRow | null;
  readonly isPending?: boolean;
  readonly error?: string | null;
  readonly onOpenChange: (open: boolean) => void;
  readonly onConfirm: () => void;
}

const DISABLE_IMPACT = "停用后不再唤醒，且不能改回。账户、持仓与记忆保留。";

export function AgentDisableDialog({
  open,
  agent,
  isPending = false,
  error = null,
  onOpenChange,
  onConfirm,
}: AgentDisableDialogProps) {
  return (
    <ConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      title={`停用 · ${agent?.name ?? "Agent"}`}
      impact={DISABLE_IMPACT}
      confirmLabel="停用"
      pendingLabel="停用中…"
      tone="danger"
      isPending={isPending}
      error={error}
      onConfirm={onConfirm}
    />
  );
}
