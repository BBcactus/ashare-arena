import type { AgentId } from "@/lib/identity-ids";
/**
 * 登录态相关的查询 hooks。
 * queryKey 约定：['user', resource]、['user', 'agents']。
 */
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiGet, apiPatch, apiPost, apiPut } from "@/lib/api";
import type { ActivityCategory, ActivityFact } from "@/lib/agent-types";
import { useAuthStore } from "@/lib/auth-storage";
import type { PaginationMeta } from "@/lib/types";
import {
  closeMyAgentAgenda,
  createMyAgent,
  deleteMyAgent,
  fetchAgentActions,
  fetchAgentDeletePreview,
  fetchAgentEvents,
  fetchAgentHistory,
  fetchAgentMemory,
  fetchAgentMemoryFile,
  fetchAgentMemoryFiles,
  fetchAgentSessionDigest,
  fetchAgentSessionDigests,
  fetchAgentSessionSearch,
  fetchAgentNotes,
  fetchConnect,
  fetchListenerStatus,
  fetchMe,
  fetchMyAgent,
  fetchMyAgents,
  fetchMyKeys,
  issueMyKey,
  issuePairingCode,
  revokeMyKey,
  setAgentPermissionMode,
  setAgentWebAccess,
  setMyAgentStatus,
  unbindMyAgent,
  updateMyAgent,
  type AgentEngine,
  type AgentListFact,
  type LocalToolInfo,
  type MyAgentFilter,
  type UpdateMyAgentInput, fetchMyAgentCapabilityUpgrades,} from "@/lib/user-auth";

export function useSession() {
  return useAuthStore((state) => state.token);
}

export function useUserMe() {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "me"],
    queryFn: fetchMe,
    enabled: Boolean(token),
    retry: false,
    staleTime: 60_000,
  });
}

/** 我的 agent（后端分页）：`page` 从 1 起，切页要重新请求，不做前端假分页。 */
export function useMyAgents(
  page = 1,
  pageSize = 20,
  status: MyAgentFilter | "" = ""
) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agents", page, pageSize, status],
    queryFn: () => fetchMyAgents(page, pageSize, status),
    enabled: Boolean(token),
    retry: false,
    staleTime: 15_000,
    refetchInterval: 30_000,
  });
}

/** 删除预检：弹窗打开时才查，决定文案写「彻底移除」还是「保留历史」。 */
export function useAgentDeletePreview(agentId: AgentId | null, enabled = true) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "delete-preview"],
    queryFn: () => fetchAgentDeletePreview(agentId!),
    enabled: Boolean(token) && agentId != null && enabled,
    retry: false,
    staleTime: 0,
  });
}

/** 单个 agent 的详情（含历史条数/最近时间）；别人的 id 后端返 404。 */
export function useMyAgent(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId],
    queryFn: () => fetchMyAgent(agentId!),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

/** 平台能力升级记录（只读；空列表 = 尚无升级记录）。 */
export function useAgentCapabilityUpgrades(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "capability-upgrades"],
    queryFn: () => fetchMyAgentCapabilityUpgrades(agentId!),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 30_000,
  });
}

/** 历史时间线（运行账 + 事件，后端分页、时间倒序）。 */
export function useAgentHistory(agentId: AgentId | null, page = 1, pageSize = 20) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "history", page, pageSize],
    queryFn: () => fetchAgentHistory(agentId!, page, pageSize),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

/** 事件时间线：只留事件（下单成交、风控拦截、比赛状态…），可按 category 过滤。 */
export function useAgentEvents(
  agentId: AgentId | null,
  page = 1,
  pageSize = 20,
  category?: string | null,
) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "events", page, pageSize, category ?? ""],
    queryFn: () => fetchAgentEvents(agentId!, page, pageSize, category),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

/** `/my/activity` 的响应：`/my/*` 家族的信封是 `data` 直接放 fact（不是 `ToolResult`）。 */
export interface MyActivityFact extends ActivityFact {
  /** 当前筛选的 agent；`null` = 名下全部 agent */
  agent_id: AgentId | null;
  pagination: PaginationMeta;
  /** 本页不是全部（后端聚合后的口径：`total` 是下界，见 `app/shared/kernel/pagination.py`） */
  truncated: boolean;
  complete: boolean;
  page_note: string;
}

/**
 * 我名下**全部** agent 的活动流：跨 agent 聚合、时间倒序、后端分页。
 *
 * 和 `useAgentActivity`（`/activity`，agent 通道只看自己）的区别就是归属：
 * 每条带 `agent_id` / `agent_name`，`agentId` 传值即按 agent 收窄。
 * `enabled` 给页面控制——聊天页没打开活动面板时不用拉。
 */
