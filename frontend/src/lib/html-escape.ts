/**
 * HTML 文本转义：任何要拼进 ECharts HTML tooltip（或其它 innerHTML 汇点）的动态文本
 * 都必须先过这一层。
 *
 * 记忆图谱的内容来自 agent 可写的 memory 文件，管理端加载同一组件——不转义就是
 * 「agent 写入 → 管理员浏览器执行」的存储 XSS。结构标签（`<strong>` / `<br/>`）由
 * 调用方自己拼，用户数据只允许以转义后的文本出现。
 */

const HTML_ESCAPES: Record<string, string> = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

export function escapeHtml(value: unknown): string {
  return String(value ?? "").replace(/[&<>"']/g, (char) => HTML_ESCAPES[char]!);
}