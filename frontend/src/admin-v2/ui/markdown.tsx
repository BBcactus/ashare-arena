import { Markdown } from "@/components/ui/markdown";

/**
 * admin-v2 内的 markdown 渲染：统一降一级标题（h1→h2…）。
 *
 * 每个 admin-v2 页面都已通过 PageHeader / StatePage 渲染唯一 `<h1>`；
 * 正文（比赛提示词、记忆主题、复盘、研究产出）若原样渲染 `#` 会造出第二个 h1，破坏每页唯一 h1 约定。
 * 视觉字号仍沿用原 h1/h2/h3 的层级，只是标签降一级。
 */
export function AdminMarkdown({
  children,
  className,
}: {
  children: string;
  className?: string;
}) {
  return (
    <Markdown demoteHeadings className={className}>
      {children}
    </Markdown>
  );
}
