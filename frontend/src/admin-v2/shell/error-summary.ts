/**
 * RouteErrorPage 的错误摘要清洗（T0.2）。
 *
 * 只展示首行、去掉堆栈帧 / 绝对路径 / 项目内相对路径 / 行列号，避免把内部路径带到界面上。
 * 清洗后为空或只剩标点则回退到通用摘要。
 */

export const DEFAULT_ERROR_SUMMARY = "页面渲染时发生异常，请重试。";

const MAX_SUMMARY_LENGTH = 160;

export function sanitizeErrorSummary(error: unknown): string {
  const raw =
    error instanceof Error
      ? error.message
      : typeof error === "string"
        ? error
        : "";
  const firstLine = raw.split(/\r?\n/, 1)[0] ?? "";
  let text = firstLine
    .replace(/(?:^|\s)at\s+.*$/, "")
    .replace(/\b[A-Za-z]:\\[^\s)]+/g, " ")
    .replace(/(?:^|\s)\/(?:[\w.-]+\/)+[\w.-]+(?:\.\w+)?(?::\d+(?::\d+)?)?/g, " ")
    .replace(/\b(?:src|node_modules|dist|app)\/[\w./-]+(?::\d+(?::\d+)?)?/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!text || /^[()\s:,.，。；;-]+$/.test(text)) return DEFAULT_ERROR_SUMMARY;
  if (text.length > MAX_SUMMARY_LENGTH) text = `${text.slice(0, MAX_SUMMARY_LENGTH - 1)}…`;
  return text;
}