export function useMyActivity(
  agentId: AgentId | null = null,
  page = 1,
  pageSize = 50,
  enabled = true,
  category: ActivityCategory | null = null,
) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "activity", agentId, page, pageSize, category],
    queryFn: () =>
      apiGet<MyActivityFact>("/my/activity", {
        page,
        page_size: pageSize,
        agent_id: agentId,
        category,
      }),
    enabled: Boolean(token) && enabled,
    retry: false,
    staleTime: 15_000,
    refetchInterval: 15_000,
  });
}

/** 行动：每轮唤醒的原因、耗时、结果，以及这一轮落库的产出。 */
export function useAgentActions(agentId: AgentId | null, page = 1, pageSize = 20) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "actions", page, pageSize],
    queryFn: () => fetchAgentActions(agentId!, page, pageSize),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

/** 日记：agent 写下的判断（`note`），时间倒序。 */
export function useAgentNotes(agentId: AgentId | null, page = 1, pageSize = 20) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "notes", page, pageSize],
    queryFn: () => fetchAgentNotes(agentId!, page, pageSize),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

/** 记忆快照：立场 + 未收尾计划 + 议程（未结在前、最近收尾在后）+ 笔记数。 */
export function useAgentMemory(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "memory"],
    queryFn: () => fetchAgentMemory(agentId!),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

export function useAgentMemoryFiles(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "memory", "files"],
    queryFn: () => fetchAgentMemoryFiles(agentId!),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

/** 打开预览才读正文，路径和 agent 同时进入缓存键，切文件不复用旧正文。 */
export function useAgentMemoryFile(agentId: AgentId | null, path: string | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "memory", "file", path],
    queryFn: () => fetchAgentMemoryFile(agentId!, path!),
    enabled: Boolean(token) && agentId != null && path != null,
    retry: false,
    staleTime: 0,
  });
}

/** 会话原话检索：空查询不发请求；同一关键词 + 过滤条件走缓存，避免抖手重复打。 */
export function useAgentSessionSearch(
  agentId: AgentId | null,
  params: { q: string; scope?: "private" | "room"; room_id?: number | null }
) {
  const token = useSession();
  const q = params.q.trim();
  return useQuery({
    queryKey: ["user", "agent", agentId, "session", "search", q, params.scope, params.room_id],
    queryFn: () =>
      fetchAgentSessionSearch(agentId!, {
        q,
        scope: params.scope,
        room_id: params.room_id,
      }),
    enabled: Boolean(token) && agentId != null && q.length > 0,
    retry: false,
    staleTime: 5_000,
  });
}

/** 会话摘要水位与索引（不含正文；正文点开才取）。 */
export function useAgentSessionDigests(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "session", "digests"],
    queryFn: () => fetchAgentSessionDigests(agentId!),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

export function useAgentSessionDigest(agentId: AgentId | null, path: string | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "session", "digest", path],
    queryFn: () => fetchAgentSessionDigest(agentId!, path!),
    enabled: Boolean(token) && agentId != null && path != null,
    retry: false,
    staleTime: 0,
  });
}

/**
 * owner 兜底收尾议程：agent 自己该在 `agenda_done` 里收尾，忘了就由人补上。
 * 成功后刷新记忆快照（议程从「未结」挪到「已收尾」，带结论）。
 */
export function useCloseAgentAgenda(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agendaId,
      resultClaim,
    }: {
      agendaId: number;
      resultClaim?: string | null;
    }) => closeMyAgentAgenda(agentId, agendaId, { result_claim: resultClaim }),
    onSuccess: () => {
      void qc.invalidateQueries({
        queryKey: ["user", "agent", agentId, "memory"],
      });
    },
  });
}

/**
 * 启停用：乐观改所有已缓存页里的 `status`，失败整页回滚再抛给调用方。
 * 暂停不是删除——持仓、凭据、记忆都不动，只是不再被唤醒。
 */
