import type { AgentId } from "@/lib/identity-ids";
/**
 * 「动态」与概览「最近发生」共用同一条流水。
 *
 * actions / notes 是两个分页接口。这里各取一页（后端上限 200）在内存里合流，
 * 而不是各自翻页拼——同一段时间里 run 和 note 分属两个游标，拼起来会让一条
 * 日记随着翻页反复出现/消失。详情页只看最近一段，更早的走月历或对应流水页。
 */
import { useMemo } from "react";

import { mergeDynamicRows } from "@/lib/agent-dynamic";
import { useAgentActions, useAgentNotes } from "@/lib/user-queries";
import type { AgentNoteItem } from "@/lib/user-auth";

/** 后端 `page_size` 收敛到 1..200，动态页取到上限即可。 */
const STREAM_PAGE_SIZE = 200;

/**
 * @param pageSize 概览「最近发生」只取 20 条够看，别把 200 轮的 payload 拉回来。
 */
export function useAgentDynamicStream(
  agentId: AgentId | null,
  pageSize = STREAM_PAGE_SIZE
) {
  const actions = useAgentActions(agentId, 1, pageSize);
  const notes = useAgentNotes(agentId, 1, pageSize);

  const rows = useMemo(
    () =>
      mergeDynamicRows(
        actions.data?.items ?? [],
        notes.data?.items ?? [],
        actions.data?.skips ?? []
      ),
    [actions.data, notes.data]
  );

  const notesById = useMemo(() => {
    const map = new Map<number, AgentNoteItem>();
    for (const note of notes.data?.items ?? []) map.set(note.note_id, note);
    return map;
  }, [notes.data]);

  return {
    rows,
    notesById,
    isLoading: actions.isLoading || notes.isLoading,
    actionsError: actions.error,
    notesError: notes.error,
    truncated:
      (actions.data?.pagination.total ?? 0) > pageSize ||
      (notes.data?.pagination.total ?? 0) > pageSize,
  };
}
