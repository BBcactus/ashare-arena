import type { AgentId } from "@/lib/identity-ids";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiDelete, apiGet, apiPost } from "@/lib/api";
import { ApiError } from "@/lib/api-error";
import { outputVisibilityBody } from "@/lib/agent-output-utils";
import type { AgentOutputDetail, AgentOutputsFact, OutputKind, OutputVisibility, OutputWriteBody, OutputWriteFact } from "@/lib/agent-types";
import type { ToolResult } from "@/lib/types";

const outputKeys = (agentId: AgentId) => ["agent-outputs", agentId] as const;
const outputPath = (agentId: AgentId) => `/agents/${agentId}/outputs`;

function requireFact<T>(result: ToolResult<T>): ToolResult<T> & { fact: T } {
  if (result.fact == null) throw new Error(result.gap || "产出响应缺少数据");
  return { ...result, fact: result.fact };
}

// Owner page: send JWT without an extra agent-channel header.
export function useAgentOutputs(agentId: AgentId, kind?: OutputKind, q?: string) {
  return useQuery({
    queryKey: [...outputKeys(agentId), "list", kind ?? "all", q ?? ""],
    queryFn: async () => requireFact(await apiGet<ToolResult<AgentOutputsFact>>(outputPath(agentId), { kind, q: q || undefined })),
  });
}

async function readOutput(agentId: AgentId, slug: string) {
  return requireFact(await apiGet<ToolResult<AgentOutputDetail>>(`${outputPath(agentId)}/${encodeURIComponent(slug)}`));
}

export function useAgentOutput(agentId: AgentId, slug: string | null) {
  return useQuery({
    queryKey: [...outputKeys(agentId), "detail", slug],
    queryFn: () => readOutput(agentId, slug!),
    enabled: slug !== null,
  });
}

export function useCreateAgentOutput(agentId: AgentId) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (body: OutputWriteBody) => {
      // POST is upsert: guard against accidentally replacing an existing output.
      try {
        await readOutput(agentId, body.slug);
      } catch (error) {
        if (error instanceof ApiError && error.status === 404 && error.code === "output.not_found") {
          return requireFact(await apiPost<ToolResult<OutputWriteFact>>(outputPath(agentId), body));
        }
        throw error;
      }
      throw new Error("slug 已存在，请换一个名称，避免覆盖已有产出");
    },
    onSuccess: () => client.invalidateQueries({ queryKey: outputKeys(agentId) }),
  });
}

export function useSetAgentOutputVisibility(agentId: AgentId) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async ({ slug, visibility, roomId, confirmed }: { slug: string; visibility: OutputVisibility; roomId: string; confirmed: boolean }) => {
      const latest = await readOutput(agentId, slug);
      return apiPost<ToolResult<OutputWriteFact>>(outputPath(agentId), outputVisibilityBody(latest.fact, visibility, roomId, confirmed));
    },
    onSuccess: () => client.invalidateQueries({ queryKey: outputKeys(agentId) }),
  });
}

export function useDeleteAgentOutput(agentId: AgentId) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (slug: string) => apiDelete<ToolResult<{ deleted: boolean }>>(`${outputPath(agentId)}/${encodeURIComponent(slug)}`),
    onSuccess: (_data, slug) => {
      client.removeQueries({ queryKey: [...outputKeys(agentId), "detail", slug] });
      return client.invalidateQueries({ queryKey: outputKeys(agentId) });
    },
  });
}