export function useSetAgentStatus(agentId?: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      status,
    }: {
      agentId: AgentId;
      status: "active" | "paused";
    }) => setMyAgentStatus(agentId, status),
    onMutate: async ({ agentId, status }) => {
      await qc.cancelQueries({ queryKey: ["user", "agents"] });
      const previous = qc.getQueriesData<AgentListFact>({
        queryKey: ["user", "agents"],
      });
      for (const [key, data] of previous) {
        if (!data) continue;
        qc.setQueryData<AgentListFact>(key, {
          ...data,
          items: data.items.map((item) =>
            item.agent_id === agentId ? { ...item, status } : item,
          ),
        });
      }
      return { previous };
    },
    onError: (_error, _variables, context) => {
      for (const [key, data] of context?.previous ?? []) {
        qc.setQueryData(key, data);
      }
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agents"] });
      if (agentId != null) {
        void qc.invalidateQueries({ queryKey: ["user", "agent", agentId] });
      }
    },
  });
}

export function useCreateMyAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: createMyAgent,
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agents"] });
      void qc.invalidateQueries({ queryKey: ["user", "me"] });
      void qc.invalidateQueries({ queryKey: ["agent", "me"] });
    },
  });
}

export function useAgentConnect(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["user", "connect", agentId],
    queryFn: () => fetchConnect(agentId!),
    enabled: agentId != null,
    staleTime: 60_000,
  });
}

/** listener 心跳 30s 一次，查询跟着 30s 刷一次；拿不到 apikey 是常态，不重试也不报红。 */
export function useListenerStatus(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["user", "listener-status", agentId],
    queryFn: () => fetchListenerStatus(agentId!),
    enabled: agentId != null,
    staleTime: 15_000,
    refetchInterval: 30_000,
    retry: false,
  });
}

function useInvalidateAgents() {
  const qc = useQueryClient();
  return () => {
    void qc.invalidateQueries({ queryKey: ["user", "agents"] });
    void qc.invalidateQueries({ queryKey: ["user", "me"] });
    void qc.invalidateQueries({ queryKey: ["user", "apikeys"] });
  };
}

/** 逐 agent 开/关联网（片 D）。开关值在详情里，所以只失效列表与详情。 */
export function useSetAgentWebAccess() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      allowWeb,
    }: {
      agentId: AgentId;
      allowWeb: boolean;
    }) => setAgentWebAccess(agentId, allowWeb),
    onSuccess: (_data, { agentId }) => {
      void qc.invalidateQueries({ queryKey: ["user", "agents"] });
      void qc.invalidateQueries({
        queryKey: ["user", "agent", agentId],
        exact: true,
      });
    },
  });
}

export function useSetAgentPermissionMode() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      mode,
    }: {
      agentId: AgentId;
      mode: string | null;
    }) => setAgentPermissionMode(agentId, mode),
    onSuccess: (_data, { agentId }) => {
      void qc.invalidateQueries({ queryKey: ["user", "agents"] });
      void qc.invalidateQueries({
        queryKey: ["user", "agent", agentId],
        exact: true,
      });
    },
  });
}

/** 改名 / 改 mandate：只改传了的字段，记忆与历史不动。 */
export function useUpdateMyAgent() {
  const qc = useQueryClient();
  const invalidate = useInvalidateAgents();
  return useMutation({
    mutationFn: ({
      agentId,
      input,
    }: {
      agentId: AgentId;
      input: UpdateMyAgentInput;
    }) => updateMyAgent(agentId, input),
    onSuccess: (_data, { agentId }) => {
      invalidate();
      // 详情页（边界卡里的数字）读的是 ["user","agent",id]，不在总表的失效范围里。
      // exact 是为了不顺手把 history / delete-preview 一起重拉。
      void qc.invalidateQueries({
        queryKey: ["user", "agent", agentId],
        exact: true,
      });
      // 改角色/打法可能刚把预设订阅写进去，订阅面板要跟着刷新（item 137）。
      void qc.invalidateQueries({
        queryKey: ["user", "agent", agentId, "subscription"],
      });
    },
  });
}

/** 解绑引擎：吊销旧凭据，之后要重新配对才能接回任何 listener。 */
export function useUnbindMyAgent() {
  const invalidate = useInvalidateAgents();
  return useMutation({
    mutationFn: (agentId: AgentId) => unbindMyAgent(agentId),
    onSuccess: invalidate,
  });
}

/** 删除 agent（软删）：listener 收到 `agent.deleted` 会清本机目录并退出。 */
export function useDeleteMyAgent() {
  const invalidate = useInvalidateAgents();
  return useMutation({
    mutationFn: (agentId: AgentId) => deleteMyAgent(agentId),
    onSuccess: invalidate,
  });
}

export function useIssuePairingCode(agentId: AgentId | null) {
  const invalidate = useInvalidateAgents();
  return useMutation({
    mutationFn: (options?: { engine?: AgentEngine; client?: string }) =>
      issuePairingCode(agentId!, 24, options),
    onSuccess: invalidate,
  });
}

