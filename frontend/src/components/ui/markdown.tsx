import type { ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { cn } from "@/lib/utils";

/**
 * 统一的 markdown 渲染（`frontend/CLAUDE.md` §Markdown）。
 * agent 的对话回复 / note / 复盘 / 研究产出一律经此组件，不在业务组件里各写一套。
 *
 * 必须挂 `remark-gfm`：agent 的复盘与研究产出大量使用表格与任务列表，
 * 没有 gfm 时管道表格会以原始文本 `| a | b |` 显示。
 */
export interface MarkdownProps {
  children: string;
  className?: string;
  /**
   * 降一级标题（h1→h2、h2→h3…h5→h6）：用于页面已有自己的唯一 `<h1>` 时渲染 markdown 正文，
   * 避免正文里的 `# 标题` 造出第二个 h1（见 docs/design/admin-console-redesign.md §9）。
   * 默认 false，保持对话/旧页面原样。
   */
  demoteHeadings?: boolean;
}

const HEADING_CLASSES = {
  default: [
    "[&_h1]:mt-3 [&_h1]:text-base [&_h1]:font-semibold",
    "[&_h2]:mt-3 [&_h2]:text-sm [&_h2]:font-semibold",
    "[&_h3]:mt-2 [&_h3]:text-sm [&_h3]:font-medium",
  ],
  demoted: [
    "[&_h2]:mt-3 [&_h2]:text-base [&_h2]:font-semibold",
    "[&_h3]:mt-3 [&_h3]:text-sm [&_h3]:font-semibold",
    "[&_h4]:mt-2 [&_h4]:text-sm [&_h4]:font-medium",
  ],
} as const;

const DEMOTED_HEADINGS = {
  h1: ({ children }: { children?: ReactNode }) => <h2>{children}</h2>,
  h2: ({ children }: { children?: ReactNode }) => <h3>{children}</h3>,
  h3: ({ children }: { children?: ReactNode }) => <h4>{children}</h4>,
  h4: ({ children }: { children?: ReactNode }) => <h5>{children}</h5>,
  h5: ({ children }: { children?: ReactNode }) => <h6>{children}</h6>,
} as const;

export function Markdown({
  children,
  className,
  demoteHeadings = false,
}: MarkdownProps) {
  const headingClasses = demoteHeadings
    ? HEADING_CLASSES.demoted
    : HEADING_CLASSES.default;
  return (
    <div
      className={cn(
        // `overflow-wrap:anywhere`：长 URL / 一长串 base64 / 截断 JSON 之类的不可断词串
        // 必须能断开，否则会把气泡撑出聊天窗口（item 223）。代码块单独走横向滚动。
        "text-sm leading-relaxed break-words [overflow-wrap:anywhere]",
        "[&_a]:text-primary [&_a]:underline [&_a]:underline-offset-2",
        "[&_blockquote]:my-2 [&_blockquote]:border-l-2 [&_blockquote]:pl-3 [&_blockquote]:text-muted-foreground",
        "[&_code]:rounded [&_code]:bg-muted [&_code]:px-1 [&_code]:py-0.5 [&_code]:text-[0.85em] [&_code]:[overflow-wrap:anywhere]",
        headingClasses,
        "[&_hr]:my-3",
        "[&_li]:my-0.5",
        "[&_ol]:my-1.5 [&_ol]:list-decimal [&_ol]:pl-5",
        "[&_p]:my-1.5",
        "[&_pre]:my-2 [&_pre]:overflow-x-auto [&_pre]:rounded-md [&_pre]:bg-muted [&_pre]:p-3 [&_pre_code]:bg-transparent [&_pre_code]:p-0",
        "[&_strong]:font-semibold",
        "[&_ul]:my-1.5 [&_ul]:list-disc [&_ul]:pl-5",
        "[&>*:first-child]:mt-0 [&>*:last-child]:mb-0",
        // GFM 任务列表：去掉 ul 的圆点，让 checkbox 顶到行首
        "[&_li.task-list-item]:list-none [&_input[type=checkbox]]:mr-1.5 [&_input[type=checkbox]]:align-middle",
        className
      )}
    >
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          ...(demoteHeadings ? DEMOTED_HEADINGS : {}),
          // 表格外包一层横向滚动容器：气泡宽度有限，宽表格要能滚不能撑破布局
          table: ({ children: tableChildren }) => (
            <div className="my-2 w-full overflow-x-auto rounded-md border">
              <table className="w-full border-collapse text-xs">{tableChildren}</table>
            </div>
          ),
          th: ({ children: cellChildren }) => (
            <th className="border-b bg-muted/60 px-2 py-1 text-left font-medium whitespace-nowrap">
              {cellChildren}
            </th>
          ),
          td: ({ children: cellChildren }) => (
            <td className="border-b px-2 py-1 align-top last:border-r-0">{cellChildren}</td>
          ),
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
