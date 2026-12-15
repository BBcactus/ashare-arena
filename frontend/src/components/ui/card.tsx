import * as React from "react";
import { cn } from "@/lib/utils";

const SIZE = {
  auto: "",
  sm: "min-[900px]:h-[220px]",
  md: "min-[900px]:h-[300px]",
  lg: "min-[900px]:h-[360px]",
  xl: "min-[900px]:h-[560px]",
} as const;

type CardProps = React.HTMLAttributes<HTMLDivElement> & { size?: keyof typeof SIZE };

const Card = React.forwardRef<HTMLDivElement, CardProps>(
  ({ className, size = "auto", ...props }, ref) => (
    <div ref={ref} data-slot="card" className={cn(
      "flex min-h-0 min-w-0 flex-col rounded-xl border bg-card text-card-foreground shadow",
      size !== "auto" && "min-[900px]:overflow-hidden",
      SIZE[size], className,
    )} {...props} />
  ),
);
Card.displayName = "Card";

type HeaderProps = React.HTMLAttributes<HTMLDivElement> & { variant?: "title" | "description" };

/** Title only, or title and a second line of description. Actions use CardHeaderRow. */
const CardHeader = React.forwardRef<HTMLDivElement, HeaderProps>(
  ({ className, variant = "title", ...props }, ref) => (
    <div ref={ref} data-slot="card-header" data-variant={variant} className={cn(
      "flex shrink-0 flex-col px-4 pb-2 pt-4",
      variant === "description" ? "gap-1" : "gap-0", className,
    )} {...props} />
  ),
);
CardHeader.displayName = "CardHeader";

/** Title and right-side actions; wrapping keeps controls usable on narrow screens. */
const CardHeaderRow = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className, ...props }, ref) => (
    <div ref={ref} data-slot="card-header" data-variant="actions" className={cn(
      "flex shrink-0 flex-row flex-wrap items-center justify-between gap-2 px-4 pb-2 pt-4", className,
    )} {...props} />
  ),
);
CardHeaderRow.displayName = "CardHeaderRow";

type CardTitleProps = React.HTMLAttributes<HTMLHeadingElement> & {
  /** 卡片标题默认是页面 h1 下的二级标题；嵌在区块里需要更低层级时显式降级。 */
  as?: "h2" | "h3" | "h4";
};

const CardTitle = React.forwardRef<HTMLHeadingElement, CardTitleProps>(
  ({ className, as = "h2", ...props }, ref) => {
    const Heading = as;
    return (
      <Heading
        ref={ref}
        data-slot="card-title"
        className={cn("text-sm font-semibold leading-5 tracking-tight", className)}
        {...props}
      />
    );
  },
);
CardTitle.displayName = "CardTitle";

const CardDescription = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className, ...props }, ref) => (
    <div ref={ref} className={cn("text-sm text-muted-foreground", className)} {...props} />
  ),
);
CardDescription.displayName = "CardDescription";

type ContentProps = React.HTMLAttributes<HTMLDivElement> & { scroll?: boolean };

/** Shared inset; a headerless card gets the same 16px top inset as a header. */
const CardContent = React.forwardRef<HTMLDivElement, ContentProps>(
  ({ className, scroll, ...props }, ref) => (
    <div ref={ref} data-slot="card-content" className={cn(
      "px-4 pb-4 pt-0 first:pt-4",
      scroll !== undefined && "min-h-0 flex-1",
      scroll === true && "overflow-y-auto",
      scroll === false && "overflow-visible", className,
    )} {...props} />
  ),
);
CardContent.displayName = "CardContent";

const CardFooter = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className, ...props }, ref) => (
    <div ref={ref} className={cn("flex items-center px-4 pb-4 pt-0", className)} {...props} />
  ),
);
CardFooter.displayName = "CardFooter";

export { Card, CardHeader, CardHeaderRow, CardFooter, CardTitle, CardDescription, CardContent };