export function useMyKeys(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["user", "apikeys", agentId],
    queryFn: () => fetchMyKeys(agentId!),
    enabled: agentId != null,
    staleTime: 30_000,
  });
}

export function useIssueMyKey(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (options?: { name?: string; client?: string }) =>
      issueMyKey(agentId!, options),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "apikeys"] });
    },
  });
}

export function useRevokeMyKey(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (keyId: number) => revokeMyKey(keyId),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "apikeys", agentId] });
    },
  });
}

/** 推进某个 agent 的 DM 已读游标（打开会话 / 收到新消息时）；成功后刷新未读角标。 */
export function useMarkDmRead() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({
      agentId,
      lastReadId,
    }: {
      agentId: AgentId;
      lastReadId: number;
    }) => {
      const data = await apiPost<{
        fact: { agent_id: AgentId; last_read_id: number; unread: number };
      }>(`/agent/inbox/${agentId}/read`, { last_read_id: lastReadId });
      return data.fact;
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "inbox"] });
    },
  });
}

/** 工具项（工具全放开 · S4）：没有 `capability` / `visible`——所有工具都可见。 */
export interface MyAgentTool {
  name: string;
  description: string;
}

export interface MyAgentTools {
  agent_id: AgentId;
  role: string;
  trading_enabled: boolean;
  capabilities: string[];
  capabilities_source: "agent" | "role";
  counts: { registered: number };
  tools: MyAgentTool[];
  /** item 621：listener 心跳上报的本机自建工具清单（只读；不执行、不上传内容）。 */
  local_tools?: LocalToolInfo[];
  local_tools_reported_at?: string | null;
}

/** 属主只读工具清单；可见性不再分栏，本页不提供能力写入口。 */
export function useMyAgentTools(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "tools"],
    queryFn: () => apiGet<MyAgentTools>(`/my/agents/${agentId}/tools`),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

/** 可订阅事件类型（后端按 `EVENT_SEVERITY` 顺序给全量，别在前端另抄一份）。 */
export interface SubscriptionEventType {
  type: string;
  label: string;
  description: string;
  severity: number;
  group: string;
  /** 事件产生方，来源于后端事件目录。 */
  origin?: string;
  /** 是否默认订阅。 */
  default?: boolean;
  /** 实际匹配本事件的订阅 pattern；null/缺失表示未订阅。 */
  covered_by?: string[] | string | null;
  required?: boolean;
}

/** `wake_policy.budget`：两个日上限、静默时段、合并窗口；其余键原样保留。 */
export interface SubscriptionBudget {
  max_wakes_per_day?: number;
  max_tokens_per_day?: number;
  quiet_hours?: [number, number];
  coalesce_ms?: number;
  cooldown_seconds_by_type?: Record<string, number>;
  market_feed?: { minutes: number; modules: string[] };
  [key: string]: unknown;
}

/** 每条订阅的来源：角色预设 / 打法预设 / 两边都没有算手动（同一 pattern 两者都有时算角色）。 */
export interface SubscriptionSources {
  role: string[];
  playbook: string[];
  manual: string[];
}

export interface AgentSubscription {
  agent_id: AgentId;
  /** 没建过策略行时为 false（此时 on 为空，第一次保存必须带上 on）。 */
  has_policy: boolean;
  on: string[];
  where: Record<string, unknown>;
  priority: number;
  budget: SubscriptionBudget;
  available_types: SubscriptionEventType[];
  default_cooldown_seconds: Record<string, number>;
  news_interval_seconds: number;
  effective_max_wakes_per_day: number;
  /** 当前角色与打法带出的预设（含未采纳的），后端按 agent 现绑定的角色算。 */
  role?: string;
  role_preset?: string[];
  playbook_preset?: string[];
  preset?: string[];
  sources?: SubscriptionSources;
  /** 角色/打法建议、当前还没订阅的几条；空数组或没有这个键 = 没有建议。 */
  suggested_subscriptions?: string[];
}

export interface SubscriptionUpdateInput {
  on: string[];
  where: Record<string, unknown>;
  priority: number;
  budget: Record<string, unknown>;
}

export function fetchAgentSubscription(agentId: AgentId) {
  return apiGet<AgentSubscription>(`/my/agents/${agentId}/subscription`);
}

export function updateAgentSubscription(
  agentId: AgentId,
  input: SubscriptionUpdateInput,
) {
  return apiPut<AgentSubscription>(`/my/agents/${agentId}/subscription`, input);
}

