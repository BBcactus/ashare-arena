/**
 * `DetailSheet`：只读详情抽屉（设计文档 §4.2）。
 * 基于 shadcn `Sheet`；`DetailSheet.Body` / `DetailSheet.Section` 组织内容，
 * `width` 仅提供 `md`（窄）/ `lg`（宽）两档，避免每页各写宽度。
 */
import * as React from "react";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { cn } from "@/lib/utils";

export type DetailSheetWidth = "md" | "lg";

export interface DetailSheetProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly title: string;
  readonly description?: React.ReactNode;
  readonly width?: DetailSheetWidth;
  readonly footer?: React.ReactNode;
  readonly children: React.ReactNode;
  readonly className?: string;
}

export interface DetailSheetBodyProps {
  readonly children: React.ReactNode;
  readonly className?: string;
}

export function DetailSheetBody({ children, className }: DetailSheetBodyProps) {
  return (
    <div
      data-slot="detail-sheet-body"
      className={cn("mt-4 flex-1 space-y-4 overflow-y-auto text-sm", className)}
    >
      {children}
    </div>
  );
}

export interface DetailSheetSectionProps {
  readonly title?: React.ReactNode;
  readonly children: React.ReactNode;
  readonly className?: string;
}

export function DetailSheetSection({
  title,
  children,
  className,
}: DetailSheetSectionProps) {
  return (
    <section
      data-slot="detail-sheet-section"
      className={cn("space-y-2", className)}
    >
      {title ? (
        <h3 className="text-sm font-semibold text-foreground">{title}</h3>
      ) : null}
      {children}
    </section>
  );
}

function DetailSheetRoot({
  open,
  onOpenChange,
  title,
  description,
  width = "md",
  footer,
  children,
  className,
}: DetailSheetProps) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent
        data-slot="detail-sheet"
        aria-describedby={undefined}
        className={cn(
          "flex w-full flex-col gap-0 overflow-hidden",
          width === "lg" ? "sm:max-w-2xl" : "sm:max-w-md",
          className,
        )}
      >
        <SheetHeader>
          <SheetTitle>{title}</SheetTitle>
          {description ? (
            <SheetDescription>{description}</SheetDescription>
          ) : null}
        </SheetHeader>
        {children}
        {footer ? (
          <SheetFooter className="mt-4 gap-2 border-t pt-4">{footer}</SheetFooter>
        ) : null}
      </SheetContent>
    </Sheet>
  );
}

export const DetailSheet = Object.assign(DetailSheetRoot, {
  Body: DetailSheetBody,
  Section: DetailSheetSection,
});
