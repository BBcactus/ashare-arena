/**
 * 绑定 / 解绑 Agent 弹窗（T2.1）：都用 `FormDialog` + 可搜索 Agent 选择器。
 *
 * - 绑定：列出所有 Agent，已绑定的置灰并写明「已绑定」；一个账户同时只能绑一个，
 *   第一个绑定自动成为默认（文案同旧页）；
 * - 解绑：只列当前已绑定的 Agent（一个账户通常只有一个），写清解绑后失去什么、保留什么；
 * - 两者错误统一经 `adminErrorMessage` 展示，失败不关弹窗。
 */
import * as React from "react";

import {
  bindAdminAccount,
  unbindAdminAccount,
  type AdminAccount,
  type AdminAgentOption,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { adminInvalidationKeys } from "../../api/invalidate";
import { FormDialog } from "../../ui/form-dialog";
import {
  SELECT_AGENT_ERROR,
  SELECT_UNBIND_AGENT_ERROR,
  bindSuccessToast,
  filterAgents,
  unbindSuccessToast,
} from "./account-model";
import { OptionPicker, type OptionPickerItem } from "./OptionPicker";

export interface AgentBindingVariables {
  readonly accountId: string;
  readonly agentId: string;
}

function agentNameOf(
  agents: readonly AdminAgentOption[],
  agentId: string | null,
): string {
  if (!agentId) return "";
  return agents.find((agent) => agent.agent_id === agentId)?.name ?? agentId.slice(0, 8);
}

/* ---------------- 绑定 ---------------- */

export interface BindAgentDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly account: AdminAccount | null;
  readonly agents: readonly AdminAgentOption[];
  readonly agentsLoading?: boolean;
}

export function BindAgentDialog({
  open,
  onOpenChange,
  account,
  agents,
  agentsLoading = false,
}: BindAgentDialogProps) {
  const [selectedAgentId, setSelectedAgentId] = React.useState<string | null>(null);
  const [keyword, setKeyword] = React.useState("");
  const [fieldError, setFieldError] = React.useState<string | null>(null);

  const mutation = useAdminMutation<unknown, AgentBindingVariables>({
    mutationFn: (vars) => bindAdminAccount(vars.accountId, vars.agentId),
    invalidates: (vars) =>
      adminInvalidationKeys("accounts.bind", {
        accountId: vars.accountId,
        agentId: vars.agentId,
      }),
    successToast: (vars) =>
      bindSuccessToast(agentNameOf(agents, vars.agentId)),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
  });

  const wasOpenRef = React.useRef(false);
  const accountId = account?.account_id ?? null;
  React.useEffect(() => {
    if (open && !wasOpenRef.current) {
      setSelectedAgentId(null);
      setKeyword("");
      setFieldError(null);
      mutation.reset();
    }
    wasOpenRef.current = open;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, accountId]);

  const boundIds = React.useMemo(
    () => new Set(account?.bound_agent_ids ?? []),
    [account],
  );
  const items: OptionPickerItem[] = filterAgents(agents, keyword, (agent) =>
    labelOf(AGENT_STATUS_LABEL, agent.status),
  ).map((agent) => {
    const bound = boundIds.has(agent.agent_id);
    return {
      id: agent.agent_id,
      label: agent.name,
      meta: `#${agent.agent_id} · ${labelOf(AGENT_STATUS_LABEL, agent.status)} 状态`,
      disabled: bound,
      disabledLabel: bound ? "已绑定" : undefined,
    };
  });
  const emptyText = keyword.trim()
    ? `没有匹配「${keyword.trim()}」的 Agent`
    : "没有 Agent";

  const handleSubmit = () => {
    if (!account || mutation.isPending) return;
    if (!selectedAgentId) {
      setFieldError(SELECT_AGENT_ERROR);
      return;
    }
    setFieldError(null);
    mutation.reset();
    mutation.mutate({ accountId: account.account_id, agentId: selectedAgentId });
  };

  return (
    <FormDialog
      open={open && account !== null}
      onOpenChange={onOpenChange}
      title="绑定 Agent"
      description="一个账户同时只能绑一个 Agent，第一个绑定自动成为默认。"
      submitLabel="绑定"
      pendingLabel="绑定中…"
      isPending={mutation.isPending}
      error={mutation.isError ? adminErrorMessage(mutation.error) : null}
      dirty={selectedAgentId !== null}
      onSubmit={handleSubmit}
    >
      <OptionPicker
        id="bind-agent"
        label="选择 Agent"
        required
        error={fieldError}
        searchValue={keyword}
        onSearchChange={setKeyword}
        searchPlaceholder="搜索 Agent"
        searchLabel="搜索 Agent"
        items={items}
        selectedId={selectedAgentId}
        onSelect={(id) => {
          setSelectedAgentId(id);
          setFieldError(null);
        }}
        emptyText={emptyText}
        isLoading={agentsLoading}
      />
    </FormDialog>
  );
}