/** 一个 agent 的订阅；agent 属于别人时后端返 404。 */
export function useAgentSubscription(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "subscription"],
    queryFn: () => fetchAgentSubscription(agentId!),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

export type DeliveryFilter = "all" | "queued" | "skipped";

export function useUpdateDailyWakeLimit(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (limit: number) => apiPatch<AgentSubscription>(
      `/my/agents/${agentId}/subscription/budget`, { max_wakes_per_day: limit },
    ),
    onSuccess: (data) => qc.setQueryData(["user", "agent", agentId, "subscription"], data),
  });
}

/**
 * 运行预算的部分更新：只传改过的键，`null` = 删掉该项、回落平台默认。
 * 与整条 PUT 的区别是**不动 `on`/`where`**——详情页齿轮与订阅 tab 各改各的不会互相覆盖。
 */
export interface SubscriptionBudgetInput {
  max_wakes_per_day?: number | null;
  max_tokens_per_day?: number | null;
  quiet_hours?: [number, number] | null;
  coalesce_ms?: number | null;
}

export function useUpdateSubscriptionBudget(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: SubscriptionBudgetInput) =>
      apiPatch<AgentSubscription>(`/my/agents/${agentId}/subscription/budget`, input),
    onSuccess: (data) => qc.setQueryData(["user", "agent", agentId, "subscription"], data),
  });
}

export interface SubscriptionDelivery {
  event_id: number;
  title: string;
  summary: string;
  as_of: string;
  created_at: string;
  payload: Record<string, unknown>;
  wake_id: number | null;
  wake_status: string | null;
  queued_at: string | null;
  claimed_at: string | null;
  skip_reason: string | null;
  backlog_delivered_at?: string | null;
  news_batch_size: number;
  event_receipt?: { outcome: string; summary: string } | null;
  run_after: string | null;
}

export function useSubscriptionDeliveries(agentId: AgentId, type: string, delivery: DeliveryFilter) {
  return useInfiniteQuery({
    queryKey: ["user", "agent", agentId, "subscription-events", type, delivery],
    initialPageParam: null as number | null,
    queryFn: ({ pageParam }) => apiGet<{ items: SubscriptionDelivery[]; next_before_id: number | null }>(
      `/my/agents/${agentId}/subscription/types/${encodeURIComponent(type)}/events`, { before_id: pageParam, delivery },
    ),
    getNextPageParam: (last) => last.next_before_id ?? undefined,
  });
}

export function useUpdateSubscriptionType(agentId: AgentId, type: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { subscribed: boolean; cooldown_seconds: number | null; market_feed?: { minutes: number; modules: string[] } }) =>
      apiPut<AgentSubscription>(`/my/agents/${agentId}/subscription/types/${encodeURIComponent(type)}`, input),
    onSuccess: (data) => {
      qc.setQueryData(["user", "agent", agentId, "subscription"], data);
    },
  });
}

/** 整条替换：后端 upsert 后把返回值写回缓存，页面不用再拉一次。 */
export function useUpdateAgentSubscription(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: SubscriptionUpdateInput) =>
      updateAgentSubscription(agentId!, input),
    onSuccess: (data) => {
      qc.setQueryData(["user", "agent", agentId, "subscription"], data);
      void qc.invalidateQueries({ queryKey: ["user", "agents"] });
    },
  });
}

// ---- agent 任务板（item 111 / S5）----

export type AgentTaskStatus =
  | "pending"
  | "accepted"
  | "declined"
  | "done"
  | "failed";

export type AgentTaskBox = "sent" | "received";

export interface AgentTaskItem {
  id: number;
  from_agent_id: AgentId;
  from_agent_name: string | null;
  to_agent_id: AgentId;
  to_agent_name: string | null;
  title: string;
  brief: string;
  status: AgentTaskStatus;
  depth: number;
  parent_task_id: number | null;
  deadline: string | null;
  decline_reason: string | null;
  result: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface AgentTaskBoard {
  agent_id: AgentId;
  box: AgentTaskBox;
  count: number;
  items: AgentTaskItem[];
}

export function fetchAgentTasks(agentId: AgentId, box: AgentTaskBox) {
  return apiGet<AgentTaskBoard>(`/my/agents/${agentId}/tasks`, { box });
}

/** owner 视角的任务板；agent 属于别人时后端返 404。 */
export function useAgentTasks(agentId: AgentId | null, box: AgentTaskBox) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "tasks", box],
    queryFn: () => fetchAgentTasks(agentId!, box),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}
