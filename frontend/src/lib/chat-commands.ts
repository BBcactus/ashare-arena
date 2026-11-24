/**
 * chat 原生指令的解析与提示（纯函数，输入栏、菜单与测试共用）。
 *
 * 指令由服务端 `POST /chat/commands` 解析成会话操作，**不透传给 CLI**：claude 与
 * codex 的斜杠命令集不同，同一个入口交给 CLI 自己解释，两个执行端行为就不一致了。
 * 这里只做两件事——打 `/` 时给提示、发送前把明显不支持的挡在本地（服务端仍会
 * 再校验一次，本地这层只是为了不让用户白等一轮）。
 */

export interface ChatCommandSpec {
  /** 与服务端 `ChatCommand.name` 对齐 */
  name: "new" | "resume";
  /** 输入框里的写法 */
  usage: string;
  /** 菜单里的一行说明：说结果，不说怎么点 */
  description: string;
}

export const CHAT_COMMANDS: readonly ChatCommandSpec[] = [
  { name: "new", usage: "/new", description: "开新会话，上下文从空白开始" },
  { name: "resume", usage: "/resume", description: "列历史会话并切回其中一段" },
];

export type ParsedChatInput =
  | { kind: "message"; text: string }
  | { kind: "command"; name: "new" | "resume"; arg: string; text: string }
  | { kind: "unknown"; name: string; reason: string }
  /** 只打了 `/` 或还没打完：菜单继续开着，不发送 */
  | { kind: "partial" };

/** 打 `/` 后要提示哪几条：按已输入的前缀匹配，`/` 本身列全部。 */
export function matchChatCommands(draft: string): ChatCommandSpec[] {
  const head = draft.trimStart().split(/\s+/, 1)[0].toLowerCase();
  if (!head.startsWith("/")) return [];
  return CHAT_COMMANDS.filter((command) => command.usage.startsWith(head));
}

/**
 * 发送前判一次：普通文本原样发；指令交给服务端；不支持的本地拦住并说明原因。
 *
 * 参数口径与服务端 `parse_chat_command` 保持一致，免得同一句话在两边结论不同。
 */
export function parseChatInput(raw: string): ParsedChatInput {
  const text = raw.trim();
  if (!text.startsWith("/")) return { kind: "message", text };
  const [head, ...rest] = text.split(/\s+/);
  const name = head.toLowerCase();
  if (name === "/") return { kind: "partial" };
  const args = rest.filter(Boolean);
  if (name === "/new") {
    if (args.length > 0) {
      return { kind: "unknown", name, reason: "/new 不接受参数" };
    }
    return { kind: "command", name: "new", arg: "", text };
  }
  if (name === "/resume") {
    if (args.length > 1) {
      return {
        kind: "unknown",
        name,
        reason: "/resume 一次只接一个序号或会话 id",
      };
    }
    return { kind: "command", name: "resume", arg: args[0] ?? "", text };
  }
  return { kind: "unknown", name, reason: `不支持 ${head}，可用 /new、/resume` };
}

/** 会话吞吐显示：上千折成 k，零/脏值给占位，列表里不出现 `0.0k`。 */
export function formatSessionTokens(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return "—";
  if (tokens < 1000) return String(Math.round(tokens));
  return `${(tokens / 1000).toFixed(1)}k`;
}