/* ---------------- 解绑 ---------------- */

export interface UnbindAgentDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly account: AdminAccount | null;
  readonly agents: readonly AdminAgentOption[];
}

export function UnbindAgentDialog({
  open,
  onOpenChange,
  account,
  agents,
}: UnbindAgentDialogProps) {
  const [selectedAgentId, setSelectedAgentId] = React.useState<string | null>(null);
  const [keyword, setKeyword] = React.useState("");
  const [fieldError, setFieldError] = React.useState<string | null>(null);

  const mutation = useAdminMutation<unknown, AgentBindingVariables>({
    mutationFn: (vars) => unbindAdminAccount(vars.accountId, vars.agentId),
    invalidates: (vars) =>
      adminInvalidationKeys("accounts.unbind", {
        accountId: vars.accountId,
        agentId: vars.agentId,
      }),
    successToast: (vars) =>
      unbindSuccessToast(agentNameOf(agents, vars.agentId)),
    toastOnError: false,
    onSuccess: () => onOpenChange(false),
  });

  const wasOpenRef = React.useRef(false);
  const accountId = account?.account_id ?? null;
  React.useEffect(() => {
    if (open && !wasOpenRef.current) {
      setSelectedAgentId(null);
      setKeyword("");
      setFieldError(null);
      mutation.reset();
    }
    wasOpenRef.current = open;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, accountId]);

  const boundItems: OptionPickerItem[] = (account?.bound_agent_ids ?? []).map((id) => {
    const agent = agents.find((item) => item.agent_id === id);
    return {
      id,
      label: agent?.name ?? id.slice(0, 8),
      meta: `#${id}`,
    };
  });
  const key = keyword.trim().toLowerCase();
  const items = key
    ? boundItems.filter((item) =>
        [item.label, item.meta ?? "", item.id].join(" ").toLowerCase().includes(key),
      )
    : boundItems;
  const emptyText = key
    ? `没有匹配「${keyword.trim()}」的已绑定 Agent`
    : "这个账户还没有绑定 Agent";

  const handleSubmit = () => {
    if (!account || mutation.isPending) return;
    if (!selectedAgentId) {
      setFieldError(SELECT_UNBIND_AGENT_ERROR);
      return;
    }
    setFieldError(null);
    mutation.reset();
    mutation.mutate({ accountId: account.account_id, agentId: selectedAgentId });
  };

  return (
    <FormDialog
      open={open && account !== null}
      onOpenChange={onOpenChange}
      title="解绑 Agent"
      description={
        account
          ? `解绑后该 Agent 不能再操作「${account.name}」；账户资金、持仓与流水保留，之后可重新绑定。`
          : undefined
      }
      submitLabel="解绑"
      pendingLabel="解绑中…"
      isPending={mutation.isPending}
      error={mutation.isError ? adminErrorMessage(mutation.error) : null}
      dirty={selectedAgentId !== null}
      onSubmit={handleSubmit}
    >
      <OptionPicker
        id="unbind-agent"
        label="已绑定 Agent"
        required
        error={fieldError}
        searchValue={keyword}
        onSearchChange={setKeyword}
        searchPlaceholder="搜索已绑定 Agent"
        searchLabel="搜索已绑定 Agent"
        items={items}
        selectedId={selectedAgentId}
        onSelect={(id) => {
          setSelectedAgentId(id);
          setFieldError(null);
        }}
        emptyText={emptyText}
      />
    </FormDialog>
  );
}
