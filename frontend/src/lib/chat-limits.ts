/**
 * 对话正文长度与发送错误（纯函数）。
 *
 * 聊天正文不设字符硬上限（it #545 解除旧单聊 4000 / 群聊 2000 硬限制）：
 * 计数只用于展示，不拦截提交；请求体过大由服务端 HTTP 层兜底（413 走下方错误映射）。
 *
 * Python `len()` 数的是 Unicode code point，JS `.length` 数是 UTF-16 code unit：
 * emoji / 扩展汉字在 JS 里算 2、在服务端算 1。前端计数统一按 code point，避免显示错位。
 */
import { ApiError } from "./api-error.ts";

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
}

export function chatLengthInfo(text: string): ChatLengthInfo {
  return {
    chars: countChars(text),
    bytes: utf8Bytes(text),
  };
}

export interface ChatSendError {
  message: string;
  status: number | null;
  retryable: boolean;
}

/**
 * 服务端发送失败 → 用户可理解的错误。
 * 412（前置条件/会话变化）、413（请求体过大）、422（校验失败）给明确原因且保留重试入口。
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
