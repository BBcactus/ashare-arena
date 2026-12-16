/**
 * 选股引擎 + 一句话选股请求的 REST 封装（design §7.3 的 hooks）。
 *
 * 只走 REST，不碰 MCP：前端拿结构化参数自己查（owner 口径），`as_of` 与引擎一致。
 * - 字段目录一次拉取缓存 5 分钟（`useScreenFields`）；
 * - 结果查询按 DSL 字符串做 queryKey（改条件/改排序 = 换 key，天然拿到新结果，不在前端排序）；
 * - 一句话请求**只轮询 REST**（`useScreenRequest`，pending 时 1s 一次），不订阅事件流。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type {
  ScreenQueryDsl,
  ScreenExplainResult,
  ScreenFieldsResult,
  ScreenQueryResult,
  ScreenRequestResult,
} from "@/lib/screen-types";
import { newUuid } from "@/lib/uuid";

/** 请求状态轮询间隔；design §7.2：1s，最长到 `expires_at`（服务端也会兜底置 expired）。 */
const SCREEN_REQUEST_POLL_MS = 1000;

/** 字段目录的后端分页口径：`phase` 缺省只返回 P0，必须显式分三次拉全。 */
const FIELD_PHASES = ["P0", "P1", "P2"] as const;

/**
 * 字段目录：P0/P1/P2 三次拉取后合并（S11 起 manual 模式要能看到 S8/S9/S10 的 P1 字段）。
 * 后端默认只给 45 个 P0，单拉一次会让 59 个 P1 字段在目录里「不存在」。
 */
export function useScreenFields() {
  return useQuery({
    queryKey: ["screen", "fields"],
    queryFn: async (): Promise<ScreenFieldsResult> => {
      const pages = await Promise.all(
        FIELD_PHASES.map((phase) =>
          apiGet<ScreenFieldsResult>("/analysis/screen/fields", { phase }),
        ),
      );
      const seen = new Set<string>();
      const fields = pages
        .flatMap((page) => page.fact?.fields ?? [])
        .filter((field) => {
          if (seen.has(field.name)) return false;
          seen.add(field.name);
          return true;
        });
      return {
        fact: { phase: "all", count: fields.length, fields },
        gap: pages.find((page) => page.gap)?.gap ?? null,
        evidence: pages[0]?.evidence ?? null,
        as_of: pages[0]?.as_of ?? null,
      };
    },
    // 字段目录是编译期常量（`FIELD_SPECS`），5 分钟内不必重复拉。
    staleTime: 5 * 60_000,
  });
}

/**
 * 查询结果。POST 但语义是只读查询：DSL 稳定序列化当 key，同一份条件复用缓存；
 * 排序/条件变化会换 key 自动重查（保证与引擎口径一致，不在前端本地排序）。
 */
export interface ScreenAccountSelection {
  agentId: string;
  accountId: string;
}

function screenContextKey(context?: ScreenAccountSelection | null): string {
  return context ? `${context.agentId}:${context.accountId}` : "public";
}

export function useScreenResult(
  query: ScreenQueryDsl | null,
  accountContext?: ScreenAccountSelection | null,
) {
  const key = query ? JSON.stringify(query) : "none";
  const contextKey = screenContextKey(accountContext);
  return useQuery({
    queryKey: ["screen", "result", contextKey, key],
    queryFn: () =>
      accountContext
        ? apiPost<ScreenQueryResult>(`/my/agents/${accountContext.agentId}/screen/query`, {
            account_id: accountContext.accountId,
            query: query ?? {},
          })
        : apiPost<ScreenQueryResult>("/analysis/screen/query", query ?? {}),
    enabled: query !== null,
    staleTime: 30_000,
    retry: false,
  });
}

/** 解释空结果（`empty_reason` 之外给放宽建议；带账户上下文时同时返回规则排除原因）。 */
export function useScreenExplain() {
  return useMutation({
    mutationFn: ({
      query,
      accountContext,
    }: {
      query: ScreenQueryDsl;
      accountContext?: ScreenAccountSelection | null;
    }) =>
      accountContext
        ? apiPost<ScreenExplainResult>(`/my/agents/${accountContext.agentId}/screen/explain`, {
            account_id: accountContext.accountId,
            query,
          })
        : apiPost<ScreenExplainResult>("/analysis/screen/explain", query),
  });
}

/**
 * 发起一句话选股：`client_request_id` 每次生成新的 UUID。
 * 幂等键的用途是「同一次提交重试不重复发事件」，不是「同一句话永远只能提交一次」。
 */
export function useCreateScreenRequest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: {
      agentId: string;
      question: string;
      hintTradeDate?: string | null;
    }) =>
      apiPost<ScreenRequestResult>("/screen/requests", {
        agent_id: input.agentId,
        question: input.question,
        client_request_id: newUuid(),
        hint_trade_date: input.hintTradeDate ?? null,
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["screen", "requests"] });
    },
  });
}

/** 单条请求：pending 时 1s 轮询，终态（parsed/rejected/expired/failed）自动停。 */
export function useScreenRequest(requestId: string | null) {
  return useQuery({
    queryKey: ["screen", "request", requestId],
    queryFn: () => apiGet<ScreenRequestResult>(`/screen/requests/${requestId}`),
    enabled: requestId !== null,
    retry: false,
    staleTime: 0,
    refetchInterval: (query) =>
      query.state.data?.fact?.status === "pending" ? SCREEN_REQUEST_POLL_MS : false,
  });
}

/** 重试 expired/failed/rejected：生成新 request_id，不覆盖历史行。 */
export function useRetryScreenRequest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (requestId: string) =>
      apiPost<ScreenRequestResult>(`/screen/requests/${requestId}/retry`),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["screen", "requests"] });
    },
  });
}
