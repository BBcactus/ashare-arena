/**
 * 会话召回/摘要的用户侧文案（`docs/design/agent-proactive-memory.md` §11）。
 *
 * 服务端的 `line`/`seq`/`room:42` 是定位用的内部标识，用户界面只显示「私聊 / 群聊（房间 #42）」
 * 与「消息 #123」这类可追溯但不要求用户懂内部模型的标签；撤回消息永远只给占位，不给正文。
 */

export const RECALL_ROLE_LABEL = {
  user: "用户",
  agent: "它",
} as const;

export const RECALL_REDACTED_TEXT = "已撤回（正文不展示）";

export function recallLineLabel(line: string): string {
  if (!line) return "私聊";
  const room = /^room:(\d+)$/.exec(line);
  return room ? `群聊（房间 #${room[1]}）` : "会话";
}

export function recallBody(
  content: string | null | undefined,
  recalled: boolean,
): string {
  return recalled ? RECALL_REDACTED_TEXT : (content ?? "");
}

export function recallMessageRef(messageId: number): string {
  return `消息 #${messageId}`;
}

export const DIGEST_STATUS_LABEL = {
  active: "现行",
  superseded: "已被替代",
  outdated: "迟到（只作历史证据）",
} as const;
