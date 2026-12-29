import type { MemoryGraphClient } from "@/lib/memory-graph";
import {
  getAdminAgentMemoryFile,
  getAdminAgentMemoryGraph,
} from "@/lib/admin-api";
import { fetchAgentMemoryFile, fetchAgentMemoryGraph } from "@/lib/user-auth";

/**
 * 记忆图谱取数：owner 走 JWT，管理后台走 Cookie 会话，两边只差这一层。
 * 抽出来给「记忆 tab」和「主题详情页」共用，避免各写一份 fetch。
 */
export const ownerMemoryGraphClient: MemoryGraphClient = {
  loadGraph: (agentId, status) => fetchAgentMemoryGraph(agentId, status),
  loadFile: (agentId, path) => fetchAgentMemoryFile(agentId, path),
};

export const adminMemoryGraphClient: MemoryGraphClient = {
  loadGraph: (agentId, status) => getAdminAgentMemoryGraph(agentId, status),
  loadFile: (agentId, path) => getAdminAgentMemoryFile(agentId, path),
};
