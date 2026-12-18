/**
 * 对话正文长度与发送错误（纯函数）。
 *
 * 服务端上限是硬约束（`backend/app/agent/domain/models.py`）：
 * - 单聊 `MAX_CHAT_CHARS = 4000`（Pydantic `ChatBody.content` 同步 `max_length=4000`）
 * - 群聊 `MAX_ROOM_CHARS = 2000`（`RoomMessageBody.content` 同步 `max_length=2000`）
 *
 * Python `len()` 数的是 Unicode code point，JS `.length` 数是 UTF-16 code unit：
 * emoji / 扩展汉字在 JS 里算 2、在服务端算 1。前端计数与提交校验统一按 code point，
 * 否则会出现「前端显示 4001 拦住、服务端其实收 3900」或反过来的错位。
 */
import { ApiError } from "./api-error.ts";

export const MAX_CHAT_CHARS = 4000;
export const MAX_ROOM_CHARS = 2000;

/** 与 Python `len(str)` 对齐的字符数（Unicode code point）。 */
export function countChars(value: string): number {
  return Array.from(value).length;
}

/** UTF-8 字节数（只用于展示，不是服务端上限）。 */
export function utf8Bytes(value: string): number {
  return new TextEncoder().encode(value).length;
}

export interface ChatLengthInfo {
  chars: number;
  bytes: number;
  maxChars: number;
  over: number;
}

export function chatLengthInfo(text: string, maxChars: number): ChatLengthInfo {
  const chars = countChars(text);
  return {
    chars,
    bytes: utf8Bytes(text),
    maxChars,
    over: Math.max(0, chars - maxChars),
  };
}

export function chatLengthError(over: number, maxChars: number): string {
  return `已超出 ${over} 字（上限 ${maxChars} 字）`;
}

/** 提交前校验：空返回 null，超限返回可展示的错误文案。 */
export function validateChatText(
  text: string,
  maxChars: number
): string | null {
  const { over } = chatLengthInfo(text, maxChars);
  return over > 0 ? chatLengthError(over, maxChars) : null;
}

export interface ChatSendError {
  message: string;
  status: number | null;
  retryable: boolean;
}

/**
 * 服务端发送失败 → 用户可理解的错误。
 * 412（前置条件/会话变化）、413（正文过大）、422（校验失败）给明确原因且保留重试入口。
 */
export function describeChatSendError(error: unknown): ChatSendError {
  if (error instanceof ApiError) {
    if (error.status === 412) {
      return {
        message: error.message || "对话状态已变化，请重试发送",
        status: 412,
        retryable: true,
      };
    }
    if (error.status === 413) {
      return {
        message: error.message || "消息过大，服务端拒收（HTTP 413）",
        status: 413,
        retryable: false,
      };
    }
    if (error.status === 422) {
      return {
        message: error.message || "消息未通过服务端校验（HTTP 422）",
        status: 422,
        retryable: true,
      };
    }
    return {
      message: error.message || `发送失败（HTTP ${error.status}）`,
      status: error.status,
      retryable: error.status >= 500 || error.status === 429,
    };
  }
  if (error instanceof Error) {
    return { message: error.message || "网络异常，发送失败", status: null, retryable: true };
  }
  return { message: "网络异常，发送失败", status: null, retryable: true };
}
